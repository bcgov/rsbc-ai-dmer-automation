"""The Outbox Publisher: drains ``mercury_outbox`` to Mercury.

See docs/development/stages/09-reliability-components.md (architecture v2.1
4.6.1). A timer function calls :func:`publish_due` about once a minute:

1. **Claim** up to ``batch_size`` documents with a PENDING row that is due,
   with *all* their PENDING rows, oldest first, skipping rows another run has
   locked. Claiming leases the rows (``next_attempt_at`` moved ``lease``
   ahead), so a run that dies mid-send leaves them to be retried, not lost.
2. **Send** each document's rows in :data:`OPERATION_ORDER` (driver, case,
   duplicate, outcome), with the row's idempotency key, outside any
   transaction. A failure stops that document: the rows after it wait for
   the failed one, so an outcome is never written before its driver or case.
3. **Record**: ``SENT`` (``sent_at``, ``mercury_response``); or the attempt
   count, ``last_error`` and an exponential-backoff ``next_attempt_at``; or
   ``FAILED`` when Mercury rejected the write (a 4xx retrying won't fix) or
   after ``max_attempts`` -- logged at ERROR for the alert. The document's
   later rows then fail too ("blocked"), rather than being sent out of order;
   a person resolves the document. **Except the outcome after a failed
   driver link**: when ``MAP_DRIVER`` (Mercury's ``add_driver``) fails for
   good, the outcome still goes, as a processing error sent to Intake with the
   error in its notes (``driver_link_error`` on its payload), followed by the
   driver's licence, first name and surname as read from the form
   (``form_driver_note``, read once from ``combined.json`` when the link
   fails -- best effort); only the case write is blocked. Likewise when ``CREATE_CASE`` (``add_case``) fails for
   good: the outcome goes as usual, the error added to its notes
   (``case_error``), and the document stays ``POSTING`` with the ``FAILED``
   row for a person. While either is being retried, the outcome waits.
   Before ``MAP_DRIVER`` is sent, when Mercury's record of the driver lacks
   a first name or surname, both names are taken from the form
   (``combined.json``) if the form's licence and surname agree with
   Mercury's -- saved on the row with
   ``names_from_form``, and ``add_driver``'s comment says so
   (:func:`dmer_common.form_driver.fill_names_from_form`). Without it the
   link fails as before (Mercury needs both names).
   Once ``MAP_DRIVER`` is sent, ``add_driver``'s answer about the driver's
   active case (``driverOpenCase``) is saved on the document's ``CREATE_CASE``
   row (``driver_linked``, ``driver_open_case``), which decides the case.
4. **Roll up**: a document whose rows are all ``SENT`` goes ``POSTING`` ->
   ``COMPLETED``. A document whose driver link failed but whose outcome was
   sent (as an error, to Intake) goes ``POSTING`` -> ``MANUAL_REVIEW``: Intake
   has it, and its ``FAILED`` rows stay as the record. A ``DECIDED`` driver
   evaluation goes to ``POSTED`` once every document of the batch is
   finished -- all rows ``SENT``, or handed to Intake that way. Documents
   already in ``MANUAL_REVIEW`` (fallback outcomes) keep their status.

Logs carry ids, operations, keys and HTTP statuses only -- payloads carry
clinical content and licences.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from ..form_driver import (
    FORM_UNREADABLE,
    FormDriver,
    fill_names_from_form,
    names_complete,
)
from ..mercury_client import MercuryClient, MercuryWriteError
from ..telemetry import get_logger
from .dmer_document import dmer_document
from .driver_decision import dmer_decision, driver_evaluation
from .mercury_outbox import OPERATION_ORDER, OutboxOperation, mercury_outbox

_log = get_logger(__name__)

_ORDER = {op.value: i for i, op in enumerate(OPERATION_ORDER)}

# When a row of the key's operation fails for good, the outcome still goes,
# carrying the error under _FAILURE_PAYLOAD_KEY (its notes say so): after a
# failed driver link, as a processing error for Intake (the case write is
# blocked); after a failed case, as usual.
_RELEASED_ON_FAILURE: dict[str, frozenset[str]] = {
    OutboxOperation.MAP_DRIVER.value: frozenset({OutboxOperation.UPDATE_OUTCOME.value}),
    OutboxOperation.CREATE_CASE.value: frozenset(
        {OutboxOperation.UPDATE_OUTCOME.value}
    ),
}
_FAILURE_PAYLOAD_KEY: dict[str, str] = {
    OutboxOperation.MAP_DRIVER.value: "driver_link_error",
    OutboxOperation.CREATE_CASE.value: "case_error",
}


@dataclass(frozen=True)
class PublisherSettings:
    batch_size: int = 20  # documents per run (Mercury throttling: M-10)
    max_attempts: int = 10
    backoff_initial: timedelta = timedelta(minutes=1)
    backoff_max: timedelta = timedelta(hours=1)
    lease: timedelta = timedelta(minutes=5)


@dataclass(frozen=True)
class ClaimedRow:
    id: str
    document_id: str
    operation: str
    payload: dict[str, Any]  # clinical content: never log
    idempotency_key: str
    attempt_count: int


@dataclass
class PublishSummary:
    documents: int = 0
    sent: int = 0
    retrying: int = 0
    failed: int = 0
    documents_completed: int = 0
    documents_manual_review: int = 0
    evaluations_posted: int = 0
    errors: list[str] = field(default_factory=list)


def backoff(attempts: int, settings: PublisherSettings) -> timedelta:
    """Wait before the next attempt, after *attempts* failed ones: doubling
    from ``backoff_initial``, capped at ``backoff_max``."""
    wait = settings.backoff_initial * (2 ** max(attempts - 1, 0))
    return min(wait, settings.backoff_max)


async def claim_due(
    engine: AsyncEngine, *, now: datetime, settings: PublisherSettings
) -> dict[str, list[ClaimedRow]]:
    """Lease the PENDING rows of up to ``batch_size`` documents with a due
    row, oldest first. Returns ``{document_id: rows in OPERATION_ORDER}``."""
    o = mercury_outbox
    due = (
        select(o.c.document_id)
        .where(o.c.status == "PENDING", o.c.next_attempt_at <= now)
        .group_by(o.c.document_id)
        .order_by(func.min(o.c.next_attempt_at))
        .limit(settings.batch_size)
    )
    async with engine.begin() as conn:
        rows = (
            await conn.execute(
                select(
                    o.c.id,
                    o.c.document_id,
                    o.c.operation,
                    o.c.payload,
                    o.c.idempotency_key,
                    o.c.attempt_count,
                )
                .where(o.c.status == "PENDING", o.c.document_id.in_(due))
                .with_for_update(skip_locked=True)
            )
        ).all()
        if rows:
            await conn.execute(
                update(o)
                .where(o.c.id.in_([r.id for r in rows]))
                .values(next_attempt_at=now + settings.lease)
            )
    claimed: dict[str, list[ClaimedRow]] = {}
    for r in rows:
        claimed.setdefault(str(r.document_id), []).append(
            ClaimedRow(
                id=str(r.id),
                document_id=str(r.document_id),
                operation=str(r.operation),
                payload=r.payload,
                idempotency_key=r.idempotency_key,
                attempt_count=r.attempt_count,
            )
        )
    for doc_rows in claimed.values():
        doc_rows.sort(key=lambda r: _ORDER[r.operation])
    return claimed


async def _record_sent(
    engine: AsyncEngine, row: ClaimedRow, response: dict[str, Any], now: datetime
) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            update(mercury_outbox)
            .where(mercury_outbox.c.id == row.id, mercury_outbox.c.status == "PENDING")
            .values(
                status="SENT",
                sent_at=now,
                mercury_response=response,
                attempt_count=row.attempt_count + 1,
                last_error=None,
            )
        )


async def _record_failure(
    engine: AsyncEngine,
    row: ClaimedRow,
    later: list[ClaimedRow],
    error: MercuryWriteError,
    *,
    now: datetime,
    settings: PublisherSettings,
    released: Collection[str] = (),
) -> str:
    """Record a failed attempt; returns the row's new status. The rows after
    it (*later*) wait until its next attempt, or fail with it as blocked --
    except, when it fails for good, those whose operation is in *released*:
    they are left PENDING for the caller to send."""
    attempts = row.attempt_count + 1
    give_up = not error.retryable or attempts >= settings.max_attempts
    next_at = now + backoff(attempts, settings)
    if give_up:
        later = [r for r in later if r.operation not in released]
    async with engine.begin() as conn:
        await conn.execute(
            update(mercury_outbox)
            .where(mercury_outbox.c.id == row.id, mercury_outbox.c.status == "PENDING")
            .values(
                status="FAILED" if give_up else "PENDING",
                attempt_count=attempts,
                last_error=str(error)[:500],
                next_attempt_at=None if give_up else next_at,
            )
        )
        if later:
            values: dict[str, Any] = (
                {
                    "status": "FAILED",
                    "next_attempt_at": None,
                    "last_error": f"blocked: {row.operation} failed",
                }
                if give_up
                else {"next_attempt_at": next_at}
            )
            await conn.execute(
                update(mercury_outbox)
                .where(
                    mercury_outbox.c.id.in_([r.id for r in later]),
                    mercury_outbox.c.status == "PENDING",
                )
                .values(**values)
            )
    return "FAILED" if give_up else "PENDING"


async def _with_failure(
    engine: AsyncEngine,
    row: ClaimedRow,
    key: str,
    error: MercuryWriteError,
    extra: dict[str, Any] | None = None,
) -> ClaimedRow:
    """*row* (an outcome) marked with an earlier write's error under *key*
    (and *extra*), saved on the row so a retry sends it the same way."""
    return await _with_payload(engine, row, {key: str(error)[:300], **(extra or {})})


async def _form_driver_extra(
    reader: Callable[[str], str] | None, document_id: str
) -> dict[str, Any]:
    """``{"form_driver_note": ...}`` for an outcome after a failed driver
    link -- the driver's details as read from the form -- or ``{}`` when
    there is no reader or nothing could be read. Never raises: the outcome
    goes without the details rather than not at all."""
    if reader is None:
        return {}
    try:
        note = await asyncio.to_thread(reader, document_id)
    except Exception as exc:  # noqa: BLE001 - the outcome must still go
        _log.warning(
            "outbox: unable to read the form's driver details",
            extra={"document_id": document_id, "error": type(exc).__name__},
        )
        return {}
    return {"form_driver_note": note} if note else {}


async def _with_form_names(
    engine: AsyncEngine,
    row: ClaimedRow,
    reader: Callable[[str], FormDriver] | None,
    document_id: str,
) -> ClaimedRow:
    """A ``MAP_DRIVER`` *row* missing a name, with both names taken from the
    form when it agrees with Mercury's record (saved on the row, so a retry
    sends the same names). Otherwise the reason they weren't is saved on the
    row (``names_not_from_form``) and the pre-check fails the link with it,
    for the Intake note: no reader, the form unreadable, or it disagrees.
    Never raises; logs field names and reasons, never values."""
    if names_complete(row.payload):
        return row
    if reader is None:
        return await _without_form_names(engine, row, document_id, FORM_UNREADABLE)
    try:
        form = await asyncio.to_thread(reader, document_id)
    except Exception as exc:  # noqa: BLE001 - the link fails, with the reason
        _log.warning(
            "outbox: unable to read the form's driver names",
            extra={"document_id": document_id, "error": type(exc).__name__},
        )
        return await _without_form_names(engine, row, document_id, FORM_UNREADABLE)
    if form is None or form == FormDriver():
        return await _without_form_names(engine, row, document_id, FORM_UNREADABLE)
    fill = fill_names_from_form(row.payload, form)
    if not fill.filled:
        return await _without_form_names(engine, row, document_id, fill.skipped)
    _log.info(
        "outbox: driver names taken from the form",
        extra={"document_id": document_id, "names": list(fill.filled)},
    )
    extra = {k: fill.payload[k] for k in (*fill.filled, "names_from_form")}
    return await _with_payload(engine, row, extra)


async def _without_form_names(
    engine: AsyncEngine, row: ClaimedRow, document_id: str, reason: str | None
) -> ClaimedRow:
    """*row* with why the form's names weren't used (a reason code), saved so
    the failed link's note says so."""
    _log.info(
        "outbox: driver names not taken from the form",
        extra={"document_id": document_id, "reason": reason},
    )
    if not reason:
        return row
    return await _with_payload(engine, row, {"names_not_from_form": reason})


async def _with_payload(
    engine: AsyncEngine, row: ClaimedRow, extra: dict[str, Any]
) -> ClaimedRow:
    """*row* with *extra* merged into its payload, saved on the row so a
    retry sends it the same way."""
    payload = {**row.payload, **extra}
    async with engine.begin() as conn:
        await conn.execute(
            update(mercury_outbox)
            .where(mercury_outbox.c.id == row.id, mercury_outbox.c.status == "PENDING")
            .values(payload=payload)
        )
    return replace(row, payload=payload)


def _handed_to_intake(document_id_column):
    """SQL: the document is in MANUAL_REVIEW and its outcome was SENT -- e.g.
    sent as an error after its driver link failed. Finished, as far as
    posting goes: Intake has it in Mercury."""
    o, doc = mercury_outbox, dmer_document
    return and_(
        doc.c.pipeline_status == "MANUAL_REVIEW",
        exists().where(
            o.c.document_id == document_id_column,
            o.c.operation == OutboxOperation.UPDATE_OUTCOME.value,
            o.c.status == "SENT",
        ),
    )


async def _roll_up(
    engine: AsyncEngine, document_id: str, now: datetime
) -> tuple[bool, bool, bool]:
    """Move the document on once posting is over: POSTING -> COMPLETED when
    every row is SENT; POSTING -> MANUAL_REVIEW when its driver link failed
    but its outcome went (as an error, to Intake). Then DECIDED -> POSTED for
    its evaluation once every document of the batch is finished. Returns
    (completed, sent to manual review, posted)."""
    o, doc, dec, ev = mercury_outbox, dmer_document, dmer_decision, driver_evaluation
    async with engine.begin() as conn:
        unsent = (
            await conn.execute(
                select(func.count())
                .select_from(o)
                .where(o.c.document_id == document_id, o.c.status != "SENT")
            )
        ).scalar_one()
        completed = manual_review = False
        if unsent:
            outcome_sent_as_error = exists().where(
                o.c.document_id == document_id,
                o.c.operation == OutboxOperation.UPDATE_OUTCOME.value,
                o.c.status == "SENT",
                o.c.payload.has_key("driver_link_error"),
            )
            manual_review = (
                await conn.execute(
                    update(doc)
                    .where(
                        doc.c.id == document_id,
                        doc.c.pipeline_status == "POSTING",
                        outcome_sent_as_error,
                    )
                    .values(pipeline_status="MANUAL_REVIEW", updated_at=now)
                    .returning(doc.c.id)
                )
            ).first() is not None
            if not manual_review:
                return False, False, False
        else:
            completed = (
                await conn.execute(
                    update(doc)
                    .where(doc.c.id == document_id, doc.c.pipeline_status == "POSTING")
                    .values(pipeline_status="COMPLETED", updated_at=now)
                    .returning(doc.c.id)
                )
            ).first() is not None
        evaluation_id = (
            await conn.execute(
                select(dec.c.driver_evaluation_id).where(
                    dec.c.document_id == document_id
                )
            )
        ).scalar_one_or_none()
        if evaluation_id is None:
            return completed, manual_review, False
        batch = select(dec.c.document_id).where(
            dec.c.driver_evaluation_id == evaluation_id
        )
        handed_to_intake = select(doc.c.id).where(
            doc.c.id.in_(batch), _handed_to_intake(doc.c.id)
        )
        batch_unsent = (
            await conn.execute(
                select(func.count())
                .select_from(o)
                .where(
                    o.c.document_id.in_(batch),
                    o.c.document_id.not_in(handed_to_intake),
                    o.c.status != "SENT",
                )
            )
        ).scalar_one()
        posted = False
        if not batch_unsent:
            posted = (
                await conn.execute(
                    update(ev)
                    .where(ev.c.id == evaluation_id, ev.c.status == "DECIDED")
                    .values(status="POSTED")
                    .returning(ev.c.id)
                )
            ).first() is not None
        return completed, manual_review, posted


async def publish_due(
    engine: AsyncEngine,
    client: MercuryClient,
    *,
    settings: PublisherSettings | None = None,
    clock: Callable[[], datetime],
    form_driver_note: Callable[[str], str] | None = None,
    form_driver: Callable[[str], FormDriver] | None = None,
) -> PublishSummary:
    """One publisher run: claim, send in order, record, roll up.

    *form_driver_note*: document id -> the driver's details as read from the
    form (:func:`dmer_common.form_driver.form_driver_note`), added to the
    outcome's notes when ``add_driver`` fails for good. Without it the
    outcome goes with the error alone.

    *form_driver*: document id -> the driver's details as read from the form
    (:func:`dmer_common.form_driver.read_form_driver`), for a ``MAP_DRIVER``
    whose Mercury record lacks a name (both names are then taken from the
    form). Without it no name is taken from the
    form."""
    settings = settings or PublisherSettings()
    summary = PublishSummary()
    claimed = await claim_due(engine, now=clock(), settings=settings)
    summary.documents = len(claimed)
    for document_id, rows in claimed.items():
        queue = list(rows)
        while queue:
            row = queue.pop(0)
            if row.operation == OutboxOperation.MAP_DRIVER.value:
                row = await _with_form_names(engine, row, form_driver, document_id)
            log = {
                "document_id": document_id,
                "operation": row.operation,
                "idempotency_key": row.idempotency_key,
                "attempt": row.attempt_count + 1,
            }
            try:
                response = await asyncio.to_thread(
                    client.send_outbox, row.operation, row.payload, row.idempotency_key
                )
            except MercuryWriteError as exc:
                released = _RELEASED_ON_FAILURE.get(row.operation, frozenset())
                status = await _record_failure(
                    engine,
                    row,
                    queue,
                    exc,
                    now=clock(),
                    settings=settings,
                    released=released,
                )
                if status == "FAILED":
                    summary.failed += 1
                    _log.error(
                        "outbox row failed permanently",
                        extra={
                            **log,
                            "http_status": exc.status,
                            "retryable": exc.retryable,
                        },
                    )
                else:
                    summary.retrying += 1
                    _log.warning(
                        "outbox row will be retried",
                        extra={**log, "http_status": exc.status},
                    )
                if status == "FAILED" and released:
                    # Send what still goes (the outcome, as an error for
                    # Intake); the rest of the document is blocked.
                    key = _FAILURE_PAYLOAD_KEY[row.operation]
                    extra = (
                        await _form_driver_extra(form_driver_note, document_id)
                        if row.operation == OutboxOperation.MAP_DRIVER.value
                        else {}
                    )
                    queue = [
                        await _with_failure(engine, r, key, exc, extra)
                        for r in queue
                        if r.operation in released
                    ]
                    continue
                break  # the rest of this document waits for this row
            await _record_sent(engine, row, response, clock())
            summary.sent += 1
            _log.info("outbox row sent", extra=log)
            if row.operation == OutboxOperation.MAP_DRIVER.value:
                # The driver is now linked: the DMER's case is decided from
                # what add_driver said about the driver's active case.
                open_case = (
                    response.get("driverOpenCase")
                    if isinstance(response, dict)
                    else None
                )
                queue = [
                    (
                        await _with_payload(
                            engine,
                            r,
                            {"driver_linked": True, "driver_open_case": open_case},
                        )
                        if r.operation == OutboxOperation.CREATE_CASE.value
                        else r
                    )
                    for r in queue
                ]
        completed, manual_review, posted = await _roll_up(engine, document_id, clock())
        summary.documents_completed += completed
        summary.documents_manual_review += manual_review
        summary.evaluations_posted += posted
        if manual_review:
            _log.warning(
                "outbox: outcome sent as an error after a failed driver link; "
                "document handed to Intake",
                extra={"document_id": document_id},
            )
    _log.info(
        "outbox publisher run",
        extra={
            "documents": summary.documents,
            "sent": summary.sent,
            "retrying": summary.retrying,
            "failed": summary.failed,
            "documents_completed": summary.documents_completed,
            "documents_manual_review": summary.documents_manual_review,
            "evaluations_posted": summary.evaluations_posted,
        },
    )
    return summary


__all__ = [
    "ClaimedRow",
    "OutboxOperation",
    "PublishSummary",
    "PublisherSettings",
    "backoff",
    "claim_due",
    "publish_due",
]
