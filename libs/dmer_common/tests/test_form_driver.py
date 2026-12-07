"""The driver's details as read from the form, for Mercury's notes."""

import json

import pytest
from dmer_common.db.driver_lookup import (
    DRIVER_AMBIGUOUS,
    DRIVER_NOT_FOUND,
    LICENCE_CHECK_REASONS,
    LICENCE_LOOKUP,
    LICENCE_MISMATCH,
    LICENCE_NOT_VERIFIED,
    LICENCE_UNREADABLE,
    MANUAL_REVIEW_REASONS,
    MERCURY_SUPPLIED,
    licence_check_comment,
    lookup_failure_note,
    unidentified_driver_comment,
)
from dmer_common.form_driver import (
    FORM_LICENCE_DIFFERS,
    FORM_NAME_MISSING,
    FORM_SURNAME_DIFFERS,
    FORM_UNREADABLE,
    FormDriver,
    fill_names_from_form,
    form_driver_from_combined,
    form_driver_note,
    missing_driver_details_message,
    names_complete,
    read_form_driver,
)

COMBINED = {
    "document_id": "doc-1",
    "fields": {
        "dl_number": "123 4567",
        "first_name": "  Jo  Ann ",
        "last_name": "Doe",
        "exam_date": "2026-01-01",
    },
}


class _Blob:
    def __init__(self, content=None, error=None):
        self.content = content
        self.error = error
        self.urls = []

    def blob_url(self, container, path):
        return f"https://data.blob/{container}/{path}"

    def download_if_exists(self, url):
        self.urls.append(url)
        if self.error:
            raise self.error
        return self.content


def test_the_details_come_from_combined_json_fields():
    details = form_driver_from_combined(json.dumps(COMBINED).encode())
    assert details == FormDriver(
        licence="123 4567", first_name="Jo Ann", last_name="Doe"
    )


@pytest.mark.parametrize(
    "content",
    [{}, {"fields": None}, {"fields": {}}, {"fields": {"first_name": "  "}}, []],
)
def test_missing_or_empty_fields_give_no_details(content):
    assert form_driver_from_combined(content) == FormDriver()


def test_the_note_names_every_part_the_form_gave():
    note = form_driver_note(
        FormDriver(licence="123 4567", first_name="Jo", last_name="Doe")
    )
    # a valid BC licence in its canonical form, as the pipeline looked it up
    assert note == (
        "Driver details as read from the DMER form: "
        "licence 01234567, first name Jo, surname Doe."
    )


def test_a_licence_that_isnt_a_bc_number_is_shown_as_read():
    note = form_driver_note(FormDriver(licence="AB12", last_name="Doe"))
    assert (
        note == "Driver details as read from the DMER form: licence AB12, surname Doe."
    )


@pytest.mark.parametrize("details", [None, FormDriver()])
def test_no_details_no_note(details):
    assert form_driver_note(details) == ""


def test_a_long_misread_is_cut_short():
    details = form_driver_from_combined({"fields": {"last_name": "x" * 500}})
    assert len(details.last_name) == 100


def test_read_form_driver_reads_the_documents_combined_json():
    blob = _Blob(json.dumps(COMBINED).encode())
    assert read_form_driver(blob, "doc-1").last_name == "Doe"
    assert blob.urls == ["https://data.blob/extracted-dmer/doc-1/combined.json"]


@pytest.mark.parametrize(
    "blob",
    [_Blob(None), _Blob(b"not json"), _Blob(error=RuntimeError("storage down"))],
    ids=["missing", "not-json", "unreadable"],
)
def test_read_form_driver_is_best_effort(blob):
    assert read_form_driver(blob, "doc-1") == FormDriver()


def test_read_form_driver_never_logs_the_details(caplog):
    caplog.set_level("DEBUG")
    read_form_driver(_Blob(json.dumps(COMBINED).encode()), "doc-1")
    read_form_driver(_Blob(error=RuntimeError("Doe")), "doc-1")
    assert "Doe" not in caplog.text and "4567" not in caplog.text


def test_the_driver_lookup_comment_names_the_forms_licence_searched_and_details():
    comment = unidentified_driver_comment(
        DRIVER_NOT_FOUND,
        "01234567",
        FormDriver(licence="1234567", first_name="Jo", last_name="Doe"),
        looked_up_licence="01234567",
        looked_up_by=LICENCE_LOOKUP,
    )
    assert comment == (
        "Unable to AI process due to error. The driver's file could not be found "
        "or mapped in Mercury. Mercury's driver lookup found no driver for licence "
        "01234567, the licence read from the DMER form. "
        "Driver details as read from the DMER form: "
        "licence 01234567, first name Jo, surname Doe."
    )


def test_a_licence_mismatch_comment_names_both_licences_and_the_forms_names():
    comment = licence_check_comment(
        LICENCE_MISMATCH,
        mercury_licence="00000014",
        form_licence="01000003",
        form_driver=FormDriver(licence="1000003", first_name="Jo", last_name="Doe"),
    )
    # The form's licence is in the sentence, so the details give the names only.
    assert comment == (
        "Unable to AI process due to error. The licence number on the DMER form "
        "(01000003) does not match the licence of the driver this DMER is linked "
        "to in Mercury (00000014). "
        "Driver details as read from the DMER form: first name Jo, surname Doe."
    )


def test_an_unreadable_form_licence_comment_names_mercurys_licence():
    comment = licence_check_comment(
        LICENCE_NOT_VERIFIED,
        mercury_licence="00000014",
        form_licence=None,
        form_driver=FormDriver(first_name="Jo"),
    )
    assert comment == (
        "Unable to AI process due to error. The licence number on the DMER form "
        "could not be read, so it could not be checked against the licence of the "
        "driver this DMER is linked to in Mercury (00000014). "
        "Driver details as read from the DMER form: first name Jo."
    )


@pytest.mark.parametrize("form_driver", [None, FormDriver()])
def test_a_licence_check_comment_without_the_forms_names_ends_after_the_licences(
    form_driver,
):
    comment = licence_check_comment(
        LICENCE_MISMATCH,
        mercury_licence="00000014",
        form_licence="01000003",
        form_driver=form_driver,
    )
    assert comment.endswith("linked to in Mercury (00000014).")


def test_licence_check_reasons_are_stored_without_a_licence_and_are_known():
    assert set(LICENCE_CHECK_REASONS) == {LICENCE_MISMATCH, LICENCE_NOT_VERIFIED}
    assert not set(LICENCE_CHECK_REASONS) & set(MANUAL_REVIEW_REASONS)
    for message in LICENCE_CHECK_REASONS.values():
        assert not any(ch.isdigit() for ch in message)
    with pytest.raises(ValueError):
        licence_check_comment(DRIVER_NOT_FOUND, mercury_licence="1", form_licence="2")


def test_the_driver_lookup_comment_names_mercurys_licence_and_a_different_form():
    comment = unidentified_driver_comment(
        DRIVER_NOT_FOUND,
        "01234567",
        FormDriver(licence="1234567", first_name="Jo", last_name="Doe"),
        looked_up_licence="00000014",
        looked_up_by=MERCURY_SUPPLIED,
    )
    assert comment == (
        "Unable to AI process due to error. The driver's file could not be found "
        "or mapped in Mercury. Mercury's driver lookup found no driver for licence "
        "00000014, the licence of the driver this DMER is linked to in Mercury. "
        "The DMER form shows a different licence. "
        "Driver details as read from the DMER form: "
        "licence 01234567, first name Jo, surname Doe."
    )


@pytest.mark.parametrize("licence_read", ["00000014", None])
def test_mercurys_licence_without_a_different_form_licence_says_nothing_more(
    licence_read,
):
    note = lookup_failure_note(
        DRIVER_AMBIGUOUS,
        looked_up_licence="00000014",
        looked_up_by=MERCURY_SUPPLIED,
        licence_read=licence_read,
    )
    assert note == (
        "Mercury's driver lookup found more than one driver for licence 00000014, "
        "the licence of the driver this DMER is linked to in Mercury."
    )


@pytest.mark.parametrize(
    "reason,licence,source",
    [
        (LICENCE_UNREADABLE, None, None),
        (DRIVER_NOT_FOUND, None, LICENCE_LOOKUP),
        (DRIVER_NOT_FOUND, "01234567", None),
    ],
)
def test_without_the_licence_searched_the_note_is_the_stored_reason(
    reason, licence, source
):
    note = lookup_failure_note(reason, looked_up_licence=licence, looked_up_by=source)
    assert note == MANUAL_REVIEW_REASONS[reason]


def test_the_stored_reasons_carry_no_licence():
    for text in MANUAL_REVIEW_REASONS.values():
        assert not any(ch.isdigit() for ch in text)


def test_without_the_form_the_driver_lookup_comment_keeps_the_licence_read():
    comment = unidentified_driver_comment(DRIVER_NOT_FOUND, "01234567")
    assert comment.endswith(
        "Driver details as read from the DMER form: licence 01234567."
    )


def test_without_any_details_the_driver_lookup_comment_has_the_reason_only():
    comment = unidentified_driver_comment(DRIVER_NOT_FOUND, None)
    assert comment.endswith(MANUAL_REVIEW_REASONS[DRIVER_NOT_FOUND])


def test_trailing_punctuation_is_dropped_from_the_forms_values():
    # A surname read as "Doe." ended the note "surname Doe..".
    details = form_driver_from_combined(
        {"fields": {"first_name": "Jo,", "last_name": "Doe."}}
    )
    assert details == FormDriver(first_name="Jo", last_name="Doe")
    assert form_driver_note(FormDriver(last_name="Doe.")) == (
        "Driver details as read from the DMER form: surname Doe."
    )


# A MAP_DRIVER payload: the driver matched from the form's licence, as
# Mercury holds it.
MAP_DRIVER = {
    "document_guid": "g-1",
    "licence_number": "01234567",
    "first_name": None,
    "last_name": "Doe",
}


def test_both_names_are_taken_from_the_form_when_mercury_lacks_the_first_name():
    fill = fill_names_from_form(
        MAP_DRIVER, FormDriver(licence="1234567", first_name="Jo", last_name="DOE")
    )
    assert fill.filled == ("first_name", "last_name") and fill.skipped is None
    # As a pair: Mercury's surname is replaced by the form's.
    assert fill.payload == {
        **MAP_DRIVER,
        "first_name": "Jo",
        "last_name": "DOE",
        "names_from_form": ["first_name", "last_name"],
    }
    assert names_complete(fill.payload)


@pytest.mark.parametrize(
    "mercury",
    [(None, None), ("Jo", None), (" ", "")],
    ids=["neither", "no-surname", "blank"],
)
def test_both_names_are_taken_whichever_name_mercury_lacks(mercury):
    first_name, last_name = mercury
    fill = fill_names_from_form(
        {**MAP_DRIVER, "first_name": first_name, "last_name": last_name},
        FormDriver(first_name="Jo", last_name="Doe"),  # no licence read: allowed
    )
    assert fill.filled == ("first_name", "last_name")
    assert (fill.payload["first_name"], fill.payload["last_name"]) == ("Jo", "Doe")


@pytest.mark.parametrize("surname", ["doe", "DOE", "Doé", "D'oe", " Doe "], ids=str)
def test_the_surnames_match_ignoring_case_accents_and_punctuation(surname):
    fill = fill_names_from_form(
        MAP_DRIVER, FormDriver(first_name="Jo", last_name=surname)
    )
    assert fill.filled == ("first_name", "last_name")


@pytest.mark.parametrize(
    "form,reason",
    [
        (FormDriver(first_name="Jo", last_name="Smith"), FORM_SURNAME_DIFFERS),
        (
            FormDriver(licence="7654321", first_name="Jo", last_name="Doe"),
            FORM_LICENCE_DIFFERS,
        ),
        (
            FormDriver(licence="unreadable", first_name="Jo", last_name="Doe"),
            FORM_LICENCE_DIFFERS,
        ),
        (FormDriver(licence="1234567"), FORM_NAME_MISSING),
        # Both names are needed from the form: one alone is not taken.
        (FormDriver(first_name="Jo"), FORM_NAME_MISSING),
        (FormDriver(last_name="Doe"), FORM_NAME_MISSING),
        (
            FormDriver(first_name="J0hn 5", last_name="Doe"),
            FORM_NAME_MISSING,
        ),  # misread
        (FormDriver(first_name="...", last_name="Doe"), FORM_NAME_MISSING),
    ],
)
def test_nothing_is_taken_from_a_form_that_disagrees_or_lacks_a_name(form, reason):
    fill = fill_names_from_form(MAP_DRIVER, form)
    assert fill.payload == MAP_DRIVER
    assert (fill.filled, fill.skipped) == ((), reason)


def test_nothing_changes_when_mercury_has_both_names():
    complete = {**MAP_DRIVER, "first_name": "Joanne"}
    fill = fill_names_from_form(complete, FormDriver(first_name="Jo", last_name="Doe"))
    assert fill.payload == complete and fill.filled == () and fill.skipped is None


@pytest.mark.parametrize(
    "reason,ending",
    [
        (
            FORM_SURNAME_DIFFERS,
            (
                "the names on the DMER form were not used because the surname on "
                "the form differs from Mercury's driver record"
            ),
        ),
        (
            FORM_LICENCE_DIFFERS,
            (
                "the names on the DMER form were not used because the licence on "
                "the form differs from the driver's"
            ),
        ),
        (
            FORM_NAME_MISSING,
            "the DMER form does not show both a first name and a surname",
        ),
        (FORM_UNREADABLE, "the names on the DMER form could not be read"),
    ],
)
def test_the_link_failure_message_says_why_the_forms_names_were_not_used(
    reason, ending
):
    message = missing_driver_details_message(
        {**MAP_DRIVER, "names_not_from_form": reason}
    )
    assert message == f"Mercury's driver record has no first name; {ending}"
    assert "Doe" not in message and "01234567" not in message  # no PII


def test_the_link_failure_message_names_every_missing_detail():
    assert (
        missing_driver_details_message(
            {"licence_number": "01234567", "first_name": "", "last_name": None}
        )
        == "Mercury's driver record has no first name and no surname"
    )
