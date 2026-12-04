"""Unit tests for the Decision Gateway outcome logic (business sign-off rules)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from driver_orchestrator.decision import (
    DocumentFacts,
    Path,
    RuleOutcome,
    decide,
)

RANK = {"CP": 0, "IN": 1, "PR": 2, "PU": 3}
_SAME = object()  # uploaded on the day it was received


def _doc(
    doc_id: str,
    *,
    day: int = 1,
    uploaded: object = _SAME,
    outcome: str | None = "CP",
    hash_: str | None = "h-same",
    cutoff: bool | None = False,
    pages: int | None = 2,
    fields: dict | None = None,
) -> DocumentFacts:
    """A waiting document. *day* is its received date; *uploaded* its Mercury
    upload day (default: the same day; None: Mercury gave none)."""
    rule = (
        None
        if outcome is None
        else RuleOutcome(outcome, RANK[outcome], f"FAKE reason {outcome}", "rules-v1")
    )
    upload_day = day if uploaded is _SAME else uploaded
    return DocumentFacts(
        document_id=doc_id,
        document_guid=f"guid-{doc_id}",
        received_date=datetime(2026, 10, day, tzinfo=UTC),
        page_count=pages,
        is_cutoff=cutoff,
        comparison_hash=hash_,
        comparison_fields=fields,
        rule=rule,
        uploaded_date=(
            None if upload_day is None else datetime(2026, 10, upload_day, tzinfo=UTC)
        ),
    )


# comparison_fields of a clear copy, and of a cut-off copy of the same DMER:
# the bottom is missing, so the physician isn't read and a box there reads
# unticked -- neither counts against a match.
CLEAR = {
    "version": 3,
    "medical_examination_date": "2026-10-01",
    "medical_issued_date": "2026-09-15",
    "physician.name": "dr fake",
    "cns.dementia": True,
    "cardiovascular.cad": True,
}
CUT_SAME = {
    "version": 3,
    "medical_examination_date": "2026-10-01",
    "medical_issued_date": "2026-09-15",
    "cns.dementia": True,
    "cardiovascular.cad": False,
}
# A different examination of the same driver.
OTHER = {**CLEAR, "medical_examination_date": "2026-06-01", "cns.dementia": False}


def _by_id(batch):
    return {d.document_id: d for d in batch.decisions}


def _rejected(d, of):
    return d.is_duplicate is True and d.duplicate_of_document_id == of


# --- single document -----------------------------------------------------------


@pytest.mark.parametrize("outcome", ["CP", "IN", "PR", "PU"])
def test_single_document_keeps_rule_outcome(outcome):
    batch = decide([_doc("a", outcome=outcome)])
    (d,) = batch.decisions
    assert (d.outcome_code, d.path, d.is_duplicate) == (
        outcome,
        Path.SINGLE_DOCUMENT,
        False,
    )
    assert d.reason["rule_reason"] == f"FAKE reason {outcome}"
    assert batch.summary["retained_document_ids"] == ["a"]


def test_empty_batch_is_an_error():
    with pytest.raises(ValueError):
        decide([])


# --- attached reports -----------------------------------------------------------


def test_more_than_two_pages_is_in_and_never_a_duplicate():
    # GIVEN the same form twice, one with a medical report attached
    batch = decide([_doc("a", day=1), _doc("b", day=2, pages=5)])
    d = _by_id(batch)
    # THEN the report goes to a person, unmarked; the other is processed alone
    assert (d["b"].outcome_code, d["b"].path, d["b"].is_duplicate) == (
        "IN",
        Path.ATTACHED_REPORT,
        False,
    )
    assert (d["a"].outcome_code, d["a"].path) == ("CP", Path.SINGLE_DOCUMENT)
    assert batch.summary["attached_report_count"] == 1


def test_unknown_page_count_is_processed():
    # page_count is not recorded yet by extraction: None must not block
    (d,) = decide([_doc("a", pages=None)]).decisions
    assert d.path is Path.SINGLE_DOCUMENT


# --- cut-off --------------------------------------------------------------------


def test_every_copy_cut_off_goes_to_a_person_with_a_note():
    batch = decide([_doc("a", cutoff=True), _doc("b", day=2, cutoff=True)])
    for d in batch.decisions:
        assert (d.outcome_code, d.path) == ("IN", Path.ALL_CUT_OFF)
        assert "clearer copy" in d.reason["notes"][0]


def test_unknown_cutoff_state_counts_as_cut_off():
    (d,) = decide([_doc("a", cutoff=None)]).decisions
    assert (d.outcome_code, d.path) == ("IN", Path.ALL_CUT_OFF)


def test_newer_cut_off_never_beats_older_clear_copy_on_clean_pass():
    # GIVEN an older clear CP copy and a newer cut-off copy
    batch = decide(
        [
            _doc("old-clear", day=1, fields=CLEAR),
            _doc("new-cut", day=5, cutoff=True, hash_="h2", fields=CUT_SAME),
        ]
    )
    d = _by_id(batch)
    # THEN the clear copy is kept and the cut-off copy is rejected as its duplicate
    assert (d["old-clear"].outcome_code, d["old-clear"].path) == (
        "CP",
        Path.DUPLICATE_RETAINED,
    )
    cut = d["new-cut"]
    assert (cut.path, cut.is_duplicate, cut.superseded_by_cutoff_rule) == (
        Path.CUT_OFF_SUPERSEDED,
        True,
        True,
    )
    assert cut.duplicate_of_document_id == "old-clear"


def test_a_matching_cut_off_copy_is_rejected_whatever_the_outcome():
    # Same content as the clear copy: only the clear copy is processed
    batch = decide(
        [
            _doc("clear", outcome="PR", fields=CLEAR),
            _doc("cut", day=2, cutoff=True, fields=CUT_SAME),
        ]
    )
    d = _by_id(batch)
    assert (d["clear"].outcome_code, d["clear"].is_duplicate) == ("PR", False)
    assert d["cut"].outcome_code == "PR"
    assert _rejected(d["cut"], "clear")
    assert d["cut"].superseded_by_cutoff_rule is True


def test_cut_off_copy_outcome_is_ignored():
    # The cut-off copy's own rule outcome (read from a partial page) does not count
    batch = decide(
        [
            _doc("clear", outcome="CP", fields=CLEAR),
            _doc("cut", day=2, cutoff=True, outcome="PU", fields=CUT_SAME),
        ]
    )
    assert {d.outcome_code for d in batch.decisions} == {"CP"}
    assert _by_id(batch)["cut"].is_duplicate is True


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"medical_examination_date": "2026-08-20"}, "medical_examination_date"),
        ({"medical_issued_date": "2026-07-01"}, "medical_issued_date"),
        ({"physician.name": "dr other"}, "physician.name"),
        ({"cns.epilepsy": True}, "cns.epilepsy"),  # ticked only on the cut-off copy
    ],
)
def test_a_cut_off_copy_that_differs_from_the_clear_copy_sends_all_to_in(change, field):
    # I-4: the cut-off copy's readable data differs -> manual review (IN)
    batch = decide(
        [
            _doc("clear", outcome="CP", fields=CLEAR),
            _doc("cut", day=2, cutoff=True, hash_="h2", fields={**CUT_SAME, **change}),
        ]
    )
    for d in batch.decisions:
        assert (d.outcome_code, d.path, d.is_duplicate) == (
            "IN",
            Path.CUT_OFF_DIFFERS,
            False,
        )
        assert "differs from the clear copy" in d.reason["notes"][0]
        assert set(d.reason["differing_fields"]) == {field}


def test_a_box_unticked_on_the_cut_off_copy_is_not_a_difference():
    # It may be in the missing part of the page: CLEAR has cardiovascular.cad
    # ticked, CUT_SAME doesn't, and they still match.
    batch = decide(
        [
            _doc("clear", outcome="CP", fields=CLEAR),
            _doc("cut", day=2, cutoff=True, hash_="h2", fields=CUT_SAME),
        ]
    )
    assert _by_id(batch)["cut"].path is Path.CUT_OFF_SUPERSEDED


@pytest.mark.parametrize("fields", [None, {"version": 3}, {"cns.dementia": False}])
def test_a_cut_off_copy_with_nothing_readable_to_compare_sends_all_to_in(fields):
    batch = decide(
        [
            _doc("clear", outcome="PR", fields=CLEAR),
            _doc("cut", day=2, cutoff=True, hash_="h2", fields=fields),
        ]
    )
    for d in batch.decisions:
        assert (d.outcome_code, d.path) == ("IN", Path.CUT_OFF_DIFFERS)
        assert "could not be compared" in d.reason["notes"][0]


# --- same content (same comparison_hash) ---------------------------------------


def test_clean_pass_duplicates_keep_newest_and_reject_older():
    batch = decide([_doc("old", day=1), _doc("mid", day=2), _doc("new", day=3)])
    d = _by_id(batch)
    assert d["new"].path is Path.DUPLICATE_RETAINED and not d["new"].is_duplicate
    for older in ("old", "mid"):
        assert d[older].path is Path.DUPLICATE_REJECTED
        assert _rejected(d[older], "new")
    assert batch.summary["rejected_count"] == 2
    assert batch.summary["retained_document_ids"] == ["new"]


@pytest.mark.parametrize("outcome", ["IN", "PR", "PU"])
def test_non_clean_pass_duplicates_keep_newest_and_reject_older(outcome):
    batch = decide(
        [_doc("old", day=1, outcome=outcome), _doc("new", day=2, outcome=outcome)]
    )
    d = _by_id(batch)
    assert (d["new"].outcome_code, d["new"].path, d["new"].is_duplicate) == (
        outcome,
        Path.DUPLICATE_RETAINED,
        False,
    )
    assert (d["old"].outcome_code, d["old"].path) == (
        outcome,
        Path.DUPLICATE_REJECTED,
    )
    assert _rejected(d["old"], "new")
    assert batch.summary["rejected_count"] == 1


@pytest.mark.parametrize(("old", "new"), [("CP", "PR"), ("PR", "CP"), ("PU", "IN")])
def test_identical_copies_with_disagreeing_outcomes_apply_the_newest(old, new):
    # Same hash, but the rule engine (which also reads handwriting) disagreed:
    # the newest copy's own outcome is applied and the older one rejected.
    batch = decide([_doc("old", day=1, outcome=old), _doc("new", day=2, outcome=new)])
    d = _by_id(batch)
    assert (d["new"].outcome_code, d["new"].is_duplicate) == (new, False)
    assert d["new"].reason["rule_reason"] == f"FAKE reason {new}"
    assert any("different rule engine outcomes" in n for n in d["new"].reason["notes"])
    assert _rejected(d["old"], "new")
    assert d["old"].outcome_code == new


# --- different content (different comparison_hash) -----------------------------


def test_different_versions_all_clean_pass_keep_newest_and_reject_older():
    batch = decide(
        [
            _doc("a", day=1, hash_="h1", fields=CLEAR),
            _doc("b", day=2, hash_="h2", fields=OTHER),
        ]
    )
    d = _by_id(batch)
    assert (d["b"].outcome_code, d["b"].path, d["b"].is_duplicate) == (
        "CP",
        Path.DUPLICATE_RETAINED,
        False,
    )
    assert (d["a"].outcome_code, d["a"].path) == ("CP", Path.CLEAN_PASS_SUPERSEDED)
    assert _rejected(d["a"], "b")
    # what differed is kept with the rejected copy
    assert set(d["a"].reason["differing_fields"]) == {
        "medical_examination_date",
        "cns.dementia",
    }
    assert batch.summary["retained_document_ids"] == ["b"]


@pytest.mark.parametrize(("older", "newer"), [("CP", "PU"), ("PU", "CP"), ("IN", "PR")])
def test_different_versions_with_different_outcomes_are_each_processed(older, newer):
    batch = decide(
        [
            _doc("a", day=1, hash_="h1", outcome=older, fields=CLEAR),
            _doc("b", day=2, hash_="h2", outcome=newer, fields=OTHER),
        ]
    )
    d = _by_id(batch)
    assert (d["a"].outcome_code, d["b"].outcome_code) == (older, newer)
    for doc in d.values():
        assert (doc.path, doc.is_duplicate) == (Path.DIFFERING_CONTENT, False)
        assert "each was processed on its own outcome" in doc.reason["notes"][0]
        assert set(doc.reason["differing_fields"]) == {
            "medical_examination_date",
            "cns.dementia",
        }
    # each carries its own reason to Mercury
    assert d["a"].reason["rule_reason"] == f"FAKE reason {older}"
    assert batch.summary["rejected_count"] == 0
    assert sorted(batch.summary["retained_document_ids"]) == ["a", "b"]


def test_different_versions_with_the_same_non_clean_pass_outcome_are_each_processed():
    batch = decide(
        [
            _doc("a", day=1, hash_="h1", outcome="PR"),
            _doc("b", day=2, hash_="h2", outcome="PR"),
        ]
    )
    assert {(d.outcome_code, d.is_duplicate) for d in batch.decisions} == {
        ("PR", False)
    }


def test_copies_of_one_version_collapse_before_the_versions_are_compared():
    # a and b are one version (h1), c another (h2); every version is CP:
    # only the newest, c, is processed.
    batch = decide(
        [
            _doc("a", day=1, hash_="h1"),
            _doc("b", day=2, hash_="h1"),
            _doc("c", day=3, hash_="h2"),
        ]
    )
    d = _by_id(batch)
    assert d["c"].path is Path.DUPLICATE_RETAINED
    assert d["b"].path is Path.CLEAN_PASS_SUPERSEDED and _rejected(d["b"], "c")
    assert d["a"].path is Path.DUPLICATE_REJECTED and _rejected(d["a"], "c")


def test_each_version_keeps_its_newest_copy_when_outcomes_differ():
    # h1 is IN (two copies), h2 is CP: both versions processed, h1's older copy
    # rejected in favour of h1's newest.
    batch = decide(
        [
            _doc("a", day=1, hash_="h1", outcome="IN"),
            _doc("b", day=2, hash_="h1", outcome="IN"),
            _doc("c", day=3, hash_="h2", outcome="CP"),
        ]
    )
    d = _by_id(batch)
    assert (d["b"].outcome_code, d["b"].path) == ("IN", Path.DIFFERING_CONTENT)
    assert (d["c"].outcome_code, d["c"].path) == ("CP", Path.DIFFERING_CONTENT)
    assert d["a"].path is Path.DUPLICATE_REJECTED and _rejected(d["a"], "b")


def test_missing_hash_is_never_the_same_content():
    batch = decide(
        [
            _doc("a", hash_=None, outcome="CP"),
            _doc("b", day=2, hash_=None, outcome="IN"),
        ]
    )
    assert {d.path for d in batch.decisions} == {Path.DIFFERING_CONTENT}
    assert not any(d.is_duplicate for d in batch.decisions)


def test_a_cut_off_copy_is_rejected_in_favour_of_the_version_it_matches():
    batch = decide(
        [
            _doc("a", day=1, hash_="h1", outcome="PU", fields=CLEAR),
            _doc("b", day=2, hash_="h2", outcome="CP", fields=OTHER),
            _doc("cut", day=3, cutoff=True, hash_="h3", fields=CUT_SAME),
        ]
    )
    d = _by_id(batch)
    assert (d["a"].outcome_code, d["b"].outcome_code) == ("PU", "CP")
    assert d["cut"].outcome_code == "PU"
    assert _rejected(d["cut"], "a") and d["cut"].superseded_by_cutoff_rule


def test_a_cut_off_copy_matching_no_version_sends_all_to_in():
    batch = decide(
        [
            _doc("a", hash_="h1"),
            _doc("b", day=2, hash_="h2"),
            _doc("c", day=3, cutoff=True),  # nothing readable to compare
        ]
    )
    assert {(d.outcome_code, d.path) for d in batch.decisions} == {
        ("IN", Path.CUT_OFF_DIFFERS)
    }


# --- oldest / newest: Mercury's uploaded_date -------------------------------------


def test_uploaded_date_decides_newest_not_received_date():
    # x was received later but uploaded earlier: y is the newest
    batch = decide([_doc("x", day=5, uploaded=1), _doc("y", day=1, uploaded=5)])
    d = _by_id(batch)
    assert d["y"].path is Path.DUPLICATE_RETAINED
    assert _rejected(d["x"], "y")
    assert d["y"].reason["uploaded_date"] == "2026-10-05T00:00:00+00:00"


def test_equal_upload_dates_are_broken_by_received_date():
    batch = decide([_doc("x", day=4, uploaded=2), _doc("y", day=3, uploaded=2)])
    assert _by_id(batch)["x"].path is Path.DUPLICATE_RETAINED


def test_newest_tie_broken_by_document_guid():
    batch = decide([_doc("a", day=1), _doc("b", day=1)])
    assert _by_id(batch)["b"].path is Path.DUPLICATE_RETAINED


def test_the_answer_does_not_depend_on_input_order():
    docs = [
        _doc("a", day=1, hash_="h1", outcome="IN"),
        _doc("b", day=2, hash_="h1", outcome="PR"),
        _doc("c", day=3, hash_="h2", outcome="CP"),
        _doc("d", day=3, hash_="h2", outcome="CP"),
    ]

    def outcome(batch):
        return {
            d.document_id: (d.outcome_code, d.path, d.duplicate_of_document_id)
            for d in batch.decisions
        }

    assert outcome(decide(docs)) == outcome(decide(list(reversed(docs))))


def test_missing_upload_date_counts_as_oldest():
    batch = decide([_doc("undated", day=9, uploaded=None), _doc("dated", day=1)])
    d = _by_id(batch)
    assert d["dated"].path is Path.DUPLICATE_RETAINED
    assert "uploaded_date" not in d["undated"].reason


def test_missing_received_date_counts_as_oldest_between_equal_uploads():
    undated = _doc("undated", day=9, uploaded=2)
    undated = DocumentFacts(**{**undated.__dict__, "received_date": None})
    batch = decide([undated, _doc("dated", day=1, uploaded=2)])
    assert _by_id(batch)["dated"].path is Path.DUPLICATE_RETAINED


# --- safety ---------------------------------------------------------------------


def test_missing_rule_outcome_goes_to_a_person():
    batch = decide([_doc("a", outcome=None), _doc("b", day=2)])
    d = _by_id(batch)
    assert (d["a"].outcome_code, d["a"].path) == ("IN", Path.NO_RULE_OUTCOME)
    assert d["b"].path is Path.SINGLE_DOCUMENT


def test_every_document_gets_exactly_one_decision_in_input_order():
    docs = [_doc("x", day=3), _doc("y", day=1, pages=4), _doc("z", day=2, cutoff=True)]
    batch = decide(docs)
    assert [d.document_id for d in batch.decisions] == ["x", "y", "z"]


def test_summary_has_no_clinical_text():
    batch = decide([_doc("a", outcome="PU"), _doc("b", day=2, outcome="PU")])
    assert "FAKE reason" not in repr(batch.summary)
    assert batch.summary["outcome_counts"] == {"PU": 2}


# --- driver mapping (I-11) ------------------------------------------------------


def _with_driver(doc, resolved_by):
    return DocumentFacts(
        **{**doc.__dict__, "driver_key": "driver-1", "driver_resolved_by": resolved_by}
    )


def test_driver_matched_from_licence_is_proposed_for_mapping():
    (d,) = decide([_with_driver(_doc("a"), "LICENCE_LOOKUP")]).decisions
    assert (d.driver_mapped, d.proposed_driver_key) == (False, "driver-1")
    assert any("mapping to the driver's file proposed" in n for n in d.reason["notes"])


def test_mercury_supplied_driver_is_already_mapped():
    (d,) = decide([_with_driver(_doc("a"), "MERCURY_SUPPLIED")]).decisions
    assert (d.driver_mapped, d.proposed_driver_key) == (True, None)


def test_mapping_is_proposed_on_every_path():
    batch = decide(
        [
            _with_driver(_doc("old", day=1), "LICENCE_LOOKUP"),
            _with_driver(_doc("new", day=2), "LICENCE_LOOKUP"),
        ]
    )
    assert {d.proposed_driver_key for d in batch.decisions} == {"driver-1"}
    assert batch.summary["driver_mapping_proposed_count"] == 2
