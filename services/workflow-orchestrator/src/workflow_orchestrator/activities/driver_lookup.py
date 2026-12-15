"""Driver Lookup Durable activity: find the document's driver and their open evaluation.

See docs/development/stages/03-document-orchestration.md ("Activity: Resolve
Driver"). First in the Document Orchestration: the Rule Engine counts the
document toward the driver's evaluation, so both must exist before it runs.

1. Mercury supplied a driver (Ingest set ``driver_key``): the licence read off
   the page must confirm it. If it differs (``LICENCE_MISMATCH``) or can't be
   read (``LICENCE_NOT_VERIFIED``), the DMER goes to Intake as an error,
   naming both licences (decided 2026-12-01) -- but it is still attached to
   Mercury's driver and counted into that driver's batch, so the driver's
   other DMERs are decided without waiting for it. The activity returns the
   driver with the manual-review result; the orchestrator signals the driver.
2. Otherwise use the licence read off the page -- none readable goes to
   ``MANUAL_REVIEW`` (I-12).
3. Look the licence up with Mercury's ``POST drivers/lookup``: no driver,
   or more than one, goes to ``MANUAL_REVIEW``; exactly one is upserted and
   attached (a page-read match is flagged for the Decision Gateway's
   ``MAP_DRIVER``, I-11).
4. Create or attach the driver's open ``driver_evaluation`` and set
   ``expected_document_count`` from the same Mercury response.

A document sent to ``MANUAL_REVIEW`` gets a fallback outcome whose note
carries the driver's licence, first name and surname as read from the form
(``combined.json``, :mod:`dmer_common.form_driver`), so Intake sees who the
DMER is about.

The licence number is never logged or returned (§9.2): the activity returns
``{"driver_key": ...}``, ``{"manual_review": true, "reason": ...}``, or for a
licence-check failure ``{"manual_review": true, "reason": ..., "driver_key": ...}``.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import azure.durable_functions as df
from dmer_common.db.driver_lookup import (
    DRIVER_AMBIGUOUS,
    DRIVER_NOT_FOUND,
    LICENCE_LOOKUP,
    LICENCE_MISMATCH,
    LICENCE_NOT_VERIFIED,
    LICENCE_UNREADABLE,
    MERCURY_SUPPLIED,
    DriverLookupBusyError,
    DriverLookupNotReadyError,
    DriverLookupStateError,
    MercuryDriver,
    driver_lookup_session,
)
from dmer_common.form_driver import FormDriver, read_form_driver
from dmer_common.licence import normalize_licence
from dmer_common.mercury_client import MercuryClient, MercuryLookupError
from dmer_common.storage import BlobClient
from dmer_common.telemetry import document_id_context, get_logger

from ._runtime import get_async_engine as _get_async_engine
from ._runtime import poison_as_result
from ._runtime import run_sync as _run_sync

_log = get_logger(__name__)

ACTIVITY_NAME = "DriverLookup"


class DriverLookupValidationError(ValueError):
    """Poison: bad input, or a Mercury driver record unusable as a driver."""


class DriverLookupActivityError(RuntimeError):
    """Operational failure; the document orchestrator owns bounded retries."""


class DriverLookupMercuryRejectedError(RuntimeError):
    """Poison: Mercury rejected the lookup itself (a 4xx other than 401, 403,
    404, 408 and 429), so retrying it would fail the same way."""


def _input(payload: dict) -> str:
    if not isinstance(payload, dict):
        raise DriverLookupValidationError("Driver Lookup input must be an object")
    document_id = payload.get("document_id")
    try:
        if not isinstance(document_id, str):
            raise TypeError
        return str(UUID(document_id))
    except (ValueError, TypeError):
        raise DriverLookupValidationError(
            "Driver Lookup input requires a document UUID"
        ) from None


def expected_document_count(
    mercury_driver: dict[str, Any],
    *,
    counted_types: frozenset[str],
    waiting_statuses: frozenset[str],
) -> int:
    """How many of the driver's active documents the batch waits for:
    those of a counted type (default DMER) in a waiting status (default
    Uploaded). Both lists come from configuration."""
    documents = mercury_driver.get("active_documents") or []
    return sum(
        1
        for d in documents
        if isinstance(d, dict)
        and str(d.get("document_type", "")).strip().lower() in counted_types
        and str(d.get("document_status", "")).strip().lower() in waiting_statuses
    )


def _mercury_driver(record: dict[str, Any]) -> MercuryDriver:
    licence = normalize_licence(str(record.get("licence_number") or ""))
    if licence is None:
        raise DriverLookupValidationError("Mercury driver has no valid licence number")
    return MercuryDriver(
        licence_number=licence,
        mercury_driver_id=record.get("driver_id") or None,
        first_name=record.get("first_name") or None,
        last_name=record.get("last_name") or None,
    )


def _manual(reason: str, driver_key: str | None = None) -> dict:
    result = {"manual_review": True, "reason": reason}
    if driver_key:
        result["driver_key"] = driver_key
    return result


def licence_check(driver_licence: str, licence_read: str | None) -> str | None:
    """Whether the page's licence confirms the driver Mercury linked the DMER
    to: None when it does, else :data:`LICENCE_MISMATCH` (a different licence)
    or :data:`LICENCE_NOT_VERIFIED` (none readable). Both are canonical."""
    if not licence_read:
        return LICENCE_NOT_VERIFIED
    return None if licence_read == driver_licence else LICENCE_MISMATCH


async def driver_lookup_activity(payload: dict) -> dict:
    """Resolve the document's driver, or route it to manual review."""
    document_id = _input(payload)
    engine = None
    with document_id_context(document_id):
        _log.info("driver lookup: triggered")
        try:
            engine = await _get_async_engine()
            async with driver_lookup_session(engine, document_id) as repository:
                run = await repository.start_or_resume(now=datetime.now(UTC))
                if run.completed is not None:
                    _log.info("driver lookup: returning committed result")
                    done = run.completed
                    if done.manual_review_reason:
                        return _manual(done.manual_review_reason, done.driver_key)
                    return {"driver_key": done.driver_key}
                try:
                    check = None
                    if run.driver_key and run.driver_licence:
                        licence, resolved_by = run.driver_licence, MERCURY_SUPPLIED
                        check = licence_check(licence, run.licence_read)
                    elif run.licence_read:
                        licence, resolved_by = run.licence_read, LICENCE_LOOKUP
                    else:
                        return await _route_to_review(
                            repository, run.run_id, LICENCE_UNREADABLE, document_id
                        )

                    client = MercuryClient()
                    drivers = await _run_sync(client.get_driver_by_licence, licence)
                    if not drivers or len(drivers) > 1:
                        return await _route_to_review(
                            repository,
                            run.run_id,
                            DRIVER_NOT_FOUND if not drivers else DRIVER_AMBIGUOUS,
                            document_id,
                            looked_up_licence=licence,
                            looked_up_by=resolved_by,
                        )

                    settings = client.driver_settings
                    expected = expected_document_count(
                        drivers[0],
                        counted_types=settings.counted_document_types,
                        waiting_statuses=settings.waiting_document_statuses,
                    )
                    if check:
                        form_driver = await _run_sync(_form_driver, document_id)
                        driver_key, evaluation_id = (
                            await repository.licence_check_failed(
                                run.run_id,
                                reason=check,
                                mercury_driver=_mercury_driver(drivers[0]),
                                expected_document_count=expected,
                                form_licence=run.licence_read,
                                form_driver=form_driver,
                                now=datetime.now(UTC),
                            )
                        )
                        _log.warning(
                            "driver lookup: page licence does not confirm Mercury's "
                            "driver; routed to manual review",
                            extra={
                                "run_id": run.run_id,
                                "reason": check,
                                "driver_key": driver_key,
                                "driver_evaluation_id": evaluation_id,
                            },
                        )
                        return _manual(check, driver_key)
                    driver_key, evaluation_id = await repository.attach_driver(
                        run.run_id,
                        mercury_driver=_mercury_driver(drivers[0]),
                        expected_document_count=expected,
                        resolved_by=resolved_by,
                        licence_mismatch=False,
                        now=datetime.now(UTC),
                    )
                    _log.info(
                        "driver lookup: resolved",
                        extra={
                            "run_id": run.run_id,
                            "driver_key": driver_key,
                            "driver_evaluation_id": evaluation_id,
                            "resolved_by": resolved_by,
                            "expected_document_count": expected,
                        },
                    )
                    return {"driver_key": driver_key}
                except Exception as exc:
                    try:
                        await repository.fail(
                            run.run_id,
                            ended_at=datetime.now(UTC),
                            error_code=type(exc).__name__,
                            error_detail="Driver resolution attempt failed; see error_code.",
                        )
                    except Exception:  # noqa: BLE001 - keep the original failure
                        _log.error("driver lookup: unable to record failed attempt")
                    raise
        except (
            DriverLookupValidationError,
            DriverLookupBusyError,
            DriverLookupNotReadyError,
            DriverLookupStateError,
        ):
            raise
        except Exception as exc:  # noqa: BLE001 - sanitize before Durable serialization
            if isinstance(exc, MercuryLookupError) and not exc.retryable:
                _log.error(
                    "driver lookup: Mercury rejected the lookup",
                    extra={"status": exc.status},
                )
                raise DriverLookupMercuryRejectedError(
                    f"Mercury rejected the driver lookup (HTTP {exc.status})"
                ) from None
            _log.error(
                "driver lookup: operational failure",
                extra={"error_code": type(exc).__name__},
            )
            raise DriverLookupActivityError(
                "Driver Lookup dependency or persistence failure"
            ) from None
        finally:
            if engine is not None:
                try:
                    await engine.dispose()
                except Exception:  # noqa: BLE001 - cleanup must not replace a result
                    _log.error("driver lookup: unable to dispose database engine")


def _form_driver(document_id: str) -> FormDriver:
    """The driver's details as read from the form (``combined.json``), for the
    fallback note. Best effort: empty without ``BLOB_ACCOUNT_URL`` or when the
    file can't be read -- the note then goes without them."""
    account_url = os.environ.get("BLOB_ACCOUNT_URL", "").strip()
    if not account_url:
        return FormDriver()
    try:
        blob = BlobClient(account_url)
    except Exception as exc:  # noqa: BLE001 - the note goes without the details
        _log.warning(
            "driver lookup: no blob client for the form's driver details",
            extra={"error": type(exc).__name__},
        )
        return FormDriver()
    return read_form_driver(blob, document_id)


async def _route_to_review(
    repository,
    run_id: int,
    reason: str,
    document_id: str,
    *,
    looked_up_licence: str | None = None,
    looked_up_by: str | None = None,
) -> dict:
    """MANUAL_REVIEW with *reason*. The note names the licence Mercury was
    searched with and whether it was Mercury's driver's or the form's."""
    form_driver = await _run_sync(_form_driver, document_id)
    await repository.manual_review(
        run_id,
        reason=reason,
        now=datetime.now(UTC),
        form_driver=form_driver,
        looked_up_licence=looked_up_licence,
        looked_up_by=looked_up_by,
    )
    _log.warning("driver lookup: routed to manual review", extra={"reason": reason})
    return _manual(reason)


# Errors retrying can't fix: returned as a poison result for the orchestrator
# to route to MANUAL_REVIEW, instead of being retried.
POISON = (
    DriverLookupValidationError,
    DriverLookupStateError,
    DriverLookupMercuryRejectedError,
)


def register(app: df.DFApp) -> None:
    """Register the Driver Lookup activity on *app* (called once from
    function_app.py); kept out of import time like ``normalize.register``."""

    @app.function_name(name=ACTIVITY_NAME)
    @app.activity_trigger(input_name="payload")
    async def _driver_lookup(payload: dict) -> dict:
        return await poison_as_result(driver_lookup_activity(payload), POISON)
