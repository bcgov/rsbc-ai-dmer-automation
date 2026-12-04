"""Cut-off detection for a faxed/scanned DMER page (Stage A post-step).

Determines whether the top (header) and bottom (examiner / signature) bands of
the MV2011C form survived the fax/scan, from the layout the custom-model call
already returned — no extra Document Intelligence call and no LLM (see
``docs/development/stages/02-extraction.md`` §Cut-off detection in practice).

The custom-model result is used rather than the tiled OCR because the tiled path
runs on an image with the top Protected B band cropped off (``render.py``), so
it can never see the header.

Two kinds of evidence:

- **Printed anchors** — form labels at fixed relative positions, fuzzy-matched
  against the page's DI lines (fax OCR is noisy, e.g. "REI ATIONCHID WITH
  DATIENT"), and only counted inside their expected vertical band.
- **Custom-model fields** (bottom band only) — the examiner-block fields the
  model is trained on. A field counts only when it was actually located (has a
  value or a bounding region); an absent field still reports a high
  ``confidence`` (the model is confident it is empty), so confidence is ignored.

The fax-machine banner at the very top ("03/06/2024 WED 16:29 FAX ...") is not
a form element and is deliberately not an anchor.

``has_header`` / ``has_signature`` / ``is_cutoff`` stay three separate flags —
Intake needs to know which half of the form is missing. A page with no layout
lines yields all three as ``None`` (undeterminable), never a guessed ``False``.

Pure functions over plain dicts (the :class:`~dmer_common.doc_intelligence.DIResult`
shape), unit-testable without Azure.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

from .schemas import CutoffFlags

# Printed form labels in the top band (above the Protected B office area).
HEADER_ANCHORS: tuple[str, ...] = (
    "DRIVER'S MEDICAL EXAMINATION",
    "RoadSafetyBC",
    "AREA ABOVE FOR OFFICE USE",
)
# Printed form labels in the bottom examiner / signature / submission block.
SIGNATURE_ANCHORS: tuple[str, ...] = (
    "EXAMINING PHYSICIAN'S OR NP'S NAME AND ADDRESS",
    "Examination Date",
    "Physician's or NP's Signature",
    "TELEPHONE NO.",
    "PHYSICIAN OR NP: FAX TO 250-952-6888 OR MAIL TO RoadSafetyBC",
)
# Custom-model fields that live in the bottom examiner / signature block.
SIGNATURE_FIELDS: tuple[str, ...] = (
    "doctor_signature",
    "medical_examination_date",
    "physician_or_np_fax_present",
)

# Printed texts the custom model reads into fields (exact, case and spacing
# included). The not-a-DMER check needs either one (not_a_dmer_reason); the
# header band also needs HEADER_FIELD_TEXT on top of its anchors, since the
# "RoadSafetyBC" header also appears on other RoadSafetyBC forms.
HEADER_FIELD = "reason_for_examination_and_class_present"
HEADER_FIELD_TEXT = "REASON FOR EXAMINATION AND CLASS"  # the value must equal it
SIGNATURE_FIELD = "physician_or_np_fax_present"
SIGNATURE_FIELD_TEXT = "PHYSICIAN OR NP:"  # the value must contain it

# Header anchors must start in the top HEADER_MAX_Y of the page; signature
# anchors at or below SIGNATURE_MIN_Y. Guards against a label matching
# similar text elsewhere on the page.
HEADER_MAX_Y = 0.20
SIGNATURE_MIN_Y = 0.60
# A band is present when at least this many of its anchors are found.
MIN_ANCHORS = 2
# Fuzzy-match threshold (0..1) between an anchor and a line window.
MATCH_THRESHOLD = 0.80

_NON_ALNUM = re.compile(r"[^0-9a-z]+")
# DI field keys that carry an extracted value (besides ``content``).
_VALUE_KEY_PREFIX = "value"


def _normalize(text: str) -> str:
    """Casefold and collapse punctuation/whitespace so OCR noise matters less."""
    return _NON_ALNUM.sub(" ", text.casefold()).strip()


def _similarity(anchor: str, line: str) -> float:
    """Best fuzzy score of ``anchor`` against any same-length word window of ``line``.

    Windows let a short anchor match inside a longer line (e.g. the fax footer
    line carries more text than the anchor) without full substring search.
    """
    a = _normalize(anchor)
    words = _normalize(line).split()
    if not a or not words:
        return 0.0
    n = len(a.split())
    best = 0.0
    for size in {max(n - 1, 1), n, n + 1}:
        for start in range(max(len(words) - size + 1, 1)):
            window = " ".join(words[start : start + size])
            best = max(best, SequenceMatcher(None, a, window).ratio())
            if best == 1.0:
                return best
    return best


def _lines(page: dict[str, Any]) -> list[tuple[str, float]]:
    """Return ``(content, y_top_ratio)`` for each DI line on ``page``."""
    height = page.get("height") or 0
    if height <= 0:
        return []
    out: list[tuple[str, float]] = []
    for line in page.get("lines") or []:
        polygon = line.get("polygon") or []
        ys = polygon[1::2]
        if not ys:
            continue
        out.append((line.get("content", ""), min(ys) / height))
    return out


def matched_anchors(
    lines: list[tuple[str, float]],
    anchors: tuple[str, ...],
    *,
    min_y: float = 0.0,
    max_y: float = 1.0,
    threshold: float = MATCH_THRESHOLD,
) -> list[str]:
    """Return the anchors found in a line whose top lies within ``[min_y, max_y]``."""
    in_band = [text for text, y in lines if min_y <= y <= max_y]
    return [
        anchor
        for anchor in anchors
        if any(_similarity(anchor, text) >= threshold for text in in_band)
    ]


def _field_located(raw: Any) -> bool:
    """True when a DI field was actually found (a value or a bounding region)."""
    if not isinstance(raw, dict):
        return False
    if raw.get("boundingRegions") or raw.get("content"):
        return True
    return any(
        key.startswith(_VALUE_KEY_PREFIX) and value not in (None, "")
        for key, value in raw.items()
    )


def field_text(raw: Any) -> str:
    """The text the model read for a DI field (``valueString``, else
    ``content``), as returned -- no trimming or case change; "" when none."""
    if not isinstance(raw, dict):
        return ""
    for key in ("valueString", "content"):
        value = raw.get(key)
        if value is not None:
            return str(value)
    return ""


def header_field_matches(fields: dict[str, Any]) -> bool:
    """True when :data:`HEADER_FIELD` reads exactly :data:`HEADER_FIELD_TEXT`."""
    return field_text((fields or {}).get(HEADER_FIELD)) == HEADER_FIELD_TEXT


def signature_field_matches(fields: dict[str, Any]) -> bool:
    """True when :data:`SIGNATURE_FIELD` contains :data:`SIGNATURE_FIELD_TEXT`."""
    return SIGNATURE_FIELD_TEXT in field_text((fields or {}).get(SIGNATURE_FIELD))


# The custom model's signature-type field for the physician's / NP's
# signature. Document Intelligence returns valueSignature "signed" or
# "unsigned" when it finds the signature box, nothing when it doesn't.
DOCTOR_SIGNATURE_FIELD = "doctor_signature"
SIGNED = "signed"
SIGNATURE_NOT_FOUND = "not found"


def doctor_signature_status(fields: dict[str, Any]) -> str:
    """ "signed", "unsigned" (box found, empty), or "not found" (box not on
    page 1, e.g. cut off). Only "signed" counts as signed."""
    raw = (fields or {}).get(DOCTOR_SIGNATURE_FIELD)
    value = raw.get("valueSignature") if isinstance(raw, dict) else None
    return str(value) if value else SIGNATURE_NOT_FOUND


def located_fields(fields: dict[str, Any], names: tuple[str, ...]) -> list[str]:
    """Return the ``names`` present in the custom-model ``fields`` output."""
    return [name for name in names if _field_located(fields.get(name))]


def located_field_count(fields: dict[str, Any]) -> int:
    """How many custom-model fields were actually found on the page.

    The model emits every trained field whether or not it is on the page, so
    the raw field count says nothing; this counts only located ones. Logged
    to tune the not-a-DMER check, not used by it yet."""
    return sum(1 for raw in (fields or {}).values() if _field_located(raw))


def not_a_dmer_form(flags: CutoffFlags) -> bool:
    """True when page 1 shows **neither** the form header **nor** the examiner
    / signature block. No longer what decides NOT_A_DMER_FORM (that is
    :func:`not_a_dmer_reason`: document confidence and the form's printed
    texts); kept as a description of the band flags.

    A real faxed DMER keeps at least one band; losing one is a cut-off copy
    (``is_cutoff``). Unknown flags (no page layout at all) are not judged.
    """
    return flags.has_header is False and flags.has_signature is False


# The custom model's confidence that page 1 is the form it was trained on
# (analyzeResult.documents[0].confidence) must reach this for the document to
# be treated as a DMER. Measured on DEV and TEST (2026-12-02): real MV2011C
# pages, cut-off copies included, 0.988-0.999; other documents 0.001-0.228 --
# among them other RoadSafetyBC forms whose generic labels ("Examination
# Date", "TELEPHONE NO.") pass the band check. NOT_A_DMER_MIN_CONFIDENCE
# overrides it.
MIN_DOCUMENT_CONFIDENCE = 0.95


def not_a_dmer_reason(
    flags: CutoffFlags,
    document_confidence: float | None,
    *,
    min_confidence: float = MIN_DOCUMENT_CONFIDENCE,
) -> str | None:
    """Why page 1 is not a DMER form, or None when it is one.

    A DMER needs **both**:

    - the model's document confidence >= *min_confidence* (missing -- no
      document returned -- can't confirm the form, so it fails too); and
    - at least one of the form's printed texts read into its field:
      :data:`HEADER_FIELD` equal to :data:`HEADER_FIELD_TEXT`, **or**
      :data:`SIGNATURE_FIELD` containing :data:`SIGNATURE_FIELD_TEXT`
      (``flags.header_field_matched`` / ``signature_field_matched``).

    The reason is a safe detail (numbers and field names, no document
    content) for the failure record and the logs.
    """
    if document_confidence is None:
        return f"document_confidence missing (need >= {min_confidence:g})"
    if document_confidence < min_confidence:
        return f"document_confidence={document_confidence:.3f} < {min_confidence:g}"
    if not (flags.header_field_matched or flags.signature_field_matched):
        return f"form text not found ({HEADER_FIELD}, {SIGNATURE_FIELD})"
    return None


def detect_cutoff(page: dict[str, Any] | None, fields: dict[str, Any]) -> CutoffFlags:
    """Compute the three cut-off flags for page 1.

    ``page`` is ``DIResult.pages[0]`` and ``fields`` the first document's
    ``fields`` from the same custom-model call.

    - header: >= :data:`MIN_ANCHORS` header anchors in the top band **and**
      :data:`HEADER_FIELD` reads exactly :data:`HEADER_FIELD_TEXT`;
    - examiner / signature block: >= :data:`MIN_ANCHORS` signature anchors in
      the bottom band, or a located :data:`SIGNATURE_FIELDS` field.
      (:data:`SIGNATURE_FIELD` containing :data:`SIGNATURE_FIELD_TEXT` is
      recorded as ``signature_field_matched`` but not required here.)

    The two field results are recorded even without a page layout (the
    not-a-DMER check uses them); the three flags are then None.
    """
    header_field = header_field_matches(fields)
    signature_field = signature_field_matches(fields)
    lines = _lines(page or {})
    if not lines:
        return CutoffFlags(
            header_field_matched=header_field, signature_field_matched=signature_field
        )

    header = matched_anchors(lines, HEADER_ANCHORS, max_y=HEADER_MAX_Y)
    signature = matched_anchors(lines, SIGNATURE_ANCHORS, min_y=SIGNATURE_MIN_Y)
    signature_fields = located_fields(fields, SIGNATURE_FIELDS)

    has_header = len(header) >= MIN_ANCHORS and header_field
    # The fax text is not required here (it is recorded, and used by the
    # not-a-DMER check); the bottom band is its labels or a located field.
    has_signature = len(signature) >= MIN_ANCHORS or bool(signature_fields)
    return CutoffFlags(
        has_header=has_header,
        has_signature=has_signature,
        is_cutoff=not (has_header and has_signature),
        header_anchors=header,
        signature_anchors=signature,
        signature_fields=signature_fields,
        header_field_matched=header_field,
        signature_field_matched=signature_field,
    )
