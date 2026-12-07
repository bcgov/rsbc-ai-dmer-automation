"""DB unit of work for the Driver Lookup activity.

See docs/development/stages/03-document-orchestration.md ("Activity: Resolve
Driver"). Like Normalize and Rule Engine, every write for one document goes
through one connection holding a per-document advisory lock.

A resolved document, in one transaction:

- upserts ``driver`` on its canonical licence (names and Mercury id refreshed);
- attaches ``driver_key`` to the document, with how it was resolved and
  whether the page's licence disagreed with Mercury's driver;
- creates or attaches the driver's open ``driver_evaluation`` and **sets**
  ``expected_document_count`` from Mercury (set, never incremented, so a
  retry rewrites the same value);
- marks the ``DRIVER_LOOKUP`` stage run ``SUCCEEDED``.

A document that can't be resolved goes to ``MANUAL_REVIEW``, with the reason
as the stage run's ``error_code``, and a ``processing_error`` row
(``PERMANENT_BUSINESS``: the pipeline worked; question I-12 sends these to a human).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Final

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Integer,
    MetaData,
    Table,
    Text,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from ..form_driver import FormDriver, form_driver_note
from ._advisory import advisory_lock_session
from .dmer_document import _pipeline_status_enum
from .dmer_stage_run import dmer_stage_run
from .driver import driver, normalize_licence_number
from .driver_batch import count_into_open_batch
from .mercury_outbox import fallback_comment, fallback_rows, queue_outbox_rows
from .processing_error import FailureCategory, record_processing_error

metadata = MetaData()

# The dmer_document columns this stage reads and writes (V0001, V0005).
_document = Table(
    "dmer_document",
    metadata,
    Column("id", PG_UUID(as_uuid=False), primary_key=True),
    Column("document_guid", PG_UUID(as_uuid=False)),
    Column("driver_key", PG_UUID(as_uuid=False)),
    Column("pipeline_status", _pipeline_status_enum),
    Column("attempt_count", Integer),
    Column("updated_at", DateTime(timezone=True)),
    Column("driver_resolved_by", Text),
    Column("licence_mismatch", Boolean),
)
_extraction = Table(
    "dmer_extraction",
    metadata,
    Column("document_id", PG_UUID(as_uuid=False), primary_key=True),
    Column("licence_number_read", Text),
)
_driver_evaluation = Table(
    "driver_evaluation",
    metadata,
    Column(
        "id",
        PG_UUID(as_uuid=False),
        primary_key=True,
        server_default="gen_random_uuid()",
    ),
    Column("driver_key", PG_UUID(as_uuid=False), nullable=False),
    Column("open", Boolean, nullable=False),
    Column("expected_document_count", Integer),
    Column("last_mercury_check_at", DateTime(timezone=True)),
)

# How the driver was decided (dmer_document.driver_resolved_by).
MERCURY_SUPPLIED: Final = "MERCURY_SUPPLIED"
LICENCE_LOOKUP: Final = "LICENCE_LOOKUP"

# Why a document went to manual review (the stage run's error_code). The
# licence and Mercury details themselves are never stored here or logged.
LICENCE_UNREADABLE: Final = "LICENCE_UNREADABLE"
DRIVER_NOT_FOUND: Final = "DRIVER_NOT_FOUND"
DRIVER_AMBIGUOUS: Final = "DRIVER_AMBIGUOUS"
# The stored reason (stage run error_detail, processing_error message): no
# licence in it. The Mercury note names the licence -- see lookup_failure_note.
MANUAL_REVIEW_REASONS: Final = {
    LICENCE_UNREADABLE: "No readable licence on the page and none from Mercury.",
    DRIVER_NOT_FOUND: "Mercury's driver lookup found no driver for the licence.",
    DRIVER_AMBIGUOUS: (
        "Mercury's driver lookup found more than one driver for the licence."
    ),
}

DRIVER_FILE_NOT_FOUND: Final = (
    "The driver's file could not be found or mapped in Mercury."
)

# The DMER is linked to a driver in Mercury, but the licence on the form
# doesn't confirm it (decided 2026-12-01): the DMER goes to Intake as an
# error instead of being decided with Mercury's driver. It is still counted
# into that driver's batch, so the driver's other DMERs are decided without it.
LICENCE_MISMATCH: Final = "LICENCE_MISMATCH"
LICENCE_NOT_VERIFIED: Final = "LICENCE_NOT_VERIFIED"
# The stored reason (stage run error_detail, processing_error message): no
# licence in it. The Mercury note names both -- see licence_check_comment.
LICENCE_CHECK_REASONS: Final = {
    LICENCE_MISMATCH: (
        "The licence on the DMER form differs from the licence of the driver "
        "the DMER is linked to in Mercury."
    ),
    LICENCE_NOT_VERIFIED: (
        "No readable licence on the DMER form to check against the driver the "
        "DMER is linked to in Mercury."
    ),
}


def licence_check_comment(
    reason: str,
    *,
    mercury_licence: str,
    form_licence: str | None,
    form_driver: FormDriver | None = None,
) -> str:
    """The comment on a licence-check fallback: "Unable to AI process due to
    error", the two licences (the form's and that of the driver Mercury
    linked the DMER to), and the driver's names as read from the form (its
    licence is already in the sentence). Goes to Mercury -- PII, never log it."""
    if reason == LICENCE_MISMATCH:
        detail = (
            f"The licence number on the DMER form ({form_licence}) does not match "
            f"the licence of the driver this DMER is linked to in Mercury "
            f"({mercury_licence})."
        )
    elif reason == LICENCE_NOT_VERIFIED:
        detail = (
            "The licence number on the DMER form could not be read, so it could "
            "not be checked against the licence of the driver this DMER is linked "
            f"to in Mercury ({mercury_licence})."
        )
    else:
        raise ValueError(f"unknown licence check reason {reason!r}")
    names = replace(form_driver or FormDriver(), licence=None)
    return fallback_comment(detail, form_driver_note(names))


# Where the licence Driver Lookup searched Mercury with came from.
_LICENCE_SOURCE: Final = {
    MERCURY_SUPPLIED: "the licence of the driver this DMER is linked to in Mercury",
    LICENCE_LOOKUP: "the licence read from the DMER form",
}
_LOOKUP_RESULT: Final = {
    DRIVER_NOT_FOUND: "found no driver",
    DRIVER_AMBIGUOUS: "found more than one driver",
}


def lookup_failure_note(
    reason: str,
    *,
    looked_up_licence: str | None = None,
    looked_up_by: str | None = None,
    licence_read: str | None = None,
) -> str:
    """The reason, for the Mercury note: which licence Driver Lookup searched
    Mercury with (*looked_up_licence*) and where it came from (*looked_up_by*:
    Mercury's driver for the DMER, or the licence read from the form). When it
    was Mercury's and the form shows another licence, says so. Without the
    licence searched (or for an unreadable licence) it's the stored reason.
    Goes to Mercury -- PII, never log it."""
    licence = (looked_up_licence or "").strip()
    if (
        reason not in _LOOKUP_RESULT
        or not licence
        or looked_up_by not in _LICENCE_SOURCE
    ):
        return MANUAL_REVIEW_REASONS[reason]
    note = (
        f"Mercury's driver lookup {_LOOKUP_RESULT[reason]} for licence {licence}, "
        f"{_LICENCE_SOURCE[looked_up_by]}."
    )
    read = (licence_read or "").strip()
    if looked_up_by == MERCURY_SUPPLIED and read and read != licence:
        note += " The DMER form shows a different licence."
    return note


def unidentified_driver_comment(
    reason: str,
    licence_read: str | None,
    form_driver: FormDriver | None = None,
    *,
    looked_up_licence: str | None = None,
    looked_up_by: str | None = None,
) -> str:
    """The comment on an I-12/I-22 fallback: "Unable to AI process due to error", that the
    driver's file could not be found or mapped, the reason -- naming the licence
    searched and its source (:func:`lookup_failure_note`) -- and the driver's
    details as read from the form (*form_driver*, from ``combined.json``:
    licence, first name, surname). *licence_read* stands in for the licence
    when the form's can't be read. Goes to Mercury -- PII, never log it."""
    details = form_driver or FormDriver()
    licence = (licence_read or "").strip()
    if not details.licence and licence:
        details = replace(details, licence=licence)
    return fallback_comment(
        DRIVER_FILE_NOT_FOUND,
        lookup_failure_note(
            reason,
            looked_up_licence=looked_up_licence,
            looked_up_by=looked_up_by,
            licence_read=licence,
        ),
        form_driver_note(details),
    )


_STAGE = "DRIVER_LOOKUP"
_RUNNING = "RUNNING"
_SUCCEEDED = "SUCCEEDED"
_FAILED = "FAILED"
_READY = "EXTRACTED"
_NOT_READY = {"RECEIVED", "DOWNLOADED", "EXTRACTING"}


class DriverLookupBusyError(RuntimeError):
    """Another Driver Lookup session already holds the document lock."""

    def __init__(self) -> None:
        super().__init__("Driver resolution is already running for this document.")


class DriverLookupNotReadyError(RuntimeError):
    """The document hasn't been extracted yet."""

    def __init__(self) -> None:
        super().__init__("Driver resolution is not ready for this document.")


class DriverLookupStateError(RuntimeError):
    """Missing document or inconsistent Driver Lookup state."""

    def __init__(self) -> None:
        super().__init__("Driver resolution state is invalid for this operation.")


@dataclass(frozen=True)
class DriverLookupOutcome:
    """A committed result: the driver, or the manual-review reason (with the
    driver for a licence-check failure, whose DMER is in that driver's batch)."""

    driver_key: str | None
    manual_review_reason: str | None = None


@dataclass(frozen=True)
class DriverLookupRun:
    run_id: int
    attempt_no: int
    driver_key: str | None  # Mercury-supplied, set by Ingest
    driver_licence: str | None  # that driver's canonical licence
    licence_read: str | None  # canonical licence read off the page
    completed: DriverLookupOutcome | None = None


@dataclass(frozen=True)
class MercuryDriver:
    """The fields of Mercury's driver this stage stores."""

    licence_number: str
    mercury_driver_id: str | None
    first_name: str | None
    last_name: str | None


class DriverLookupRepository:
    """Driver Lookup DB operations bound to one dedicated async connection."""

    def __init__(self, conn: AsyncConnection, *, document_id: str) -> None:
        self._conn = conn
        self._document_id = document_id

    def _check_session(self) -> None:
        # A transparently reconnected connection would not own our advisory lock.
        if self._conn.closed or self._conn.invalidated:
            raise DriverLookupBusyError()

    async def start_or_resume(self, *, now: datetime) -> DriverLookupRun:
        """Start a new attempt, or return the committed outcome."""
        self._check_session()
        async with self._conn.begin():
            doc = (
                await self._conn.execute(
                    select(_document.c.pipeline_status, _document.c.driver_key)
                    .where(_document.c.id == self._document_id)
                    .with_for_update()
                )
            ).first()
            if doc is None:
                raise DriverLookupStateError()
            status, driver_key = doc
            if status in _NOT_READY:
                raise DriverLookupNotReadyError()

            last = (
                await self._conn.execute(
                    select(
                        dmer_stage_run.c.id,
                        dmer_stage_run.c.attempt_no,
                        dmer_stage_run.c.status,
                        dmer_stage_run.c.error_code,
                    )
                    .where(
                        dmer_stage_run.c.document_id == self._document_id,
                        dmer_stage_run.c.stage == _STAGE,
                        dmer_stage_run.c.status != _RUNNING,
                    )
                    .order_by(
                        dmer_stage_run.c.attempt_no.desc(), dmer_stage_run.c.id.desc()
                    )
                    .limit(1)
                )
            ).first()
            if last is not None and last[2] == _SUCCEEDED and driver_key:
                return DriverLookupRun(
                    last[0],
                    last[1],
                    driver_key,
                    None,
                    None,
                    DriverLookupOutcome(driver_key),
                )
            if status == "MANUAL_REVIEW":
                if last is not None and last[3] in MANUAL_REVIEW_REASONS:
                    return DriverLookupRun(
                        last[0],
                        last[1],
                        None,
                        None,
                        None,
                        DriverLookupOutcome(None, last[3]),
                    )
                if last is not None and last[3] in LICENCE_CHECK_REASONS and driver_key:
                    return DriverLookupRun(
                        last[0],
                        last[1],
                        driver_key,
                        None,
                        None,
                        DriverLookupOutcome(driver_key, last[3]),
                    )
                raise DriverLookupStateError()  # sent to review by another stage
            if status != _READY:
                raise DriverLookupStateError()

            driver_licence = None
            if driver_key:
                driver_licence = (
                    await self._conn.execute(
                        select(driver.c.licence_number).where(
                            driver.c.driver_key == driver_key
                        )
                    )
                ).scalar_one_or_none()
            licence_read = (
                await self._conn.execute(
                    select(_extraction.c.licence_number_read).where(
                        _extraction.c.document_id == self._document_id
                    )
                )
            ).scalar_one_or_none()

            await self._conn.execute(
                dmer_stage_run.update()
                .where(
                    dmer_stage_run.c.document_id == self._document_id,
                    dmer_stage_run.c.stage == _STAGE,
                    dmer_stage_run.c.status == _RUNNING,
                )
                .values(
                    status=_FAILED,
                    ended_at=now,
                    error_code="InterruptedAttempt",
                    error_detail="Interrupted attempt.",
                )
            )
            max_attempt = (
                await self._conn.execute(
                    select(func.max(dmer_stage_run.c.attempt_no)).where(
                        dmer_stage_run.c.document_id == self._document_id,
                        dmer_stage_run.c.stage == _STAGE,
                    )
                )
            ).scalar_one()
            attempt_no = (max_attempt or 0) + 1
            await self._conn.execute(
                _document.update()
                .where(_document.c.id == self._document_id)
                .values(attempt_count=_document.c.attempt_count + 1, updated_at=now)
            )
            run_id = (
                await self._conn.execute(
                    dmer_stage_run.insert()
                    .values(
                        document_id=self._document_id,
                        stage=_STAGE,
                        status=_RUNNING,
                        attempt_no=attempt_no,
                        started_at=now,
                    )
                    .returning(dmer_stage_run.c.id)
                )
            ).scalar_one()
            return DriverLookupRun(
                run_id, attempt_no, driver_key, driver_licence, licence_read
            )

    async def attach_driver(
        self,
        run_id: int,
        *,
        mercury_driver: MercuryDriver,
        expected_document_count: int,
        resolved_by: str,
        licence_mismatch: bool,
        now: datetime,
    ) -> tuple[str, str]:
        """Attach the driver and its open evaluation; returns
        ``(driver_key, driver_evaluation_id)``."""
        self._check_session()
        async with self._conn.begin():
            await self._finish_stage(run_id, status=_SUCCEEDED, now=now)
            return await self._attach(
                mercury_driver=mercury_driver,
                expected_document_count=expected_document_count,
                resolved_by=resolved_by,
                licence_mismatch=licence_mismatch,
                now=now,
            )

    async def licence_check_failed(
        self,
        run_id: int,
        *,
        reason: str,
        mercury_driver: MercuryDriver,
        expected_document_count: int,
        form_licence: str | None,
        form_driver: FormDriver | None,
        now: datetime,
    ) -> tuple[str, str]:
        """The DMER is linked to a driver in Mercury but the form's licence
        doesn't confirm it (*reason*: :data:`LICENCE_MISMATCH` or
        :data:`LICENCE_NOT_VERIFIED`). In one transaction: attach Mercury's
        driver and open evaluation (as :meth:`attach_driver`), route the
        document to ``MANUAL_REVIEW``, count it into the driver's open batch
        (finished, so the Decision Gateway decides the driver's other DMERs
        without waiting for it), record the processing error and queue its
        error outcome for Intake with :func:`licence_check_comment`.

        Returns ``(driver_key, driver_evaluation_id)``; the caller signals the
        driver.
        """
        if reason not in LICENCE_CHECK_REASONS:
            raise ValueError(f"unknown licence check reason {reason!r}")
        self._check_session()
        async with self._conn.begin():
            await self._finish_stage(
                run_id,
                status=_FAILED,
                now=now,
                error_code=reason,
                error_detail=LICENCE_CHECK_REASONS[reason],
            )
            driver_key, evaluation_id = await self._attach(
                mercury_driver=mercury_driver,
                expected_document_count=expected_document_count,
                resolved_by=MERCURY_SUPPLIED,
                licence_mismatch=reason == LICENCE_MISMATCH,
                now=now,
            )
            routed = await self._conn.execute(
                _document.update()
                .where(
                    _document.c.id == self._document_id,
                    _document.c.pipeline_status == _READY,
                )
                .values(pipeline_status="MANUAL_REVIEW", updated_at=now)
                .returning(_document.c.document_guid)
            )
            guid = routed.scalar_one_or_none()
            if guid is None:
                raise DriverLookupStateError()
            await count_into_open_batch(
                self._conn,
                driver_key=driver_key,
                document_id=self._document_id,
                now=now,
            )
            await record_processing_error(
                self._conn,
                document_id=self._document_id,
                stage=_STAGE,
                category=FailureCategory.PERMANENT_BUSINESS,
                reason_code=reason,
                message=LICENCE_CHECK_REASONS[reason],
                now=now,
            )
            await queue_outbox_rows(
                self._conn,
                fallback_rows(
                    source_id=f"{self._document_id}:FALLBACK",
                    document_id=self._document_id,
                    document_guid=str(guid),
                    comment=licence_check_comment(
                        reason,
                        mercury_licence=normalize_licence_number(
                            mercury_driver.licence_number
                        ),
                        form_licence=form_licence,
                        form_driver=form_driver,
                    ),
                ),
                now=now,
            )
            return driver_key, evaluation_id

    async def _attach(
        self,
        *,
        mercury_driver: MercuryDriver,
        expected_document_count: int,
        resolved_by: str,
        licence_mismatch: bool,
        now: datetime,
    ) -> tuple[str, str]:
        """Upsert the driver, attach it to the document and open (or update)
        its evaluation, inside the caller's transaction."""
        licence = normalize_licence_number(mercury_driver.licence_number)
        values = {
            "mercury_driver_id": mercury_driver.mercury_driver_id,
            "first_name": mercury_driver.first_name,
            "last_name": mercury_driver.last_name,
            "last_synced_at": now,
        }
        driver_key = (
            await self._conn.execute(
                pg_insert(driver)
                .values(licence_number=licence, **values)
                .on_conflict_do_update(
                    index_elements=[driver.c.licence_number], set_=values
                )
                .returning(driver.c.driver_key)
            )
        ).scalar_one()
        attached = await self._conn.execute(
            _document.update()
            .where(
                _document.c.id == self._document_id,
                _document.c.pipeline_status == _READY,
            )
            .values(
                driver_key=driver_key,
                driver_resolved_by=resolved_by,
                licence_mismatch=licence_mismatch,
                updated_at=now,
            )
            .returning(_document.c.id)
        )
        if attached.first() is None:
            raise DriverLookupStateError()
        evaluation = {
            "expected_document_count": expected_document_count,
            "last_mercury_check_at": now,
        }
        evaluation_id = (
            await self._conn.execute(
                pg_insert(_driver_evaluation)
                .values(
                    driver_key=driver_key, open=True, **evaluation
                )  # status: WAITING
                # The one open evaluation per driver (V0009's partial
                # unique index); closed, decided batches don't conflict.
                .on_conflict_do_update(
                    index_elements=["driver_key"],
                    index_where=_driver_evaluation.c.open,
                    set_=evaluation,
                )
                .returning(_driver_evaluation.c.id)
            )
        ).scalar_one()
        return str(driver_key), str(evaluation_id)

    async def manual_review(
        self,
        run_id: int,
        *,
        reason: str,
        now: datetime,
        form_driver: FormDriver | None = None,
        looked_up_licence: str | None = None,
        looked_up_by: str | None = None,
    ) -> None:
        """Route the document to MANUAL_REVIEW with *reason* (a
        :data:`MANUAL_REVIEW_REASONS` code), and queue its fallback outcome.

        I-12/I-22: a DMER whose driver's file can't be found or mapped goes to
        Intake as IN, with a comment saying so, the reason -- the licence
        Mercury was searched with (*looked_up_licence*) and whether it was
        Mercury's driver's or the form's (*looked_up_by*: ``MERCURY_SUPPLIED`` /
        ``LICENCE_LOOKUP``) -- and the driver's details as read from the form
        (*form_driver*, read by the caller from ``combined.json``; the page's
        licence when it has none); no driver file is created. Without a driver there
        is no driver evaluation (so no ``dmer_decision`` row): the outcome is
        the ``UPDATE_OUTCOME`` outbox row alone, in the same transaction.
        """
        if reason not in MANUAL_REVIEW_REASONS:
            raise ValueError(f"unknown manual review reason {reason!r}")
        if looked_up_by not in (None, *_LICENCE_SOURCE):
            raise ValueError(f"unknown licence source {looked_up_by!r}")
        self._check_session()
        async with self._conn.begin():
            await self._finish_stage(
                run_id,
                status=_FAILED,
                now=now,
                error_code=reason,
                error_detail=MANUAL_REVIEW_REASONS[reason],
            )
            routed = await self._conn.execute(
                _document.update()
                .where(
                    _document.c.id == self._document_id,
                    _document.c.pipeline_status == _READY,
                )
                .values(pipeline_status="MANUAL_REVIEW", updated_at=now)
                .returning(_document.c.id)
            )
            if routed.first() is None:
                raise DriverLookupStateError()
            await record_processing_error(
                self._conn,
                document_id=self._document_id,
                stage=_STAGE,
                category=FailureCategory.PERMANENT_BUSINESS,
                reason_code=reason,
                message=MANUAL_REVIEW_REASONS[reason],
                now=now,
            )
            guid = (
                await self._conn.execute(
                    select(_document.c.document_guid).where(
                        _document.c.id == self._document_id
                    )
                )
            ).scalar_one()
            licence = (
                await self._conn.execute(
                    select(_extraction.c.licence_number_read).where(
                        _extraction.c.document_id == self._document_id
                    )
                )
            ).scalar_one_or_none()
            await queue_outbox_rows(
                self._conn,
                fallback_rows(
                    source_id=f"{self._document_id}:FALLBACK",
                    document_id=self._document_id,
                    document_guid=str(guid),
                    comment=unidentified_driver_comment(
                        reason,
                        licence,
                        form_driver,
                        looked_up_licence=looked_up_licence,
                        looked_up_by=looked_up_by,
                    ),
                ),
                now=now,
            )

    async def fail(
        self, run_id: int, *, ended_at: datetime, error_code: str, error_detail: str
    ) -> None:
        """Mark a running attempt failed; never downgrades a committed result."""
        self._check_session()
        async with self._conn.begin():
            await self._conn.execute(
                dmer_stage_run.update()
                .where(
                    dmer_stage_run.c.id == run_id,
                    dmer_stage_run.c.document_id == self._document_id,
                    dmer_stage_run.c.stage == _STAGE,
                    dmer_stage_run.c.status == _RUNNING,
                )
                .values(
                    status=_FAILED,
                    ended_at=ended_at,
                    error_code=error_code,
                    error_detail=error_detail,
                )
            )

    async def _finish_stage(
        self,
        run_id: int,
        *,
        status: str,
        now: datetime,
        error_code: str | None = None,
        error_detail: str | None = None,
    ) -> None:
        finished = await self._conn.execute(
            dmer_stage_run.update()
            .where(
                dmer_stage_run.c.id == run_id,
                dmer_stage_run.c.document_id == self._document_id,
                dmer_stage_run.c.stage == _STAGE,
                dmer_stage_run.c.status == _RUNNING,
            )
            .values(
                status=status,
                ended_at=now,
                error_code=error_code,
                error_detail=error_detail,
            )
            .returning(dmer_stage_run.c.id)
        )
        if finished.first() is None:
            raise DriverLookupStateError()


@asynccontextmanager
async def driver_lookup_session(engine: AsyncEngine, document_id: str):
    """Yield a per-document Driver Lookup repository bound to one connection
    holding the document's advisory lock (contention: ``DriverLookupBusyError``)."""
    async with advisory_lock_session(
        engine, f"driver-lookup:{document_id}", busy_error=DriverLookupBusyError
    ) as conn:
        yield DriverLookupRepository(conn, document_id=document_id)
