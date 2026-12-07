"""Decision Gateway outcome logic: one driver's waiting DMERs -> one outcome each.

Pure functions, no I/O. The completeness check (Mercury ``GET by
driver_licence``) runs before this and must pass first: every document passed
in has reached ``RULES_APPLIED``.

Rules follow the Intake business sign-off (Sep 29, 2026; architecture v2.1
§4.4.3), applied in order:

1. **Attached reports.** A DMER with more than two pages is IN ("medical report
   attached") and takes no part in the comparison below.
2. **Cut-off.** If every remaining copy is cut off, each is IN, with a note so
   the reviewer can ask for a clearer copy (I-5). Otherwise the clear copies
   are used -- completeness always beats recency -- **provided each cut-off
   copy matches one of them** (I-4): what can be read on the cut-off copy (the
   two dates, the physician's details, every ticked checkbox) is compared with
   the clear copies. If it matches none, or nothing on it can be compared,
   every copy is IN ("copies differ"). If it matches, the cut-off copy is
   rejected as a duplicate of the clear copy that is processed.
3. **Same content.** Clear copies with the same ``comparison_hash`` are one
   version of the DMER: its newest copy is processed on its own rule outcome
   and every older copy is rejected as its duplicate, whatever the outcomes.
4. **Different content.** When the batch holds more than one version (newest
   copy of each): if every version is a clean pass (CP), the newest is kept
   as CP and the older ones are rejected as its duplicates; otherwise each
   version is processed on its own rule outcome, nothing rejected, with the
   fields that differ in the reason.
5. **Single document.** The rule engine outcome is kept.

"Oldest" and "newest" are Mercury's ``uploadedDate`` (``DocumentFacts.uploaded_date``,
from the gateway's ``drivers/lookup`` at decision time). Ties, and a missing
upload date (counted as the oldest), are broken by ``received_date`` and then
``document_guid``, so the same batch always gets the same answer -- never the
order documents were processed, created or loaded in.

On every decision, a driver matched from the page's licence (Driver Lookup's
``LICENCE_LOOKUP``) is proposed for mapping in Mercury (I-11).

Where the sign-off is silent or an answer is pending, the safe default is IN
(open questions I-19 to I-21 in the architecture document).

``decision_reason`` carries the rule engine's reason (clinical content): it
goes to the database and the Mercury comment, never to logs.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from typing import Any

from .models import BatchDecision, DocumentDecision, DocumentFacts, Path

CLEAN_PASS = "CP"
MANUAL_REVIEW = "IN"
MAX_AUTOMATED_PAGES = 2

NOTE_ATTACHED_REPORT = (
    "Medical report attached (more than two pages): not processed automatically."
)
NOTE_ALL_CUT_OFF = (
    "Every copy of this DMER is incomplete (top or bottom cut off): consider "
    "requesting a clearer copy."
)
NOTE_NO_RULE_OUTCOME = "No rule engine outcome recorded: sent for manual review."
NOTE_CUT_OFF_DIFFERS = (
    "A cut-off copy of this DMER differs from the clear copy: sent for manual review."
)
NOTE_CUT_OFF_UNCOMPARABLE = (
    "A cut-off copy of this DMER could not be compared with the clear copy "
    "(nothing readable to compare): sent for manual review."
)
# What a cut-off copy is compared on (I-4): the fields that identify the
# examination. Values are comparison_fields' normalized ones.
CUT_OFF_DATE_FIELDS = ("medical_examination_date", "medical_issued_date")
CUT_OFF_PHYSICIAN_PREFIX = "physician."
NOTE_DIFFERING = (
    "Waiting DMERs for this driver differ: each was processed on its own outcome."
)
NOTE_DRIVER_PROPOSED = (
    "Driver matched from the licence on the DMER; mapping to the driver's "
    "file proposed."
)
MERCURY_SUPPLIED = "MERCURY_SUPPLIED"
LICENCE_LOOKUP = "LICENCE_LOOKUP"
NOTE_COPIES_DISAGREE = (
    "Identical copies of this DMER received different rule engine outcomes; "
    "the newest copy's outcome was applied and the older copies were rejected "
    "as duplicates."
)


def decide(documents: Sequence[DocumentFacts]) -> BatchDecision:
    """Compute the outcome for every waiting document of one driver."""
    if not documents:
        raise ValueError("decide() needs at least one document")

    decisions: list[DocumentDecision] = []
    remaining: list[DocumentFacts] = []
    for doc in documents:
        if doc.page_count is not None and doc.page_count > MAX_AUTOMATED_PAGES:
            decisions.append(
                _decision(
                    doc, MANUAL_REVIEW, Path.ATTACHED_REPORT, NOTE_ATTACHED_REPORT
                )
            )
        elif doc.rule is None:
            # Completeness should prevent this; never guess an outcome.
            decisions.append(
                _decision(
                    doc, MANUAL_REVIEW, Path.NO_RULE_OUTCOME, NOTE_NO_RULE_OUTCOME
                )
            )
        else:
            remaining.append(doc)

    if remaining:
        # Unknown cut-off state (None) counts as cut off: the safe direction.
        clear = [d for d in remaining if d.is_cutoff is False]
        cut_off = [d for d in remaining if d.is_cutoff is not False]
        if not clear:
            decisions.extend(
                _decision(d, MANUAL_REVIEW, Path.ALL_CUT_OFF, NOTE_ALL_CUT_OFF)
                for d in cut_off
            )
        else:
            decisions.extend(_decide_clear(clear, cut_off))

    by_id = {d.document_id: d for d in decisions}
    ordered = tuple(by_id[doc.document_id] for doc in documents)  # input order
    return BatchDecision(decisions=ordered, summary=_summary(ordered))


def _decide_clear(
    clear: list[DocumentFacts], cut_off: list[DocumentFacts]
) -> list[DocumentDecision]:
    groups = _duplicate_groups(clear)  # newest first, within and across groups
    versions = [g[0] for g in groups]  # the newest copy of each distinct content

    # I-4: every cut-off copy must match one of the clear versions.
    cut_off_of: dict[str, DocumentFacts] = {}
    mismatched: list[tuple[DocumentFacts, dict[str, dict[str, Any]]]] = []
    for cut in cut_off:
        match = next(
            (v for v in versions if _cut_off_differences(cut, v) is None), None
        )
        if match is None:
            mismatched.append((cut, _cut_off_differences(cut, versions[0]) or {}))
        else:
            cut_off_of[cut.document_id] = match
    if mismatched:
        return _cut_off_differs(clear, cut_off, mismatched)

    # Different content: every version a clean pass -> only the newest is
    # processed; otherwise each version is processed on its own outcome.
    newest = versions[0]
    all_clean_pass = all(v.rule.outcome_code == CLEAN_PASS for v in versions)
    processed_ids = (
        {newest.document_id} if all_clean_pass else {v.document_id for v in versions}
    )
    # The document each version's copies are rejected in favour of.
    target_of = {
        v.document_id: v if v.document_id in processed_ids else newest for v in versions
    }
    processed = [v for v in versions if v.document_id in processed_ids]
    differing = _field_diff(processed) if len(processed) > 1 else None
    alone = len(clear) == 1 and not cut_off

    out: list[DocumentDecision] = []
    for version, *older in groups:
        target = target_of[version.document_id]
        if target is version:
            notes = [NOTE_DIFFERING] if differing is not None else []
            if any(d.rule.outcome_code != version.rule.outcome_code for d in older):
                notes.append(NOTE_COPIES_DISAGREE)
            if differing is not None:
                path = Path.DIFFERING_CONTENT
            elif alone:
                path = Path.SINGLE_DOCUMENT
            else:
                path = Path.DUPLICATE_RETAINED
            out.append(
                _decision(
                    version,
                    version.rule.outcome_code,
                    path,
                    *notes,
                    differing_fields=differing,
                )
            )
        else:
            # An older clean pass with different content than the newest.
            out.append(
                _decision(
                    version,
                    target.rule.outcome_code,
                    Path.CLEAN_PASS_SUPERSEDED,
                    is_duplicate=True,
                    duplicate_of=target.document_id,
                    differing_fields=_field_diff([target, version]),
                )
            )
        # Older copies of the same content.
        out += [
            _decision(
                d,
                target.rule.outcome_code,
                Path.DUPLICATE_REJECTED,
                is_duplicate=True,
                duplicate_of=target.document_id,
            )
            for d in older
        ]
    # Cut-off copies matching a clear version (their own outcomes, read from a
    # partial page, don't count).
    for cut in cut_off:
        target = target_of[cut_off_of[cut.document_id].document_id]
        out.append(
            _decision(
                cut,
                target.rule.outcome_code,
                Path.CUT_OFF_SUPERSEDED,
                is_duplicate=True,
                duplicate_of=target.document_id,
                superseded=True,
            )
        )
    return out


def _readable_on_cut_off(fields: dict[str, Any]) -> dict[str, Any]:
    """The comparison fields a cut-off copy can be checked on: the two dates
    and the physician's details when read, and every ticked checkbox. An
    unticked box or an empty field may simply be in the missing part of the
    page, so it isn't compared."""
    out: dict[str, Any] = {}
    for key, value in fields.items():
        if isinstance(value, bool):
            if value:
                out[key] = True
            continue
        identifying = key in CUT_OFF_DATE_FIELDS or key.startswith(
            CUT_OFF_PHYSICIAN_PREFIX
        )
        if identifying and value not in (None, ""):
            out[key] = value
    return out


def _cut_off_differences(
    cut_off: DocumentFacts, clear: DocumentFacts
) -> dict[str, dict[str, Any]] | None:
    """None when the cut-off copy matches the clear copy on everything
    readable on it (I-4). Otherwise ``{field: {document_id: value}}`` for the
    fields that differ -- empty when nothing on the cut-off copy could be
    compared, so a match can't be shown."""
    readable = _readable_on_cut_off(cut_off.comparison_fields or {})
    clear_fields = clear.comparison_fields or {}
    diff = {
        key: {cut_off.document_id: value, clear.document_id: clear_fields.get(key)}
        for key, value in readable.items()
        if clear_fields.get(key) != value
    }
    if diff or not readable:
        return diff
    return None


def _cut_off_differs(
    group: list[DocumentFacts],
    cut_off: list[DocumentFacts],
    mismatched: list[tuple[DocumentFacts, dict[str, dict[str, Any]]]],
) -> list[DocumentDecision]:
    """A cut-off copy doesn't match the clear copy (I-4): every copy is IN,
    nothing rejected, with the fields that differ."""
    diff: dict[str, dict[str, Any]] = {}
    for _, fields in mismatched:
        for key, values in fields.items():
            diff.setdefault(key, {}).update(values)
    note = NOTE_CUT_OFF_DIFFERS if diff else NOTE_CUT_OFF_UNCOMPARABLE
    return [
        _decision(d, MANUAL_REVIEW, Path.CUT_OFF_DIFFERS, note, differing_fields=diff)
        for d in (*group, *cut_off)
    ]


def _duplicate_groups(docs: Iterable[DocumentFacts]) -> list[list[DocumentFacts]]:
    """Group by comparison_hash (no hash -> its own group); newest first in
    each, and the groups ordered by their newest copy, newest first."""
    groups: dict[str, list[DocumentFacts]] = {}
    for doc in docs:
        key = doc.comparison_hash or f"no-hash:{doc.document_id}"
        groups.setdefault(key, []).append(doc)
    ordered = [sorted(g, key=_recency, reverse=True) for g in groups.values()]
    return sorted(ordered, key=lambda g: _recency(g[0]), reverse=True)


def _recency(doc: DocumentFacts) -> tuple[float, float, str]:
    """Sort key for "newest": Mercury's uploaded_date, then received_date,
    then document_guid, so ties always break the same way. A missing date
    counts as the oldest."""

    def ts(value) -> float:
        return value.timestamp() if value else float("-inf")

    return ts(doc.uploaded_date), ts(doc.received_date), doc.document_guid


def _field_diff(docs: list[DocumentFacts]) -> dict[str, dict[str, Any]]:
    """{field: {document_id: value}} for every comparison field that differs."""
    fields = [d.comparison_fields or {} for d in docs]
    keys = sorted(set().union(*fields) - {"version"})
    return {
        key: {d.document_id: f.get(key) for d, f in zip(docs, fields, strict=True)}
        for key in keys
        if len({repr(f.get(key)) for f in fields}) > 1
    }


def _decision(
    doc: DocumentFacts,
    outcome_code: str,
    path: Path,
    *notes: str,
    is_duplicate: bool = False,
    duplicate_of: str | None = None,
    superseded: bool = False,
    **extra: Any,
) -> DocumentDecision:
    driver_mapped = doc.driver_resolved_by == MERCURY_SUPPLIED
    proposed = doc.driver_key if doc.driver_resolved_by == LICENCE_LOOKUP else None
    if proposed:
        notes = (*notes, NOTE_DRIVER_PROPOSED)
    reason: dict[str, Any] = {"path": path.value, "notes": list(notes)}
    if doc.uploaded_date is not None:
        # What "oldest"/"newest" was decided on, kept for the audit trail.
        reason["uploaded_date"] = doc.uploaded_date.isoformat()
    if doc.rule is not None:
        reason["rule_outcome"] = doc.rule.outcome_code
        reason["rule_reason"] = doc.rule.reason
        reason["rules_version"] = doc.rule.rules_version
    reason.update({k: v for k, v in extra.items() if v is not None})
    return DocumentDecision(
        document_id=doc.document_id,
        outcome_code=outcome_code,
        path=path,
        is_duplicate=is_duplicate,
        duplicate_of_document_id=duplicate_of,
        superseded_by_cutoff_rule=superseded,
        driver_mapped=driver_mapped,
        proposed_driver_key=proposed,
        reason=reason,
    )


def _summary(decisions: Sequence[DocumentDecision]) -> dict[str, Any]:
    """``driver_evaluation.decision_summary``: counts and ids only, no clinical text."""
    paths = Counter(d.path.value for d in decisions)
    return {
        "document_count": len(decisions),
        "rejected_count": sum(d.is_duplicate for d in decisions),
        "cut_off_count": paths[Path.ALL_CUT_OFF] + paths[Path.CUT_OFF_SUPERSEDED],
        "attached_report_count": paths[Path.ATTACHED_REPORT],
        "driver_mapping_proposed_count": sum(
            d.proposed_driver_key is not None for d in decisions
        ),
        "outcome_counts": dict(Counter(d.outcome_code for d in decisions)),
        "paths": dict(paths),
        "retained_document_ids": [
            d.document_id
            for d in decisions
            if d.path
            in (Path.DUPLICATE_RETAINED, Path.SINGLE_DOCUMENT, Path.DIFFERING_CONTENT)
        ],
    }
