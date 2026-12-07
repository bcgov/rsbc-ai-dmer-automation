"""evaluate_driver end to end against an isolated PostgreSQL schema.

Set NORMALIZATION_TEST_DSN to a disposable PostgreSQL database (as for the
dmer_common repository tests). Mercury is faked; everything else is real:
the migrations, the advisory lock, the queries and the transactions.
"""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from driver_orchestrator.decision import WaitReason
from driver_orchestrator.evaluate import Result, evaluate_driver
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

pytestmark = pytest.mark.skipif(
    not os.getenv("NORMALIZATION_TEST_DSN"), reason="requires disposable PostgreSQL"
)
_MIGRATIONS = Path(__file__).resolve().parents[4] / "database/migrations"
_SCHEMA = sorted(_MIGRATIONS.glob("V*.sql"), key=lambda path: int(path.name[1:5]))
LICENCE = "01234567"
TYPES = frozenset({"dmer"})
STATUSES = frozenset({"uploaded"})


def _mercury(waiting: int):
    """A fake Mercury lookup returning one driver with *waiting* DMERs."""
    calls = []

    def lookup(licence):
        calls.append(licence)
        return [
            {
                "active_documents": [
                    {"document_type": "DMER", "document_status": "Uploaded"}
                ]
                * waiting
            }
        ]

    lookup.calls = calls
    return lookup


def _mercury_down(_licence):
    raise ConnectionError("Mercury unavailable")


async def _scalar(conn, sql, **params):
    return (await conn.execute(text(sql), params)).scalar_one()


async def _add_document(conn, driver_key, evaluation_id, *, day, outcome, hash_):
    doc = str(
        await _scalar(
            conn,
            "INSERT INTO dmer_document (document_guid, document_name, pipeline_status, "
            "current_stage, received_date, driver_key, driver_resolved_by) VALUES "
            "(gen_random_uuid(), :n, 'AWAITING_DRIVER_COMPLETION', 'DECISION', :r, :k, "
            "'LICENCE_LOOKUP') RETURNING id",
            n=f"DMER-FAKE-{day}.pdf",
            r=datetime(2026, 10, day, tzinfo=UTC),
            k=driver_key,
        )
    )
    await conn.execute(
        text(
            "INSERT INTO dmer_extraction (document_id, is_cutoff, page_count, "
            "comparison_hash, comparison_fields) VALUES (:d, false, 2, :h, "
            "CAST(:f AS jsonb))"
        ),
        {"d": doc, "h": hash_, "f": json.dumps({"version": 1, "h": hash_})},
    )
    rank = {"CP": 0, "IN": 1, "PR": 2, "PU": 3}[outcome]
    await conn.execute(
        text(
            "INSERT INTO rule_evaluation (document_id, rules_version, "
            "selected_outcome_code, selected_reason, priority_rank, evaluated_at) "
            "VALUES (:d, '2026-06-12', :c, 'FAKE reason', :p, now())"
        ),
        {"d": doc, "c": outcome, "p": rank},
    )
    await conn.execute(
        text(
            "INSERT INTO driver_evaluation_document (driver_evaluation_id, "
            "document_id, counted_at) VALUES (:e, :d, now())"
        ),
        {"e": evaluation_id, "d": doc},
    )
    return doc


@asynccontextmanager
async def database(documents=(("CP", "h1"), ("CP", "h1"))):
    """A driver with an open evaluation and the given (outcome, hash) documents."""
    schema = "evaluate_test_" + uuid4().hex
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
                await raw.driver_connection.execute(script.read_text(encoding="utf-8"))
            await conn.execute(
                text("INSERT INTO rules_version (version) VALUES ('2026-06-12')")
            )
            driver_key = str(
                await _scalar(
                    conn,
                    "INSERT INTO driver (licence_number) VALUES (:l) "
                    "RETURNING driver_key",
                    l=LICENCE,
                )
            )
            evaluation_id = str(
                await _scalar(
                    conn,
                    "INSERT INTO driver_evaluation (driver_key, expected_document_count, "
                    "completed_document_count) VALUES (:k, 1, :n) RETURNING id",
                    k=driver_key,
                    n=len(documents),
                )
            )
            docs = [
                await _add_document(
                    conn, driver_key, evaluation_id, day=i + 1, outcome=o, hash_=h
                )
                for i, (o, h) in enumerate(documents)
            ]
        yield engine, driver_key, evaluation_id, docs
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


def _evaluate(engine, driver_key, mercury):
    return evaluate_driver(
        engine,
        driver_key,
        mercury_lookup=mercury,
        counted_types=TYPES,
        waiting_statuses=STATUSES,
    )


async def _evaluation_row(conn, evaluation_id):
    return (
        await conn.execute(
            text(
                "SELECT status, expected_document_count, last_mercury_check_at, "
                "decision_summary FROM driver_evaluation WHERE id = :e"
            ),
            {"e": evaluation_id},
        )
    ).one()


def test_waits_while_mercury_holds_more_dmers():
    async def run():
        async with database() as (engine, driver_key, evaluation_id, _):
            mercury = _mercury(waiting=3)
            result = await _evaluate(engine, driver_key, mercury)
            assert result.result is Result.WAITING
            assert result.wait_reason is WaitReason.WAITING_FOR_DOCUMENTS
            assert (result.expected, result.done) == (3, 2)
            assert mercury.calls == [LICENCE]
            async with engine.connect() as conn:
                status, expected, checked, _ = await _evaluation_row(
                    conn, evaluation_id
                )
                decisions = await _scalar(conn, "SELECT count(*) FROM dmer_decision")
            # refreshed from Mercury, check time recorded, nothing decided
            assert (status, expected, decisions) == ("WAITING", 3, 0)
            assert checked is not None

    asyncio.run(run())


def test_a_dmer_decided_in_an_earlier_batch_is_not_waited_for():
    # A re-fax: the driver's first DMER was decided and its outcome posted, but
    # Mercury still shows it Uploaded (no one has reviewed it yet). The new
    # batch holds only the re-fax; it must not wait for the first DMER (I-10).
    async def run():
        async with database(documents=(("CP", "h1"),)) as (engine, key, _, docs):
            async with engine.begin() as conn:
                earlier_doc, earlier_guid = (
                    await conn.execute(
                        text(
                            "INSERT INTO dmer_document (document_guid, "
                            "pipeline_status, current_stage, driver_key) VALUES "
                            "(gen_random_uuid(), 'COMPLETED', 'POST', :k) "
                            "RETURNING id, document_guid"
                        ),
                        {"k": key},
                    )
                ).one()
                await conn.execute(
                    text(
                        "INSERT INTO mercury_outbox (document_id, operation, "
                        "payload, idempotency_key, status) VALUES (:d, "
                        "'UPDATE_OUTCOME', '{}'::jsonb, :i, 'SENT')"
                    ),
                    {"d": earlier_doc, "i": f"{earlier_doc}:UPDATE_OUTCOME"},
                )
                new_guid = await _scalar(
                    conn,
                    "SELECT document_guid FROM dmer_document WHERE id = :d",
                    d=docs[0],
                )

            def mercury(_licence):
                uploaded = {"document_type": "DMER", "document_status": "Uploaded"}
                return [
                    {
                        "active_documents": [
                            {**uploaded, "document_guid": str(earlier_guid).upper()},
                            {**uploaded, "document_guid": str(new_guid)},
                        ]
                    }
                ]

            result = await _evaluate(engine, key, mercury)
            assert result.result is Result.DECIDED
            assert (result.expected, result.decided_count) == (1, 1)

    asyncio.run(run())


def test_decides_when_complete_and_writes_one_decision_per_document():
    async def run():
        async with database() as (engine, driver_key, evaluation_id, docs):
            result = await _evaluate(engine, driver_key, _mercury(waiting=2))
            assert result.result is Result.DECIDED
            assert result.decided_count == 2
            older, newer = docs
            async with engine.connect() as conn:
                status, expected, _, summary = await _evaluation_row(
                    conn, evaluation_id
                )
                rows = {
                    str(r.document_id): r
                    for r in (
                        await conn.execute(
                            text(
                                "SELECT document_id, outcome_code, is_duplicate, "
                                "duplicate_of_document_id, driver_mapped, "
                                "proposed_driver_key, decision_reason, decided_by, "
                                "driver_evaluation_id FROM dmer_decision"
                            )
                        )
                    ).all()
                }
                doc_statuses = (
                    (
                        await conn.execute(
                            text("SELECT DISTINCT pipeline_status FROM dmer_document")
                        )
                    )
                    .scalars()
                    .all()
                )
            assert (status, expected) == ("DECIDED", 2)
            assert summary["document_count"] == 2
            assert summary["expected_document_count"] == 2
            assert "FAKE reason" not in json.dumps(summary)  # no clinical text
            assert doc_statuses == [
                "POSTING"
            ]  # Post-Processing queued their outbox rows
            # Clean-pass duplicates: the newest is kept, the older rejected
            assert rows[newer].is_duplicate is False
            assert rows[older].is_duplicate is True
            assert str(rows[older].duplicate_of_document_id) == newer
            # Driver matched from the page's licence: mapping proposed
            assert rows[newer].driver_mapped is False
            assert str(rows[newer].proposed_driver_key) == driver_key
            assert {r.outcome_code for r in rows.values()} == {"CP"}
            assert {r.decided_by for r in rows.values()} == {"AI"}
            assert {str(r.driver_evaluation_id) for r in rows.values()} == {
                evaluation_id
            }
            assert rows[newer].decision_reason["rule_reason"] == "FAKE reason"
            # Post-Processing: the outbox rows that deliver each decision
            async with engine.connect() as conn:
                outbox = (
                    await conn.execute(
                        text(
                            "SELECT document_id::text, operation::text "
                            "FROM mercury_outbox WHERE status = 'PENDING'"
                        )
                    )
                ).all()
            ops = {d: sorted(op for doc, op in outbox if doc == d) for d in docs}
            assert ops[newer] == ["CREATE_CASE", "MAP_DRIVER", "UPDATE_OUTCOME"]
            assert ops[older] == ["CREATE_CASE", "MAP_DRIVER", "UPDATE_OUTCOME"]

    asyncio.run(run())


def test_mercury_down_waits_and_never_decides():
    async def run():
        async with database() as (engine, driver_key, evaluation_id, _):
            result = await _evaluate(engine, driver_key, _mercury_down)
            assert result.result is Result.WAITING
            assert result.wait_reason is WaitReason.MERCURY_UNVERIFIED
            async with engine.connect() as conn:
                status, expected, _, _ = await _evaluation_row(conn, evaluation_id)
            assert status == "WAITING"
            assert expected == 1  # Driver Lookup's count is kept, not cleared

    asyncio.run(run())


def test_a_late_signal_for_a_decided_batch_changes_nothing():
    # The batch is closed when decided, so a late signal finds no open batch.
    async def run():
        async with database() as (engine, driver_key, _, _docs):
            first = await _evaluate(engine, driver_key, _mercury(waiting=2))
            second = await _evaluate(engine, driver_key, _mercury(waiting=2))
            assert (first.result, second.result) == (
                Result.DECIDED,
                Result.NO_OPEN_EVALUATION,
            )
            async with engine.connect() as conn:
                assert await _scalar(conn, "SELECT count(*) FROM dmer_decision") == 2
                # and queues nothing more for Mercury
                assert await _scalar(conn, "SELECT count(*) FROM mercury_outbox") == 6

    asyncio.run(run())


def test_a_dmer_after_the_decision_gets_its_own_batch_and_decision():
    async def run():
        async with database() as (engine, driver_key, first_batch, _docs):
            assert (
                await _evaluate(engine, driver_key, _mercury(waiting=2))
            ).result is Result.DECIDED
            # A third DMER arrives later: Driver Lookup / the Rule Engine open
            # the driver's next batch (the decided one is closed) and count it.
            async with engine.begin() as conn:
                second_batch = str(
                    await _scalar(
                        conn,
                        "INSERT INTO driver_evaluation (driver_key, "
                        "completed_document_count) VALUES (:k, 1) RETURNING id",
                        k=driver_key,
                    )
                )
                late = await _add_document(
                    conn, driver_key, second_batch, day=20, outcome="PU", hash_="h9"
                )
            result = await _evaluate(engine, driver_key, _mercury(waiting=1))
            assert (result.result, result.evaluation_id) == (
                Result.DECIDED,
                second_batch,
            )
            async with engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT driver_evaluation_id::text, count(*) "
                            "FROM dmer_decision GROUP BY 1"
                        )
                    )
                ).all()
                late_outcome = await _scalar(
                    conn,
                    "SELECT outcome_code FROM dmer_decision WHERE document_id = :d",
                    d=late,
                )
            # decided on its own: 2 decisions in the first batch, 1 in the new one
            assert dict(rows) == {first_batch: 2, second_batch: 1}
            assert late_outcome == "PU"

    asyncio.run(run())


def test_waiting_then_decided_on_the_next_signal():
    async def run():
        async with database() as (engine, driver_key, _evaluation_id, _docs):
            assert (
                await _evaluate(engine, driver_key, _mercury(waiting=3))
            ).result is Result.WAITING
            # a person triaged the third DMER in Mercury meanwhile
            assert (
                await _evaluate(engine, driver_key, _mercury(waiting=2))
            ).result is Result.DECIDED

    asyncio.run(run())


def test_differing_documents_with_different_outcomes_are_each_processed():
    async def run():
        async with database(documents=(("CP", "h1"), ("PU", "h2"))) as (
            engine,
            driver_key,
            _,
            _docs,
        ):
            await _evaluate(engine, driver_key, _mercury(waiting=2))
            async with engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text("SELECT outcome_code, is_duplicate FROM dmer_decision")
                    )
                ).all()
            assert sorted((r.outcome_code, r.is_duplicate) for r in rows) == [
                ("CP", False),
                ("PU", False),
            ]

    asyncio.run(run())


def test_mercury_upload_dates_decide_which_copy_is_processed():
    # Two copies of one DMER (same hash), not a clean pass. The first was
    # received earlier, but Mercury says it was uploaded later: it is the one
    # processed, and the other is rejected as its duplicate.
    async def run():
        async with database(documents=(("PU", "h1"), ("PU", "h1"))) as (
            engine,
            driver_key,
            _,
            docs,
        ):
            first, second = docs
            async with engine.connect() as conn:
                guids = {
                    d: str(
                        await _scalar(
                            conn,
                            "SELECT document_guid FROM dmer_document WHERE id = :d",
                            d=d,
                        )
                    )
                    for d in docs
                }
            uploaded = {
                first: "2026-11-02T10:00:00+00:00",
                second: "2026-11-01T10:00:00+00:00",
            }

            def lookup(_licence):
                return [
                    {
                        "active_documents": [
                            {
                                "document_type": "DMER",
                                "document_status": "Uploaded",
                                "document_guid": guids[d].upper(),
                                "uploaded_date": uploaded[d],
                            }
                            for d in docs
                        ]
                    }
                ]

            result = await _evaluate(engine, driver_key, lookup)
            assert result.result is Result.DECIDED
            async with engine.connect() as conn:
                rows = {
                    str(r.document_id): r
                    for r in (
                        await conn.execute(
                            text(
                                "SELECT document_id, outcome_code, is_duplicate, "
                                "duplicate_of_document_id, decision_reason "
                                "FROM dmer_decision"
                            )
                        )
                    ).all()
                }
                rejected_payload = await _scalar(
                    conn,
                    "SELECT payload FROM mercury_outbox WHERE document_id = :d "
                    "AND operation = 'UPDATE_OUTCOME'",
                    d=second,
                )
            assert (rows[first].outcome_code, rows[first].is_duplicate) == ("PU", False)
            assert rows[first].decision_reason["uploaded_date"] == uploaded[first]
            assert rows[second].is_duplicate is True
            assert str(rows[second].duplicate_of_document_id) == first
            # Mercury is told the rejected copy is a duplicate of the processed one
            assert rejected_payload["is_duplicate"] is True
            assert rejected_payload["duplicate_of_document_guid"] == guids[first]
            # what Mercury's note names: the retained DMER's file name
            assert rejected_payload["duplicate_of_document_name"] == "DMER-FAKE-1.pdf"

    asyncio.run(run())


def test_driver_without_open_evaluation():
    async def run():
        async with database() as (engine, _, _evaluation_id, _docs):
            result = await _evaluate(engine, str(uuid4()), _mercury(waiting=1))
            assert result.result is Result.NO_OPEN_EVALUATION

    asyncio.run(run())


def test_a_failed_dmer_counted_by_manual_review_does_not_hold_the_batch():
    # Driver with DMERs A and B; B failed after Driver Lookup and Route To
    # Manual Review counted it into the batch. Mercury still lists both.
    async def run():
        async with database() as (engine, driver_key, _evaluation_id, docs):
            ready, failed = docs
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE dmer_document SET pipeline_status = 'MANUAL_REVIEW' "
                        "WHERE id = :d"
                    ),
                    {"d": failed},
                )
            result = await _evaluate(engine, driver_key, _mercury(waiting=2))
            # decided now, not waiting for B
            assert result.result is Result.DECIDED
            assert (result.expected, result.done, result.decided_count) == (2, 2, 1)
            async with engine.connect() as conn:
                decided = (
                    (
                        await conn.execute(
                            text("SELECT document_id::text FROM dmer_decision")
                        )
                    )
                    .scalars()
                    .all()
                )
                failed_status = await _scalar(
                    conn,
                    "SELECT pipeline_status FROM dmer_document WHERE id = :d",
                    d=failed,
                )
            assert decided == [ready]  # B gets its outcome from the fallback
            assert failed_status == "MANUAL_REVIEW"

    asyncio.run(run())


def test_final_attempt_with_mercury_still_down_goes_to_manual_review():
    async def run():
        async with database() as (engine, driver_key, evaluation_id, docs):
            result = await evaluate_driver(
                engine,
                driver_key,
                mercury_lookup=_mercury_down,
                counted_types=TYPES,
                waiting_statuses=STATUSES,
                final_attempt=True,
            )
            assert result.result is Result.MANUAL_REVIEW
            assert result.wait_reason is WaitReason.MERCURY_UNVERIFIED
            async with engine.connect() as conn:
                status, is_open, summary = (
                    await conn.execute(
                        text(
                            "SELECT status, open, decision_summary "
                            "FROM driver_evaluation WHERE id = :e"
                        ),
                        {"e": evaluation_id},
                    )
                ).one()
                decisions = (
                    await conn.execute(
                        text(
                            "SELECT outcome_code, decided_by, decision_reason "
                            "FROM dmer_decision"
                        )
                    )
                ).all()
                statuses = (
                    (
                        await conn.execute(
                            text("SELECT DISTINCT pipeline_status FROM dmer_document")
                        )
                    )
                    .scalars()
                    .all()
                )
            assert (status, is_open) == ("DECIDED", False)
            assert summary["manual_review_count"] == len(docs)
            assert statuses == ["MANUAL_REVIEW"]
            assert len(decisions) == len(docs)
            assert {(d.outcome_code, d.decided_by) for d in decisions} == {
                ("IN", "FALLBACK")
            }
            note = decisions[0].decision_reason["notes"][0]
            assert "could not confirm with Mercury" in note

    asyncio.run(run())


def test_a_non_final_attempt_with_mercury_down_still_waits():
    async def run():
        async with database() as (engine, driver_key, _evaluation_id, _docs):
            result = await evaluate_driver(
                engine,
                driver_key,
                mercury_lookup=_mercury_down,
                counted_types=TYPES,
                waiting_statuses=STATUSES,
                final_attempt=False,
            )
            assert result.result is Result.WAITING
            async with engine.connect() as conn:
                assert await _scalar(conn, "SELECT count(*) FROM dmer_decision") == 0

    asyncio.run(run())
