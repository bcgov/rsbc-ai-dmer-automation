"""Driver Lookup unit of work against an isolated PostgreSQL schema.

Set NORMALIZATION_TEST_DSN to a disposable local/CI PostgreSQL database (the
same variable the other activity repository tests use). Each test creates and
drops its own schema with the real migrations applied.
"""

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from dmer_common.db.driver_lookup import (
    DRIVER_NOT_FOUND,
    LICENCE_LOOKUP,
    LICENCE_MISMATCH,
    LICENCE_NOT_VERIFIED,
    MERCURY_SUPPLIED,
    DriverLookupBusyError,
    DriverLookupNotReadyError,
    DriverLookupStateError,
    MercuryDriver,
    driver_lookup_session,
)
from dmer_common.form_driver import FormDriver
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

pytestmark = pytest.mark.skipif(
    not os.getenv("NORMALIZATION_TEST_DSN"), reason="requires disposable PostgreSQL"
)
_MIGRATIONS = Path(__file__).resolve().parents[4] / "database/migrations"
# Every migration, in version order -- the schema production runs, so a
# new column the code needs can never be missing here.
_SCHEMA = sorted(_MIGRATIONS.glob("V*.sql"), key=lambda path: int(path.name[1:5]))
LICENCE = "01234567"
MERCURY = MercuryDriver(
    licence_number="1234567",
    mercury_driver_id="D1234",
    first_name="John",
    last_name="Doe",
)


@asynccontextmanager
async def database(*, status="EXTRACTED", supplied_driver=False, licence_read=LICENCE):
    schema = "resolve_test_" + uuid4().hex
    engine = create_async_engine(
        os.environ["NORMALIZATION_TEST_DSN"],
        poolclass=NullPool,
        connect_args={"server_settings": {"search_path": schema}},
    )
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            raw = await conn.get_raw_connection()
            for script in _SCHEMA:
                # ALTER TYPE ... ADD VALUE must commit before the value is used.
                await raw.driver_connection.execute(script.read_text(encoding="utf-8"))
        async with engine.begin() as conn:
            driver_key = None
            if supplied_driver:
                driver_key = str(
                    (
                        await conn.execute(
                            text(
                                "INSERT INTO driver (licence_number, first_name) "
                                "VALUES (:l, 'Old') RETURNING driver_key"
                            ),
                            {"l": LICENCE},
                        )
                    ).scalar_one()
                )
            document_id = str(
                (
                    await conn.execute(
                        text(
                            "INSERT INTO dmer_document (document_guid, pipeline_status, "
                            "current_stage, driver_key) VALUES (gen_random_uuid(), "
                            "CAST(:s AS dmer_pipeline_status), 'NORMALIZE', :k) RETURNING id"
                        ),
                        {"s": status, "k": driver_key},
                    )
                ).scalar_one()
            )
            await conn.execute(
                text(
                    "INSERT INTO dmer_extraction (document_id, licence_number_read) "
                    "VALUES (:d, :l)"
                ),
                {"d": document_id, "l": licence_read},
            )
        yield engine, document_id
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


async def _one(conn, sql, **params):
    return (await conn.execute(text(sql), params)).one()


async def _resolve(engine, doc_id, *, expected=2, resolved_by=LICENCE_LOOKUP):
    async with driver_lookup_session(engine, doc_id) as repository:
        run = await repository.start_or_resume(now=datetime.now(UTC))
        assert run.completed is None
        key, evaluation = await repository.attach_driver(
            run.run_id,
            mercury_driver=MERCURY,
            expected_document_count=expected,
            resolved_by=resolved_by,
            licence_mismatch=False,
            now=datetime.now(UTC),
        )
        return run, key, evaluation


def test_a_looked_up_driver_is_created_attached_and_given_an_open_evaluation():
    async def run():
        async with database() as (engine, doc_id):
            attempt, key, evaluation = await _resolve(engine, doc_id)
            assert attempt.licence_read == LICENCE and attempt.driver_key is None
            async with engine.connect() as conn:
                assert await _one(
                    conn,
                    "SELECT licence_number, mercury_driver_id, first_name FROM driver",
                ) == (LICENCE, "D1234", "John")
                assert await _one(
                    conn,
                    "SELECT driver_key::text, driver_resolved_by, licence_mismatch, "
                    "pipeline_status::text FROM dmer_document",
                ) == (key, LICENCE_LOOKUP, False, "EXTRACTED")
                assert await _one(
                    conn,
                    "SELECT id::text, status::text, open, expected_document_count, "
                    "completed_document_count FROM driver_evaluation",
                ) == (evaluation, "WAITING", True, 2, 0)
                assert await _one(
                    conn, "SELECT stage::text, status::text FROM dmer_stage_run"
                ) == ("DRIVER_LOOKUP", "SUCCEEDED")

    asyncio.run(run())


def test_a_supplied_driver_is_refreshed_and_its_licence_and_page_licence_returned():
    async def run():
        async with database(supplied_driver=True, licence_read="07654321") as (
            engine,
            doc_id,
        ):
            async with driver_lookup_session(engine, doc_id) as repository:
                attempt = await repository.start_or_resume(now=datetime.now(UTC))
                assert attempt.driver_key and attempt.driver_licence == LICENCE
                assert attempt.licence_read == "07654321"
                key, _ = await repository.attach_driver(
                    attempt.run_id,
                    mercury_driver=MERCURY,
                    expected_document_count=1,
                    resolved_by=MERCURY_SUPPLIED,
                    licence_mismatch=True,
                    now=datetime.now(UTC),
                )
            assert key == attempt.driver_key  # same driver, not a new one
            async with engine.connect() as conn:
                assert await _one(
                    conn, "SELECT count(*), max(first_name) FROM driver"
                ) == (1, "John")
                assert await _one(
                    conn,
                    "SELECT driver_resolved_by, licence_mismatch FROM dmer_document",
                ) == (MERCURY_SUPPLIED, True)

    asyncio.run(run())


def test_a_second_document_attaches_to_the_same_open_evaluation_and_sets_the_count():
    async def run():
        async with database() as (engine, first_doc):
            _, key, evaluation = await _resolve(engine, first_doc, expected=2)
            async with engine.begin() as conn:
                second_doc = str(
                    (
                        await conn.execute(
                            text(
                                "INSERT INTO dmer_document (document_guid, pipeline_status, "
                                "current_stage) VALUES (gen_random_uuid(), 'EXTRACTED', "
                                "'NORMALIZE') RETURNING id"
                            )
                        )
                    ).scalar_one()
                )
                await conn.execute(
                    text(
                        "INSERT INTO dmer_extraction (document_id, licence_number_read) "
                        "VALUES (:d, :l)"
                    ),
                    {"d": second_doc, "l": LICENCE},
                )
            _, second_key, second_evaluation = await _resolve(
                engine, second_doc, expected=3
            )
            assert (second_key, second_evaluation) == (key, evaluation)
            async with engine.connect() as conn:
                # Set from Mercury, never incremented.
                assert await _one(
                    conn,
                    "SELECT count(*), max(expected_document_count) FROM driver_evaluation",
                ) == (1, 3)

    asyncio.run(run())


def test_replay_returns_the_committed_driver_without_a_new_attempt():
    async def run():
        async with database() as (engine, doc_id):
            _, key, _ = await _resolve(engine, doc_id)
            async with driver_lookup_session(engine, doc_id) as repository:
                with pytest.raises(DriverLookupBusyError):
                    async with driver_lookup_session(engine, doc_id):
                        pytest.fail("second worker acquired the same document")
                replay = await repository.start_or_resume(now=datetime.now(UTC))
            assert replay.completed.driver_key == key
            async with engine.connect() as conn:
                assert await _one(conn, "SELECT count(*) FROM dmer_stage_run") == (1,)

    asyncio.run(run())


def test_manual_review_routes_the_document_and_replays_its_reason():
    async def run():
        async with database() as (engine, doc_id):
            async with driver_lookup_session(engine, doc_id) as repository:
                attempt = await repository.start_or_resume(now=datetime.now(UTC))
                await repository.manual_review(
                    attempt.run_id,
                    reason=DRIVER_NOT_FOUND,
                    now=datetime.now(UTC),
                    # the form's names; its licence unreadable in combined.json,
                    # so the page's licence read stands in
                    form_driver=FormDriver(first_name="Jo", last_name="Doe"),
                    looked_up_licence=LICENCE,
                    looked_up_by=LICENCE_LOOKUP,
                )
            async with driver_lookup_session(engine, doc_id) as repository:
                replay = await repository.start_or_resume(now=datetime.now(UTC))
            assert replay.completed.driver_key is None
            assert replay.completed.manual_review_reason == DRIVER_NOT_FOUND
            async with engine.connect() as conn:
                assert await _one(
                    conn, "SELECT pipeline_status::text FROM dmer_document"
                ) == ("MANUAL_REVIEW",)
                assert await _one(
                    conn, "SELECT status::text, error_code FROM dmer_stage_run"
                ) == ("FAILED", DRIVER_NOT_FOUND)
                # The pipeline worked: a business route, recorded as such (I-12).
                assert await _one(
                    conn,
                    "SELECT stage::text, failure_category::text, error_class::text, "
                    "reason_code FROM processing_error",
                ) == ("DRIVER_LOOKUP", "PERMANENT_BUSINESS", "POISON", DRIVER_NOT_FOUND)
                assert await _one(conn, "SELECT count(*) FROM driver_evaluation") == (
                    0,
                )
                # I-12/I-22: it reaches Intake as IN, with the reason and the
                # driver's details from the form, through the outbox -- no decision row, no driver.
                operation, key, payload, guid = await _one(
                    conn,
                    "SELECT o.operation::text, o.idempotency_key, o.payload, "
                    "d.document_guid::text FROM mercury_outbox o "
                    "JOIN dmer_document d ON d.id = o.document_id",
                )
                assert (operation, key) == (
                    "UPDATE_OUTCOME",
                    f"{doc_id}:FALLBACK:UPDATE_OUTCOME",
                )
                assert payload == {
                    "document_guid": guid,
                    "outcome_code": "IN",
                    "decided_by": "FALLBACK",
                    "comment": (
                        "Unable to AI process due to error. The driver's file could not be "
                        "found or mapped in Mercury. Mercury's driver lookup found "
                        f"no driver for licence {LICENCE}, the licence read from "
                        "the DMER form. Driver details as read from the DMER "
                        f"form: licence {LICENCE}, first name Jo, surname Doe."
                    ),
                }
                assert await _one(conn, "SELECT count(*) FROM dmer_decision") == (0,)
                assert await _one(conn, "SELECT count(*) FROM driver") == (0,)

    asyncio.run(run())


@pytest.mark.parametrize(
    "licence_read,reason,detail",
    [
        (
            "07654321",
            LICENCE_MISMATCH,
            (
                "The licence number on the DMER form (07654321) does not match the "
                f"licence of the driver this DMER is linked to in Mercury ({LICENCE})."
            ),
        ),
        (
            None,
            LICENCE_NOT_VERIFIED,
            (
                "The licence number on the DMER form could not be read, so it could "
                "not be checked against the licence of the driver this DMER is "
                f"linked to in Mercury ({LICENCE})."
            ),
        ),
    ],
)
def test_a_licence_check_failure_routes_counts_into_the_batch_and_replays(
    licence_read, reason, detail
):
    """Mercury's driver isn't confirmed by the page: the DMER goes to Intake as
    an error, but is attached to that driver and counted into its open batch
    (finished), so the driver's other DMERs are decided without it."""

    async def run():
        async with database(supplied_driver=True, licence_read=licence_read) as (
            engine,
            doc_id,
        ):
            async with driver_lookup_session(engine, doc_id) as repository:
                attempt = await repository.start_or_resume(now=datetime.now(UTC))
                key, evaluation = await repository.licence_check_failed(
                    attempt.run_id,
                    reason=reason,
                    mercury_driver=MERCURY,
                    expected_document_count=2,
                    form_licence=licence_read,
                    form_driver=FormDriver(first_name="Jo", last_name="Doe"),
                    now=datetime.now(UTC),
                )
            assert key == attempt.driver_key  # Mercury's driver, not a new one
            async with driver_lookup_session(engine, doc_id) as repository:
                replay = await repository.start_or_resume(now=datetime.now(UTC))
            assert replay.completed.driver_key == key
            assert replay.completed.manual_review_reason == reason
            async with engine.connect() as conn:
                assert await _one(
                    conn,
                    "SELECT pipeline_status::text, driver_key::text, "
                    "driver_resolved_by, licence_mismatch FROM dmer_document",
                ) == (
                    "MANUAL_REVIEW",
                    key,
                    MERCURY_SUPPLIED,
                    reason == LICENCE_MISMATCH,
                )
                assert await _one(
                    conn, "SELECT status::text, error_code FROM dmer_stage_run"
                ) == ("FAILED", reason)
                assert await _one(
                    conn,
                    "SELECT stage::text, failure_category::text, reason_code "
                    "FROM processing_error",
                ) == ("DRIVER_LOOKUP", "PERMANENT_BUSINESS", reason)
                # Counted into the driver's open batch: finished for the gateway.
                assert await _one(
                    conn,
                    "SELECT id::text, open, expected_document_count, "
                    "completed_document_count FROM driver_evaluation",
                ) == (evaluation, True, 2, 1)
                assert await _one(
                    conn,
                    "SELECT driver_evaluation_id::text, document_id::text "
                    "FROM driver_evaluation_document",
                ) == (evaluation, doc_id)
                operation, payload = await _one(
                    conn, "SELECT operation::text, payload FROM mercury_outbox"
                )
                assert operation == "UPDATE_OUTCOME"
                assert payload["outcome_code"] == "IN"
                assert payload["decided_by"] == "FALLBACK"
                assert payload["comment"] == (
                    f"Unable to AI process due to error. {detail} "
                    "Driver details as read from the DMER form: first name Jo, "
                    "surname Doe."
                )
                assert await _one(conn, "SELECT count(*) FROM dmer_decision") == (0,)

    asyncio.run(run())


def test_failed_attempt_is_recorded_and_the_next_attempt_recovers():
    async def run():
        async with database() as (engine, doc_id):
            async with driver_lookup_session(engine, doc_id) as repository:
                first = await repository.start_or_resume(now=datetime.now(UTC))
                await repository.fail(
                    first.run_id,
                    ended_at=datetime.now(UTC),
                    error_code="MercuryApiError",
                    error_detail="Driver resolution attempt failed; see error_code.",
                )
            attempt, _, _ = await _resolve(engine, doc_id)
            assert attempt.attempt_no == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    "status,error",
    [
        ("EXTRACTING", DriverLookupNotReadyError),
        ("MANUAL_REVIEW", DriverLookupStateError),
    ],
)
def test_documents_not_ready_or_reviewed_elsewhere_are_refused(status, error):
    async def run():
        async with (
            database(status=status) as (engine, doc_id),
            driver_lookup_session(engine, doc_id) as repository,
        ):
            with pytest.raises(error):
                await repository.start_or_resume(now=datetime.now(UTC))

    asyncio.run(run())


def test_a_driver_with_a_closed_batch_gets_a_new_open_one():
    # V0009/V0011: closed (decided) batches don't block the driver's next one.
    from dmer_common.db.driver import normalize_licence_number

    async def run():
        async with database() as (engine, doc_id):
            async with engine.begin() as conn:
                driver_key = (
                    await _one(
                        conn,
                        "INSERT INTO driver (licence_number) VALUES (:l) "
                        "RETURNING driver_key::text",
                        l=normalize_licence_number(MERCURY.licence_number),
                    )
                )[0]
                for _ in range(2):  # two earlier batches, both closed
                    await conn.execute(
                        text(
                            "INSERT INTO driver_evaluation (driver_key, open, status) "
                            "VALUES (:k, false, 'DECIDED')"
                        ),
                        {"k": driver_key},
                    )
            _, key, evaluation = await _resolve(engine, doc_id)
            assert key == driver_key
            async with engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT id::text, open FROM driver_evaluation "
                            "ORDER BY open, id"
                        )
                    )
                ).all()
            assert [r.open for r in rows] == [False, False, True]
            assert rows[-1].id == evaluation

    asyncio.run(run())
