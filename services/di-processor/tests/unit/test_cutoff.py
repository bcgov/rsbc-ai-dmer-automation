"""Unit tests for cut-off detection (has_header / has_signature / is_cutoff).

Behaviour specs (GIVEN/WHEN/THEN). The fixture is trimmed from a real
``rsbc-ocr-dmer-v9`` analyze result whose page 1 is cut off at the bottom; the
other cases use synthetic DI-shaped pages.
"""

from __future__ import annotations

import json
from pathlib import Path

from di_processor.extraction.cutoff import (
    HEADER_ANCHORS,
    HEADER_FIELD,
    HEADER_FIELD_TEXT,
    SIGNATURE_ANCHORS,
    SIGNATURE_FIELD,
    detect_cutoff,
    doctor_signature_status,
    located_field_count,
    located_fields,
    not_a_dmer_form,
    not_a_dmer_reason,
)

FIXTURE = Path(__file__).parent.parent / "fixtures" / "top_level_raw_cutoff_bottom.json"

PAGE_H = 11.0


def _line(content: str, y_ratio: float) -> dict:
    """A DI line whose top edge sits at ``y_ratio`` of the page height."""
    y0 = y_ratio * PAGE_H
    y1 = y0 + 0.12
    return {"content": content, "polygon": [0.5, y0, 5.0, y0, 5.0, y1, 0.5, y1]}


def _page(*lines: dict) -> dict:
    return {"pageNumber": 1, "width": 8.5, "height": PAGE_H, "lines": list(lines)}


HEADER_LINES = (
    _line("03/06/2024 WED 16:29 FAX 000 000 0000", 0.0),
    _line("RoadSafetyBC", 0.043),
    _line("DRIVER'S MEDICAL EXAMINATION", 0.057),
    _line("AREA ABOVE FOR OFFICE USE", 0.107),
)
# The two printed texts the model reads into fields on a real form; a band
# also needs its field (cutoff.HEADER_FIELD / SIGNATURE_FIELD).
HEADER_FIELD_OK = {HEADER_FIELD: {"type": "string", "valueString": HEADER_FIELD_TEXT}}
SIGNATURE_FIELD_OK = {
    SIGNATURE_FIELD: {
        "type": "string",
        "valueString": "PHYSICIAN OR NP: FAX TO 250-952-6888 OR MAIL TO RoadSafetyBC",
    }
}
BOTH_FIELDS_OK = {**HEADER_FIELD_OK, **SIGNATURE_FIELD_OK}


def _real_fixture_fields(raw: dict) -> dict:
    """The fixture's fields plus HEADER_FIELD, which the fixture's trim dropped
    (its header band is intact, so the model would have read the text)."""
    return {**raw["documents"][0]["fields"], **HEADER_FIELD_OK}


BODY_LINES = (
    _line("B. VISION SCREENING AND PHYSICAL FINDINGS AFFECTING DRIVING", 0.5),
)
SIGNATURE_LINES = (
    _line("EXAMINING PHYSICIAN'S OR NP'S NAME AND ADDRESS", 0.90),
    _line("Examination Date", 0.93),
    _line("Physician's or NP's Signature", 0.93),
    _line("TELEPHONE NO.", 0.95),
    _line(
        "PHYSICIAN OR NP: FAX TO 250-952-6888 OR MAIL TO RoadSafetyBC, "
        "P.O. BOX 9254, STN PROV GOVT, VICTORIA, BC, V8W 9J2",
        0.98,
    ),
)


def test_real_sample_cut_off_at_bottom():
    # GIVEN the real DI output of a DMER whose signature block was cut off
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    page = raw["pages"][0]
    fields = _real_fixture_fields(raw)

    # WHEN cut-off detection runs
    flags = detect_cutoff(page, fields)

    # THEN the header is present, the signature band is not, and it is cut off
    assert flags.has_header is True
    assert flags.has_signature is False
    assert flags.is_cutoff is True
    assert set(flags.header_anchors) == set(HEADER_ANCHORS)
    assert flags.signature_anchors == []
    # the examiner-block fields exist but were not located (confidence only)
    assert flags.signature_fields == []


def test_intact_page_is_not_cut_off():
    # GIVEN a page with both the header and the signature block
    page = _page(*HEADER_LINES, *BODY_LINES, *SIGNATURE_LINES)

    flags = detect_cutoff(page, BOTH_FIELDS_OK)

    # THEN both bands are present and it is not cut off
    assert (flags.has_header, flags.has_signature, flags.is_cutoff) == (
        True,
        True,
        False,
    )
    assert set(flags.signature_anchors) == set(SIGNATURE_ANCHORS)


def test_header_cut_off():
    # GIVEN the top of the form is missing (only the fax banner survived)
    page = _page(HEADER_LINES[0], *BODY_LINES, *SIGNATURE_LINES)

    flags = detect_cutoff(page, SIGNATURE_FIELD_OK)

    # THEN the header is missing and it is cut off; the fax banner never counts
    assert flags.has_header is False
    assert flags.has_signature is True
    assert flags.is_cutoff is True
    assert flags.header_anchors == []


def test_both_bands_cut_off():
    # GIVEN only the body of the form survived
    flags = detect_cutoff(_page(*BODY_LINES), {})

    assert (flags.has_header, flags.has_signature, flags.is_cutoff) == (
        False,
        False,
        True,
    )


def test_single_surviving_anchor_is_not_enough():
    # GIVEN only one header anchor survived (the top was partially cut)
    page = _page(HEADER_LINES[3], *BODY_LINES, *SIGNATURE_LINES)

    # THEN one anchor is below the 2-anchor minimum: header treated as missing
    assert detect_cutoff(page, BOTH_FIELDS_OK).has_header is False


def test_noisy_ocr_still_matches():
    # GIVEN fax-degraded OCR of the anchors (the kind DI returns on faxes)
    page = _page(
        _line("RoadSafetyB C", 0.04),
        _line("DRIVER'S MEDlCAL EXAMlNATION", 0.06),
        *BODY_LINES,
        _line("EXAMINING PHYSICIAN'S OR NP's NAME AND ADDRES", 0.90),
        _line("Physicians or NP's Signalure", 0.93),
    )

    flags = detect_cutoff(page, BOTH_FIELDS_OK)

    # THEN the fuzzy match still finds both bands
    assert flags.has_header is True
    assert flags.has_signature is True
    assert flags.is_cutoff is False


def test_anchor_outside_its_band_is_ignored():
    # GIVEN signature-block labels appearing mid-page (e.g. a stapled page 2
    # rendered into page 1, or similar text in the body)
    page = _page(
        *HEADER_LINES,
        _line("Examination Date", 0.30),
        _line("TELEPHONE NO.", 0.35),
    )

    # THEN they do not count as the bottom band's labels (the fax field is
    # left out, so only the labels could make the band)
    flags = detect_cutoff(page, HEADER_FIELD_OK)
    assert flags.signature_anchors == []
    assert flags.has_signature is False
    assert flags.is_cutoff is True


def test_located_signature_field_counts_without_anchors():
    # GIVEN the anchors were unreadable but the model located the exam date
    fields = {
        "medical_examination_date": {
            "type": "string",
            "valueString": "2024-03-06",
            "boundingRegions": [{"pageNumber": 1, "polygon": [1, 10, 2, 10]}],
            "confidence": 0.9,
        },
        **BOTH_FIELDS_OK,
    }
    flags = detect_cutoff(_page(*HEADER_LINES, *BODY_LINES), fields)

    # THEN the signature band is considered present (the read fax field is
    # located evidence too)
    assert flags.has_signature is True
    assert flags.signature_fields == [
        "medical_examination_date",
        "physician_or_np_fax_present",
    ]
    assert flags.is_cutoff is False


def test_confidence_only_field_is_not_located():
    # GIVEN absent fields (DI still reports a high confidence that they're empty)
    fields = {
        "doctor_signature": {"type": "signature"},
        "medical_examination_date": {"type": "string", "confidence": 0.981},
        "physician_or_np_fax_present": {"type": "string", "confidence": 0.934},
    }
    # THEN none of them counts as located
    assert located_fields(fields, tuple(fields)) == []


def test_signed_signature_field_is_located():
    fields = {"doctor_signature": {"type": "signature", "valueSignature": "signed"}}
    assert located_fields(fields, ("doctor_signature",)) == ["doctor_signature"]


def test_no_layout_is_undeterminable():
    # GIVEN no page / no lines WHEN detecting THEN every flag is None, not False
    for page in (None, {}, _page(), {"height": 0, "lines": HEADER_LINES}):
        flags = detect_cutoff(page, {})
        assert (flags.has_header, flags.has_signature, flags.is_cutoff) == (
            None,
            None,
            None,
        )


# --- not a DMER form (NOT_A_DMER_FORM) ---------------------------------------


def test_page_without_either_band_is_not_a_dmer_form():
    # GIVEN a page with text but neither the form header nor the examiner block
    # (a letter, a lab report, a fax cover sheet)
    page = _page(
        _line("03/06/2024 WED 16:29 FAX 000 000 0000", 0.0),
        _line("LABORATORY REPORT", 0.1),
        _line("Results attached for your review", 0.5),
    )

    # WHEN checked
    flags = detect_cutoff(page, {})

    # THEN it is not judged a DMER form
    assert (flags.has_header, flags.has_signature) == (False, False)
    assert not_a_dmer_form(flags) is True


def test_only_the_body_surviving_is_not_a_dmer_form():
    # GIVEN both bands cut off (only the body of the form survived): too
    # incomplete to identify, so it goes the same way
    assert not_a_dmer_form(detect_cutoff(_page(*BODY_LINES), {})) is True


def test_intact_dmer_is_a_dmer_form():
    page = _page(*HEADER_LINES, *BODY_LINES, *SIGNATURE_LINES)
    assert not_a_dmer_form(detect_cutoff(page, BOTH_FIELDS_OK)) is False


def test_cut_off_copy_with_one_band_is_still_a_dmer_form():
    # GIVEN a cut-off copy that kept one band (header only, or examiner only)
    header_only = detect_cutoff(_page(*HEADER_LINES, *BODY_LINES), HEADER_FIELD_OK)
    signature_only = detect_cutoff(
        _page(*BODY_LINES, *SIGNATURE_LINES), SIGNATURE_FIELD_OK
    )

    # THEN it stays a (cut-off) DMER, handled by the Decision Gateway
    assert header_only.is_cutoff is True
    assert not_a_dmer_form(header_only) is False
    assert signature_only.is_cutoff is True
    assert not_a_dmer_form(signature_only) is False


def test_real_bottom_cut_off_sample_is_a_dmer_form():
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    flags = detect_cutoff(raw["pages"][0], _real_fixture_fields(raw))
    assert not_a_dmer_form(flags) is False


def test_located_examiner_field_alone_keeps_it_a_dmer_form():
    # GIVEN no printed anchors at all, but the model located the exam date
    fields = {
        "medical_examination_date": {
            "valueString": "2024-03-06",
            "boundingRegions": [{"pageNumber": 1, "polygon": [1, 10, 2, 10]}],
        },
        **SIGNATURE_FIELD_OK,
    }
    flags = detect_cutoff(_page(*BODY_LINES), fields)

    # THEN the examiner block counts as present: not judged "not a DMER"
    assert flags.has_signature is True
    assert not_a_dmer_form(flags) is False


def test_unknown_layout_is_not_judged():
    # GIVEN no page layout (flags None) THEN the check doesn't fire: such a PDF
    # fails later as unreadable instead
    assert not_a_dmer_form(detect_cutoff(None, {})) is False


def test_located_field_count_counts_only_found_fields():
    fields = {
        "dl_number": {"valueString": "X", "confidence": 0.9},
        "medical_examination_date": {"type": "string", "confidence": 0.98},
        "doctor_signature": {"type": "signature", "valueSignature": "signed"},
        "not_a_dict": "x",
    }
    assert located_field_count(fields) == 2
    assert located_field_count({}) == 0


# --- not a DMER form by document confidence (not_a_dmer_reason) --------------

# Another RoadSafetyBC form seen in TEST (an MV 2402): "RoadSafetyBC" at the
# top, "Examination Date" and "TELEPHONE NO." at the bottom -- enough for the
# band check to call it a DMER cut off at the top.
OTHER_ROADSAFETYBC_FORM_LINES = (
    _line("RoadSafetyBC", 0.05),
    _line("Some other RoadSafetyBC form", 0.4),
    _line("Examination Date", 0.80),
    _line("TELEPHONE NO.", 0.85),
)


def test_other_roadsafetybc_form_fails_the_confidence_and_the_fields():
    # GIVEN the other form: its generic labels pass the bottom band (so the
    # bands alone would call it a DMER cut off at the top), but neither field
    # reads its form text (TEST: both empty)
    flags = detect_cutoff(_page(*OTHER_ROADSAFETYBC_FORM_LINES), {})
    assert flags.signature_anchors == ["Examination Date", "TELEPHONE NO."]
    assert (flags.has_header, flags.has_signature) == (False, True)
    assert (flags.header_field_matched, flags.signature_field_matched) == (
        False,
        False,
    )

    # WHEN checked with the model's document confidence for it (TEST: 0.067)
    reason = not_a_dmer_reason(flags, 0.067)

    # THEN it is not a DMER; the confidence rule is reported first
    assert reason == "document_confidence=0.067 < 0.95"
    # AND even a confident model wouldn't save it: neither form text read
    assert not_a_dmer_reason(flags, 0.99) == (
        "form text not found (reason_for_examination_and_class_present, physician_or_np_fax_present)"
    )


def test_intact_dmer_with_a_confident_model_is_a_dmer():
    flags = detect_cutoff(
        _page(*HEADER_LINES, *BODY_LINES, *SIGNATURE_LINES), BOTH_FIELDS_OK
    )
    assert not_a_dmer_reason(flags, 0.999) is None


def test_cut_off_dmer_with_a_confident_model_is_still_a_dmer():
    # GIVEN real cut-off copies (DEV: 0.998 with one band missing)
    header_only = detect_cutoff(_page(*HEADER_LINES, *BODY_LINES), HEADER_FIELD_OK)
    signature_only = detect_cutoff(
        _page(*BODY_LINES, *SIGNATURE_LINES), SIGNATURE_FIELD_OK
    )

    # THEN they carry on as (cut-off) DMERs
    assert not_a_dmer_reason(header_only, 0.998) is None
    assert not_a_dmer_reason(signature_only, 0.998) is None


def test_confidence_must_reach_095():
    flags = detect_cutoff(
        _page(*HEADER_LINES, *BODY_LINES, *SIGNATURE_LINES), BOTH_FIELDS_OK
    )
    assert not_a_dmer_reason(flags, 0.95) is None
    assert not_a_dmer_reason(flags, 0.949) == "document_confidence=0.949 < 0.95"


def test_missing_confidence_is_not_a_dmer():
    # GIVEN the model returned no document (so no confidence) THEN the form
    # can't be confirmed: not a DMER
    flags = detect_cutoff(
        _page(*HEADER_LINES, *BODY_LINES, *SIGNATURE_LINES), BOTH_FIELDS_OK
    )
    assert (
        not_a_dmer_reason(flags, None) == "document_confidence missing (need >= 0.95)"
    )


def test_page_without_either_form_text_is_not_a_dmer_with_a_confident_model():
    flags = detect_cutoff(_page(*BODY_LINES), {})
    assert not_a_dmer_reason(flags, 0.99) == (
        "form text not found "
        "(reason_for_examination_and_class_present, physician_or_np_fax_present)"
    )


def test_either_form_text_is_enough_for_a_dmer():
    page = _page(*BODY_LINES)  # no labels at all: the texts alone decide
    assert not_a_dmer_reason(detect_cutoff(page, HEADER_FIELD_OK), 0.99) is None
    assert not_a_dmer_reason(detect_cutoff(page, SIGNATURE_FIELD_OK), 0.99) is None
    assert not_a_dmer_reason(detect_cutoff(page, BOTH_FIELDS_OK), 0.99) is None


def test_form_text_does_not_make_up_for_low_confidence():
    flags = detect_cutoff(_page(*BODY_LINES), BOTH_FIELDS_OK)
    assert not_a_dmer_reason(flags, 0.94) == "document_confidence=0.940 < 0.95"


def test_minimum_confidence_can_be_set():
    # a page with its bottom band (labels + fax field) but no header
    flags = detect_cutoff(_page(*OTHER_ROADSAFETYBC_FORM_LINES), SIGNATURE_FIELD_OK)
    assert not_a_dmer_reason(flags, 0.067, min_confidence=0.05) is None
    assert (
        not_a_dmer_reason(flags, 0.97, min_confidence=0.98)
        == "document_confidence=0.970 < 0.98"
    )


# --- the two band fields (HEADER_FIELD / SIGNATURE_FIELD) --------------------


def test_header_needs_its_field_as_well_as_its_labels():
    page = _page(*HEADER_LINES, *BODY_LINES, *SIGNATURE_LINES)

    # GIVEN all header labels but the field not read THEN no header
    flags = detect_cutoff(page, SIGNATURE_FIELD_OK)
    assert flags.header_anchors and flags.header_field_matched is False
    assert flags.has_header is False
    assert flags.is_cutoff is True

    # GIVEN the field but too few labels THEN no header either
    flags = detect_cutoff(_page(HEADER_LINES[1], *BODY_LINES), BOTH_FIELDS_OK)
    assert flags.header_field_matched is True
    assert flags.has_header is False


def test_signature_block_does_not_need_the_fax_text():
    page = _page(*HEADER_LINES, *BODY_LINES, *SIGNATURE_LINES)

    # GIVEN all bottom labels but the fax field not read THEN the signature
    # block still counts (labels are enough); the fax result is only recorded
    flags = detect_cutoff(page, HEADER_FIELD_OK)
    assert flags.signature_field_matched is False
    assert flags.has_signature is True
    assert flags.is_cutoff is False

    # GIVEN neither bottom labels nor a located examiner field THEN no block
    flags = detect_cutoff(_page(*HEADER_LINES, *BODY_LINES), HEADER_FIELD_OK)
    assert flags.has_signature is False
    assert flags.is_cutoff is True

    # GIVEN the fax field read but no bottom labels: the read field is itself
    # located examiner-block evidence, so the band counts
    flags = detect_cutoff(_page(*HEADER_LINES, *BODY_LINES), BOTH_FIELDS_OK)
    assert flags.signature_anchors == []
    assert flags.signature_fields == ["physician_or_np_fax_present"]
    assert flags.has_signature is True


def _with_text(field: str, text: str) -> dict:
    return {field: {"type": "string", "valueString": text}}


def test_header_field_must_equal_the_text_exactly():
    page = _page(*HEADER_LINES, *BODY_LINES, *SIGNATURE_LINES)
    for text, expected in (
        ("REASON FOR EXAMINATION AND CLASS", True),
        ("Reason for examination and class", False),  # case differs
        ("REASON FOR EXAMINATION AND CLASS ", False),  # trailing space
        ("REASON FOR EXAMINATION AND CLASS 5", False),  # more than the text
        ("", False),
    ):
        fields = {**SIGNATURE_FIELD_OK, **_with_text(HEADER_FIELD, text)}
        assert detect_cutoff(page, fields).has_header is expected, text


def test_signature_field_must_contain_the_text_exactly():
    page = _page(*HEADER_LINES, *BODY_LINES, *SIGNATURE_LINES)
    for text, expected in (
        ("PHYSICIAN OR NP:", True),
        ("PHYSICIAN OR NP: FAX TO 250-952-6888 OR MAIL TO RoadSafetyBC", True),
        ("x PHYSICIAN OR NP: FAX TO", True),  # contained anywhere
        ("Physician or NP: FAX TO", False),  # case differs
        ("PHYSICIAN OR NP : FAX TO", False),  # space before the colon
        ("", False),
    ):
        fields = {**HEADER_FIELD_OK, **_with_text(SIGNATURE_FIELD, text)}
        assert detect_cutoff(page, fields).signature_field_matched is expected, text


def test_field_text_falls_back_to_content():
    page = _page(*HEADER_LINES, *BODY_LINES, *SIGNATURE_LINES)
    fields = {
        HEADER_FIELD: {"type": "string", "content": HEADER_FIELD_TEXT},
        SIGNATURE_FIELD: {"type": "string", "content": "PHYSICIAN OR NP: FAX TO"},
    }
    flags = detect_cutoff(page, fields)
    assert (flags.has_header, flags.has_signature, flags.is_cutoff) == (
        True,
        True,
        False,
    )


def test_no_layout_still_records_the_field_results():
    # GIVEN no page layout THEN the band flags are unknown, but the two field
    # results (which the not-a-DMER check uses) are still recorded
    flags = detect_cutoff(None, BOTH_FIELDS_OK)
    assert (flags.has_header, flags.has_signature, flags.is_cutoff) == (
        None,
        None,
        None,
    )
    assert (flags.header_field_matched, flags.signature_field_matched) == (True, True)
    assert not_a_dmer_reason(flags, 0.99) is None


def test_doctor_signature_status():
    def sig(**raw):
        return {"doctor_signature": {"type": "signature", **raw}}

    assert doctor_signature_status(sig(valueSignature="signed")) == "signed"
    assert doctor_signature_status(sig(valueSignature="unsigned")) == "unsigned"
    # box not found: only the type (and a confidence it is empty)
    assert doctor_signature_status(sig(confidence=0.98)) == "not found"
    assert doctor_signature_status({}) == "not found"
