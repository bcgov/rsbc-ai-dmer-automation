"""Unit tests for turning database batch rows into decision inputs."""

from __future__ import annotations

from datetime import UTC, datetime

from dmer_common.db.driver_decision import BatchDocument
from driver_orchestrator.batch import to_facts, uploaded_dates


def _row(**overrides) -> BatchDocument:
    values = {
        "document_id": "doc-1",
        "document_guid": "guid-1",
        "received_date": datetime(2026, 10, 1, tzinfo=UTC),
        "pipeline_status": "AWAITING_DRIVER_COMPLETION",
        "driver_resolved_by": "LICENCE_LOOKUP",
        "is_cutoff": False,
        "page_count": 2,
        "comparison_hash": "a" * 64,
        "comparison_fields": {"version": 1},
        "outcome_code": "PU",
        "priority_rank": 3,
        "outcome_reason": "FAKE reason",
        "rules_version": "rules-v1",
    }
    values.update(overrides)
    return BatchDocument(**values)


def test_every_field_is_carried_over():
    facts = to_facts(_row(), driver_key="driver-1")
    assert (facts.document_id, facts.document_guid) == ("doc-1", "guid-1")
    assert (facts.is_cutoff, facts.page_count) == (False, 2)
    assert facts.comparison_hash == "a" * 64
    assert (facts.driver_key, facts.driver_resolved_by) == (
        "driver-1",
        "LICENCE_LOOKUP",
    )
    assert (facts.rule.outcome_code, facts.rule.priority_rank) == ("PU", 3)
    assert (facts.rule.reason, facts.rule.rules_version) == ("FAKE reason", "rules-v1")


def test_missing_rule_evaluation_becomes_no_rule():
    assert (
        to_facts(_row(outcome_code=None, priority_rank=None), driver_key="d").rule
        is None
    )
    assert to_facts(_row(priority_rank=None), driver_key="d").rule is None


def test_upload_date_is_carried_over():
    when = datetime(2026, 12, 3, 15, 17, tzinfo=UTC)
    assert to_facts(_row(), driver_key="d", uploaded_date=when).uploaded_date == when
    assert to_facts(_row(), driver_key="d").uploaded_date is None


def _driver(*documents):
    return [{"active_documents": list(documents)}]


def test_upload_dates_by_lower_case_guid():
    dates = uploaded_dates(
        _driver(
            {"document_guid": "ABC-1", "uploaded_date": "2026-12-03T07:17:45-08:00"},
            {"document_guid": "abc-2", "uploaded_date": "2026-12-03T15:18:33Z"},
        )
    )
    assert dates == {
        "abc-1": datetime(2026, 12, 3, 15, 17, 45, tzinfo=UTC),
        "abc-2": datetime(2026, 12, 3, 15, 18, 33, tzinfo=UTC),
    }


def test_documents_without_a_usable_upload_date_are_left_out():
    dates = uploaded_dates(
        _driver(
            {"document_guid": "a", "uploaded_date": None},
            {"document_guid": "b", "uploaded_date": "garbage"},
            {"document_guid": "c", "uploaded_date": "2026-12-03T07:17:45"},  # no zone
            {"document_guid": None, "uploaded_date": "2026-12-03T07:17:45Z"},
            "not a document",
        )
    )
    assert dates == {}


def test_no_upload_dates_unless_mercury_returned_exactly_one_driver():
    doc = {"document_guid": "a", "uploaded_date": "2026-12-03T07:17:45Z"}
    assert uploaded_dates([]) == {}
    assert uploaded_dates(_driver(doc) + _driver(doc)) == {}
