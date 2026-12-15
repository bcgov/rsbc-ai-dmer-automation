"""Driver Lookup activity: the decision logic and failure contract.

The DB unit of work and the Mercury client are mocked; the repository itself is
tested against PostgreSQL in libs/dmer_common/tests/integration.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import workflow_orchestrator.activities.driver_lookup as activity
from dmer_common.config import MercuryDriverSettings
from dmer_common.db.driver_lookup import (
    DRIVER_AMBIGUOUS,
    DRIVER_NOT_FOUND,
    LICENCE_LOOKUP,
    LICENCE_MISMATCH,
    LICENCE_NOT_VERIFIED,
    LICENCE_UNREADABLE,
    MERCURY_SUPPLIED,
    DriverLookupBusyError,
    DriverLookupOutcome,
    DriverLookupRun,
)
from dmer_common.mercury_client import MercuryLookupError

DOC_ID = "123e4567-e89b-12d3-a456-426655440000"
DRIVER_KEY = "74f5a6ce-575a-4689-a553-99f50c24ca15"
LICENCE = "01234567"
OTHER_LICENCE = "07654321"
MERCURY_DRIVER = {
    "driver_id": "D1234",
    "first_name": "John",
    "middle_name": "",
    "last_name": "Doe",
    "licence_number": "1234567",
    "active_documents": [
        {"file_name": "a", "document_type": "DMER", "document_status": "Rejected"},
        {"file_name": "b", "document_type": "DMER", "document_status": "Uploaded"},
        {
            "file_name": "c",
            "document_type": "Test Report",
            "document_status": "Uploaded",
        },
    ],
    "case": {"case_id": "C1234"},
}
SETTINGS = MercuryDriverSettings(
    base_url="https://mercury/drivers",
    api_key="key",  # pragma: allowlist secret
    counted_document_types=frozenset({"dmer"}),
    waiting_document_statuses=frozenset({"uploaded"}),
)


def _run_for(
    *, driver_key=None, driver_licence=None, licence_read=None, completed=None
):
    return DriverLookupRun(5, 1, driver_key, driver_licence, licence_read, completed)


@pytest.fixture
def dependencies(monkeypatch):
    repository = SimpleNamespace(
        start_or_resume=AsyncMock(return_value=_run_for(licence_read=LICENCE)),
        attach_driver=AsyncMock(return_value=(DRIVER_KEY, "eval-1")),
        licence_check_failed=AsyncMock(return_value=(DRIVER_KEY, "eval-1")),
        manual_review=AsyncMock(),
        fail=AsyncMock(),
    )
    engine = SimpleNamespace(dispose=AsyncMock())
    client = Mock()
    client.get_driver_by_licence.return_value = [MERCURY_DRIVER]
    client.driver_settings = SETTINGS

    @asynccontextmanager
    async def session(received_engine, document_id):
        assert received_engine is engine and document_id == DOC_ID
        yield repository

    monkeypatch.setattr(activity, "driver_lookup_session", session)
    monkeypatch.setattr(activity, "_get_async_engine", AsyncMock(return_value=engine))
    monkeypatch.setattr(activity, "MercuryClient", lambda: client)
    # No storage by default: the fallback note goes without the form's details.
    monkeypatch.delenv("BLOB_ACCOUNT_URL", raising=False)
    return SimpleNamespace(repo=repository, engine=engine, client=client)


def _run():
    return asyncio.run(activity.driver_lookup_activity({"document_id": DOC_ID}))


def test_page_licence_found_once_is_attached_and_flagged_as_a_lookup(dependencies):
    d = dependencies
    assert _run() == {"driver_key": DRIVER_KEY}
    d.client.get_driver_by_licence.assert_called_once_with(LICENCE)
    kwargs = d.repo.attach_driver.call_args.kwargs
    assert kwargs["resolved_by"] == LICENCE_LOOKUP
    assert kwargs["licence_mismatch"] is False
    assert kwargs["mercury_driver"].licence_number == LICENCE  # canonical 8 digits
    assert kwargs["mercury_driver"].mercury_driver_id == "D1234"
    d.engine.dispose.assert_awaited_once()


def test_expected_count_is_counted_types_in_waiting_statuses(dependencies):
    _run()
    # Only DMER/Uploaded: DMER/Rejected and Test Report/Uploaded are not counted.
    assert (
        dependencies.repo.attach_driver.call_args.kwargs["expected_document_count"] == 1
    )


@pytest.mark.parametrize(
    "types,statuses,expected",
    [
        ({"dmer"}, {"uploaded"}, 1),
        ({"dmer"}, set(), 0),
        ({"dmer", "test report"}, {"uploaded"}, 2),
        ({"dmer", "test report"}, {"uploaded", "rejected"}, 3),
    ],
)
def test_expected_count_follows_configuration(types, statuses, expected):
    assert (
        activity.expected_document_count(
            MERCURY_DRIVER,
            counted_types=frozenset(types),
            waiting_statuses=frozenset(statuses),
        )
        == expected
    )


def test_mercury_supplied_driver_confirmed_by_the_page_is_attached(dependencies):
    d = dependencies
    d.repo.start_or_resume.return_value = _run_for(
        driver_key=DRIVER_KEY, driver_licence=LICENCE, licence_read=LICENCE
    )
    assert _run() == {"driver_key": DRIVER_KEY}
    d.client.get_driver_by_licence.assert_called_once_with(LICENCE)
    kwargs = d.repo.attach_driver.call_args.kwargs
    assert kwargs["resolved_by"] == MERCURY_SUPPLIED
    assert kwargs["licence_mismatch"] is False
    d.repo.licence_check_failed.assert_not_awaited()


@pytest.mark.parametrize(
    "licence_read,reason",
    [(OTHER_LICENCE, LICENCE_MISMATCH), (None, LICENCE_NOT_VERIFIED)],
)
def test_mercury_supplied_driver_not_confirmed_by_the_page_goes_to_intake(
    dependencies, licence_read, reason
):
    """A different (or unreadable) page licence: Error to Intake, but still in
    Mercury's driver's batch -- the result carries the driver to signal."""
    d = dependencies
    d.repo.start_or_resume.return_value = _run_for(
        driver_key=DRIVER_KEY, driver_licence=LICENCE, licence_read=licence_read
    )
    assert _run() == {"manual_review": True, "reason": reason, "driver_key": DRIVER_KEY}
    # Mercury is searched with its own driver's licence, never the page's.
    d.client.get_driver_by_licence.assert_called_once_with(LICENCE)
    kwargs = d.repo.licence_check_failed.call_args.kwargs
    assert kwargs["reason"] == reason
    assert kwargs["form_licence"] == licence_read
    assert kwargs["mercury_driver"].licence_number == LICENCE
    assert kwargs["expected_document_count"] == 1
    d.repo.attach_driver.assert_not_awaited()
    d.repo.manual_review.assert_not_awaited()


@pytest.mark.parametrize(
    "driver_licence,licence_read,expected",
    [
        (LICENCE, LICENCE, None),
        (LICENCE, OTHER_LICENCE, LICENCE_MISMATCH),
        (LICENCE, None, LICENCE_NOT_VERIFIED),
        (LICENCE, "", LICENCE_NOT_VERIFIED),
    ],
)
def test_licence_check(driver_licence, licence_read, expected):
    assert activity.licence_check(driver_licence, licence_read) == expected


@pytest.mark.parametrize(
    "run,drivers,reason",
    [
        (_run_for(), [MERCURY_DRIVER], LICENCE_UNREADABLE),
        (_run_for(licence_read=LICENCE), [], DRIVER_NOT_FOUND),
        (
            _run_for(licence_read=LICENCE),
            [MERCURY_DRIVER, MERCURY_DRIVER],
            DRIVER_AMBIGUOUS,
        ),
    ],
)
def test_unresolvable_documents_go_to_manual_review(dependencies, run, drivers, reason):
    d = dependencies
    d.repo.start_or_resume.return_value = run
    d.client.get_driver_by_licence.return_value = drivers
    assert _run() == {"manual_review": True, "reason": reason}
    kwargs = d.repo.manual_review.call_args.kwargs
    assert kwargs["reason"] == reason
    d.repo.attach_driver.assert_not_awaited()
    if reason == LICENCE_UNREADABLE:
        d.client.get_driver_by_licence.assert_not_called()
        assert kwargs["looked_up_licence"] is None
    else:
        # The note names the licence searched: here, the one read off the page.
        assert kwargs["looked_up_licence"] == LICENCE
        assert kwargs["looked_up_by"] == LICENCE_LOOKUP


@pytest.mark.parametrize(
    "drivers,reason",
    [([], DRIVER_NOT_FOUND), ([MERCURY_DRIVER, MERCURY_DRIVER], DRIVER_AMBIGUOUS)],
)
def test_mercurys_driver_not_resolved_names_mercurys_licence_in_the_note(
    dependencies, drivers, reason
):
    d = dependencies
    d.repo.start_or_resume.return_value = _run_for(
        driver_key=DRIVER_KEY, driver_licence=LICENCE, licence_read=OTHER_LICENCE
    )
    d.client.get_driver_by_licence.return_value = drivers
    assert _run() == {"manual_review": True, "reason": reason}
    d.client.get_driver_by_licence.assert_called_once_with(LICENCE)
    kwargs = d.repo.manual_review.call_args.kwargs
    assert kwargs["looked_up_licence"] == LICENCE  # Mercury's, not the page's
    assert kwargs["looked_up_by"] == MERCURY_SUPPLIED


class _FormBlob:
    """BlobClient stand-in serving one document's combined.json."""

    def __init__(self, account_url, combined=None, error=None):
        self.account_url = account_url
        self.combined = combined
        self.error = error
        self.urls = []

    def blob_url(self, container, path):
        return f"{self.account_url}/{container}/{path}"

    def download_if_exists(self, url):
        self.urls.append(url)
        if self.error:
            raise self.error
        return None if self.combined is None else json.dumps(self.combined).encode()


def _form_blob(monkeypatch, **kwargs):
    monkeypatch.setenv("BLOB_ACCOUNT_URL", "https://data.blob")
    made = []

    def factory(account_url):
        made.append(_FormBlob(account_url, **kwargs))
        return made[-1]

    monkeypatch.setattr(activity, "BlobClient", factory)
    return made


def test_manual_review_gets_the_driver_details_from_the_forms_combined_json(
    dependencies, monkeypatch
):
    d = dependencies
    made = _form_blob(
        monkeypatch,
        combined={
            "fields": {"dl_number": "1234567", "first_name": "Jo", "last_name": "Doe"}
        },
    )
    d.client.get_driver_by_licence.return_value = []
    assert _run() == {"manual_review": True, "reason": DRIVER_NOT_FOUND}
    form = d.repo.manual_review.call_args.kwargs["form_driver"]
    assert (form.licence, form.first_name, form.last_name) == ("1234567", "Jo", "Doe")
    assert made[0].urls == [f"https://data.blob/extracted-dmer/{DOC_ID}/combined.json"]


@pytest.mark.parametrize(
    "blob_kwargs",
    [{"combined": None}, {"error": RuntimeError("storage down")}],
    ids=["missing", "unreadable"],
)
def test_manual_review_still_happens_without_the_forms_driver_details(
    dependencies, monkeypatch, blob_kwargs
):
    d = dependencies
    _form_blob(monkeypatch, **blob_kwargs)
    d.client.get_driver_by_licence.return_value = []
    assert _run() == {"manual_review": True, "reason": DRIVER_NOT_FOUND}
    form = d.repo.manual_review.call_args.kwargs["form_driver"]
    assert (form.licence, form.first_name, form.last_name) == (None, None, None)


def test_without_a_blob_account_the_note_goes_without_the_forms_details(
    dependencies, monkeypatch
):
    d = dependencies
    monkeypatch.delenv("BLOB_ACCOUNT_URL", raising=False)
    d.client.get_driver_by_licence.return_value = []
    _run()
    form = d.repo.manual_review.call_args.kwargs["form_driver"]
    assert form.licence is None and form.first_name is None


@pytest.mark.parametrize(
    "outcome,expected",
    [
        (DriverLookupOutcome(DRIVER_KEY), {"driver_key": DRIVER_KEY}),
        (
            DriverLookupOutcome(None, DRIVER_NOT_FOUND),
            {"manual_review": True, "reason": DRIVER_NOT_FOUND},
        ),
        (
            DriverLookupOutcome(DRIVER_KEY, LICENCE_MISMATCH),
            {
                "manual_review": True,
                "reason": LICENCE_MISMATCH,
                "driver_key": DRIVER_KEY,
            },
        ),
    ],
)
def test_a_committed_result_is_returned_without_calling_mercury(
    dependencies, outcome, expected
):
    d = dependencies
    d.repo.start_or_resume.return_value = _run_for(completed=outcome)
    assert _run() == expected
    d.client.get_driver_by_licence.assert_not_called()


def test_mercury_failure_is_recorded_and_sanitized(dependencies):
    d = dependencies
    d.client.get_driver_by_licence.side_effect = ConnectionError(f"private {LICENCE}")
    with pytest.raises(activity.DriverLookupActivityError) as error:
        _run()
    assert LICENCE not in str(error.value)
    d.repo.fail.assert_awaited_once()
    d.repo.attach_driver.assert_not_awaited()


@pytest.mark.parametrize("status", [500, 503, 408, 429, 401, 403])
def test_mercury_unavailable_is_retryable_not_poison(dependencies, status):
    # GIVEN Mercury answers with a status that may succeed later
    dependencies.client.get_driver_by_licence.side_effect = MercuryLookupError(
        "x", status=status, retryable=status != 400
    )
    # THEN the orchestrator's (longer) retry policy gets it, not manual review
    with pytest.raises(activity.DriverLookupActivityError):
        _run()
    dependencies.repo.fail.assert_awaited_once()


def test_mercury_rejecting_the_lookup_is_poison(dependencies):
    # GIVEN Mercury rejects the request itself (HTTP 400)
    dependencies.client.get_driver_by_licence.side_effect = MercuryLookupError(
        f"private {LICENCE}", status=400, retryable=False
    )
    # THEN it is poison (manual review now, no retries), with no licence in it
    result = asyncio.run(
        activity.poison_as_result(
            activity.driver_lookup_activity({"document_id": DOC_ID}), activity.POISON
        )
    )
    assert result == {
        "poison": True,
        "error_code": "DriverLookupMercuryRejectedError",
    }
    dependencies.repo.fail.assert_awaited_once()


def test_a_mercury_driver_without_a_valid_licence_is_poison(dependencies):
    d = dependencies
    d.client.get_driver_by_licence.return_value = [
        {**MERCURY_DRIVER, "licence_number": "X"}
    ]
    with pytest.raises(activity.DriverLookupValidationError):
        _run()
    d.repo.fail.assert_awaited_once()


def test_the_licence_is_never_in_the_result_or_logs(dependencies, monkeypatch):
    log = Mock()
    monkeypatch.setattr(activity, "_log", log)
    dependencies.repo.start_or_resume.return_value = _run_for(
        driver_key=DRIVER_KEY, driver_licence=LICENCE, licence_read=OTHER_LICENCE
    )
    result = _run()
    assert result["reason"] == LICENCE_MISMATCH  # the mismatch path logs too
    logged = repr(log.mock_calls) + repr(result)
    for value in (LICENCE, OTHER_LICENCE, "1234567"):
        assert value not in logged


def test_busy_document_passes_through(dependencies):
    dependencies.repo.start_or_resume.side_effect = DriverLookupBusyError()
    with pytest.raises(DriverLookupBusyError):
        _run()


@pytest.mark.parametrize("payload", [{}, {"document_id": "nope"}, "not an object"])
def test_bad_input_is_poison_before_any_io(dependencies, payload):
    with pytest.raises(activity.DriverLookupValidationError):
        asyncio.run(activity.driver_lookup_activity(payload))
    dependencies.repo.start_or_resume.assert_not_awaited()


def test_functions_host_registers_activity_by_its_orchestration_name():
    import azure.durable_functions as df

    app = df.DFApp()
    activity.register(app)
    functions = app.get_functions()
    assert [f.get_function_name() for f in functions] == ["DriverLookup"]
    bindings = json.loads(functions[0].get_function_json())["bindings"]
    assert any(
        b["type"] == "activityTrigger" and b["name"] == "payload" for b in bindings
    )
