"""Unit tests for custom-model top-level extraction (Req 4.1-4.4)."""

from __future__ import annotations

from di_processor.extraction.schemas import TopLevelExtraction
from di_processor.extraction.top_level import extract_top_level, map_di_fields
from dmer_common.doc_intelligence import DIResult


def test_map_di_fields_prefers_typed_values():
    fields = {
        "physician.name": {"valueString": "Dr X", "confidence": 0.98},
        "exam.date": {"valueDate": "2026-01-02", "confidence": 0.9},
        "raw.only": {"content": "scribble", "confidence": 0.4},
        "not.a.dict": "ignored",
    }
    mapped = map_di_fields(fields)
    assert mapped["physician.name"].value == "Dr X"
    assert mapped["physician.name"].confidence == 0.98
    assert mapped["exam.date"].value == "2026-01-02"
    assert mapped["raw.only"].value == "scribble"
    assert "not.a.dict" not in mapped


def test_map_di_fields_captures_checkbox_and_boolean():
    # GIVEN checkbox (selectionMark) and boolean fields from the custom model
    fields = {
        "vision.corrective_lenses": {
            "valueSelectionMark": "selected",
            "confidence": 0.99,
        },
        "vision.other_checkbox": {
            "valueSelectionMark": "unselected",
            "confidence": 0.99,
        },
        "has_concerns": {"valueBoolean": True, "confidence": 0.95},
        "no_concerns": {"valueBoolean": False, "confidence": 0.95},
    }
    mapped = map_di_fields(fields)
    # THEN both checkbox representations (selectionMark and boolean) are
    # captured and normalized to the same canonical "true"/"false" strings --
    # not dropped, and not left as DI's raw "selected"/"unselected" or
    # Python's capitalized str(bool) ("True"/"False"), which would otherwise
    # give normalization two different encodings for the same concept
    # depending on how a given field happened to be configured in DI.
    assert mapped["vision.corrective_lenses"].value == "true"
    assert mapped["vision.other_checkbox"].value == "false"
    assert mapped["has_concerns"].value == "true"
    assert mapped["no_concerns"].value == "false"


class _FakeClient:
    def __init__(self, result):
        self._result = result
        self.last_call = None

    def analyze(self, model_id, document, *, pages=None):
        self.last_call = (model_id, pages)
        return self._result


def test_extract_top_level_maps_first_document():
    result = DIResult(
        content="",
        documents=[
            {"fields": {"physician.name": {"valueString": "Dr Y", "confidence": 0.95}}}
        ],
    )
    client = _FakeClient(result)
    extraction = extract_top_level(client, "dmer-custom-v1", b"%PDF-fake")
    assert isinstance(extraction, TopLevelExtraction)
    assert extraction.fields["physician.name"].value == "Dr Y"
    # custom model invoked on page 1 with the configured model id
    assert client.last_call == ("dmer-custom-v1", "1")


def test_extract_top_level_no_documents_returns_empty():
    client = _FakeClient(DIResult(content="", documents=[]))
    extraction = extract_top_level(client, "dmer-custom-v1", b"%PDF-fake")
    assert extraction.fields == {}
    # no page layout -> cut-off undeterminable
    assert extraction.cutoff.is_cutoff is None


def test_extract_top_level_computes_cutoff_from_same_call():
    # GIVEN a custom-model result whose page has the header but no signature band
    def line(content, y):
        return {"content": content, "polygon": [0, y, 1, y, 1, y + 0.1, 0, y + 0.1]}

    result = DIResult(
        content="",
        pages=[
            {
                "height": 11.0,
                "lines": [
                    line("RoadSafetyBC", 0.4),
                    line("DRIVER'S MEDICAL EXAMINATION", 0.6),
                    line("E. RECOMMENDATION(S)", 10.0),
                ],
            }
        ],
        documents=[
            {
                "fields": {
                    "dl_number": {"valueString": "1", "confidence": 1},
                    "reason_for_examination_and_class_present": {
                        "valueString": "REASON FOR EXAMINATION AND CLASS"
                    },
                }
            }
        ],
    )
    client = _FakeClient(result)

    # WHEN extracting top-level fields
    extraction = extract_top_level(client, "dmer-custom-v1", b"%PDF-fake")

    # THEN the flags come from that call's layout (no second DI call)
    assert extraction.cutoff.has_header is True
    assert extraction.cutoff.has_signature is False
    assert extraction.cutoff.is_cutoff is True


def test_extract_top_level_keeps_document_confidence_and_located_count():
    # GIVEN the model's document confidence and two fields, one found
    result = DIResult(
        content="",
        documents=[
            {
                "confidence": 0.067,
                "fields": {
                    "form_version": {
                        "valueString": "MV 2402 (02/16)",
                        "content": "MV 2402 (02/16)",
                        "confidence": 0.959,
                    },
                    "doctor_signature": {"type": "signature", "confidence": None},
                },
            }
        ],
    )

    # WHEN extracting top-level fields
    extraction = extract_top_level(_FakeClient(result), "dmer-custom-v1", b"%PDF")

    # THEN both are kept (they go into top_level.json as evidence)
    assert extraction.document_confidence == 0.067
    assert extraction.located_field_count == 1
    assert extraction.model_dump(mode="json")["document_confidence"] == 0.067


def test_extract_top_level_without_documents_has_no_confidence():
    extraction = extract_top_level(
        _FakeClient(DIResult(content="", documents=[])), "dmer-custom-v1", b"%PDF"
    )
    assert extraction.document_confidence is None
    assert extraction.located_field_count == 0


def test_extract_top_level_records_the_doctor_signature():
    result = DIResult(
        content="",
        documents=[
            {
                "confidence": 0.999,
                "fields": {
                    "doctor_signature": {
                        "type": "signature",
                        "valueSignature": "signed",
                    }
                },
            }
        ],
    )
    extraction = extract_top_level(_FakeClient(result), "dmer-custom-v1", b"%PDF")
    assert extraction.doctor_signature == "signed"
    # the signature field's own value is kept as "signed" too
    assert extraction.fields["doctor_signature"].value == "signed"
