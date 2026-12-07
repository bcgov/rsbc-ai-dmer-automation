"""The driver's details as read from the DMER form, for the notes Mercury gets
when the pipeline can't find or link the driver.

Intake staff then see who the form is about without opening it: the licence,
first name and surname the form shows, read from the extraction's
``extracted-dmer/<document_id>/combined.json`` (``fields.dl_number``,
``fields.first_name``, ``fields.last_name``). Nothing new is stored: the
values are read when the note is written.

Used by:

- Driver Lookup's fallback (licence unreadable, driver not found, more than
  one driver) -- :func:`dmer_common.db.driver_lookup.unidentified_driver_comment`;
- the Outbox Publisher when ``add_driver`` fails for good -- the outcome's
  ``form_driver_note`` (:func:`dmer_common.mercury_client.ai_status.ai_status_request`);
- the Outbox Publisher before ``add_driver``, when Mercury's record of the
  driver matched from the form's licence has no first name or no surname:
  both names are taken from the form (:func:`fill_names_from_form`).

Read best effort: a missing or unreadable ``combined.json`` leaves the line
out of the note; it never stops the note being sent.

PII: the values go only to Mercury (the note, or ``add_driver``) and so into
the outbox row -- never into logs.
"""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass
from typing import Any, Final

from .licence import normalize_licence
from .storage.containers import extracted_dmer
from .storage.paths import combined_path
from .telemetry import get_logger

_log = get_logger(__name__)

FORM_DRIVER_NOTE_PREFIX: Final = "Driver details as read from the DMER form"
# combined.json field names (the custom model's).
LICENCE_FIELD: Final = "dl_number"
FIRST_NAME_FIELD: Final = "first_name"
LAST_NAME_FIELD: Final = "last_name"
# A misread can be a whole line of the form: keep the note readable.
_MAX_VALUE_LENGTH: Final = 100


@dataclass(frozen=True)
class FormDriver:
    """What the form says about the driver; None where it says nothing."""

    licence: str | None = None
    first_name: str | None = None
    last_name: str | None = None


def _clean(value: Any) -> str | None:
    """Whitespace collapsed, cut to a readable length, and trailing
    punctuation dropped (a form read as "Doe." would end the note "Doe..")."""
    if value is None:
        return None
    text = " ".join(str(value).split())[:_MAX_VALUE_LENGTH].strip().rstrip(".,;:")
    return text.strip() or None


def form_driver_from_combined(content: bytes | str | dict[str, Any]) -> FormDriver:
    """The driver's details from a ``combined.json`` (bytes, text or parsed).
    Raises ``ValueError`` when it isn't JSON."""
    data = (
        json.loads(content) if isinstance(content, (bytes, bytearray, str)) else content
    )
    fields = data.get("fields") if isinstance(data, dict) else None
    if not isinstance(fields, dict):
        return FormDriver()
    return FormDriver(
        licence=_clean(fields.get(LICENCE_FIELD)),
        first_name=_clean(fields.get(FIRST_NAME_FIELD)),
        last_name=_clean(fields.get(LAST_NAME_FIELD)),
    )


def read_form_driver(blob: Any, document_id: str) -> FormDriver:
    """The driver's details from the document's ``combined.json``, read with
    *blob* (a :class:`dmer_common.storage.BlobClient`). Best effort: an empty
    :class:`FormDriver` when the file is missing or can't be read."""
    try:
        content = blob.download_if_exists(
            blob.blob_url(extracted_dmer(), combined_path(document_id))
        )
        if content is None:
            _log.warning(
                "form driver details: combined.json not found",
                extra={"document_id": document_id},
            )
            return FormDriver()
        return form_driver_from_combined(content)
    except Exception as exc:  # noqa: BLE001 - the note goes without the details
        _log.warning(
            "form driver details: unable to read combined.json",
            extra={"document_id": document_id, "error": type(exc).__name__},
        )
        return FormDriver()


def form_driver_note(details: FormDriver | None) -> str:
    """ "Driver details as read from the DMER form: licence ‹licence›, first
    name ‹first name›, surname ‹surname›." -- only the parts the form gave;
    "" when it gave none. A valid BC licence is shown in its canonical
    8-digit form (as the pipeline looked it up), anything else as read."""
    if details is None:
        return ""
    licence = normalize_licence(details.licence) or _clean(details.licence)
    first_name, last_name = _clean(details.first_name), _clean(details.last_name)
    parts = [
        f"licence {licence}" if licence else "",
        f"first name {first_name}" if first_name else "",
        f"surname {last_name}" if last_name else "",
    ]
    parts = [p for p in parts if p]
    if not parts:
        return ""
    return f"{FORM_DRIVER_NOTE_PREFIX}: {', '.join(parts)}."


# MAP_DRIVER payload keys for the driver's names, and how a note names them.
NAME_KEYS: Final = ("first_name", "last_name")
NAME_LABELS: Final = {"first_name": "first name", "last_name": "surname"}
# Why no name was taken from the form (logged; no values).
FORM_LICENCE_DIFFERS: Final = "form_licence_differs"
FORM_SURNAME_DIFFERS: Final = "form_surname_differs"
FORM_NAME_MISSING: Final = "form_name_missing"  # no usable first name or surname
FORM_UNREADABLE: Final = "form_unreadable"  # combined.json missing or unreadable
# Why the form's names weren't used, as Intake reads it in the Mercury note.
_NOT_FROM_FORM_REASONS: Final = {
    FORM_SURNAME_DIFFERS: (
        "the names on the DMER form were not used because the surname on the "
        "form differs from Mercury's driver record"
    ),
    FORM_LICENCE_DIFFERS: (
        "the names on the DMER form were not used because the licence on the "
        "form differs from the driver's"
    ),
    FORM_NAME_MISSING: "the DMER form does not show both a first name and a surname",
    FORM_UNREADABLE: "the names on the DMER form could not be read",
}


def missing_driver_details_message(payload: dict[str, Any]) -> str:
    """Why ``add_driver`` couldn't be called, in words Intake can act on: what
    Mercury's driver record lacks and, when the form's names were not used
    (``names_not_from_form``), why. Goes into the Mercury note (as the driver
    link error); no names or licence in it."""
    missing = [
        label
        for key, label in (("licence_number", "licence"), *NAME_LABELS.items())
        if not str(payload.get(key) or "").strip()
    ]
    message = "Mercury's driver record has no " + " and no ".join(missing or ["name"])
    reason = _NOT_FROM_FORM_REASONS.get(str(payload.get("names_not_from_form") or ""))
    return f"{message}; {reason}" if reason else message


@dataclass(frozen=True)
class NameFill:
    """The ``MAP_DRIVER`` payload with the names taken from the form.

    *filled*: the payload keys whose value came from the form -- both names,
    or none (also listed in the payload as ``names_from_form``). *skipped*:
    why nothing was taken, when a name was missing (a code, never a value)."""

    payload: dict[str, Any]
    filled: tuple[str, ...] = ()
    skipped: str | None = None


def _name_key(value: str) -> str:
    """A name compared without case, accents, spaces or punctuation."""
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(c for c in decomposed if c.isalpha()).casefold()


def _usable_name(value: str | None) -> str | None:
    """*value* as a name: at least one letter and no digits (a misread field
    otherwise)."""
    name = _clean(value)
    if not name or any(c.isdigit() for c in name) or not _name_key(name):
        return None
    return name


def names_complete(payload: dict[str, Any]) -> bool:
    """The ``MAP_DRIVER`` payload has both names."""
    return all(str(payload.get(k) or "").strip() for k in NAME_KEYS)


def fill_names_from_form(payload: dict[str, Any], form: FormDriver) -> NameFill:
    """Take the driver's names from the form when Mercury's record lacks one.

    For ``MAP_DRIVER`` (``add_driver``) only: the driver was matched from the
    licence read on the form, and Mercury's record of it has no first name or
    no surname. Then **both** names are taken from the form, as a pair (a
    first name from the form never goes with Mercury's surname). When Mercury
    has both, nothing changes. Nothing is taken when the form shows a
    different licence, or a surname different from Mercury's (a misread, or
    another person), or lacks a usable first name or surname.
    """
    if names_complete(payload):
        return NameFill(payload)
    licence = normalize_licence(str(payload.get("licence_number") or ""))
    if form.licence and normalize_licence(form.licence) != licence:
        return NameFill(payload, skipped=FORM_LICENCE_DIFFERS)
    mercury_surname = str(payload.get("last_name") or "").strip()
    form_names = {
        "first_name": _usable_name(form.first_name),
        "last_name": _usable_name(form.last_name),
    }
    form_surname = form_names["last_name"]
    if (
        mercury_surname
        and form_surname
        and (_name_key(mercury_surname) != _name_key(form_surname))
    ):
        return NameFill(payload, skipped=FORM_SURNAME_DIFFERS)
    if not all(form_names.values()):
        return NameFill(payload, skipped=FORM_NAME_MISSING)
    return NameFill(
        {**payload, **form_names, "names_from_form": list(NAME_KEYS)}, NAME_KEYS
    )
