"""Mercury's ``add_driver``: link the driver the AI matched to the DMER (I-11).

``POST {MERCURY_WRITE_API_BASE_URL}/dmers/{documentRecordId}/add_driver``::

    {"driverLicenceNumber": "...", "firstName": "...", "surname": "...",
     "dateOfBirth": "<ISO 8601, optional>", "comments": "<optional>",
     "dmerId": "<documentRecordId>"}

Mercury links the driver if it exists, otherwise creates one, and answers
with the driver's open case, if any::

    {"resultMessage": "...", "driverOpenCase": {"caseId", "caseTitle",
     "caseType", "dmerStatus"}}

or, on error, ``{"errorStatus": 1, "replyMessage": "...", "caseId": ""}``
(handled by the client for every write).

The pipeline only sends it for a driver that **Mercury already holds**: the
one Driver Lookup matched from the licence read on the page. When no driver
matches, the DMER goes to Intake instead and no driver is created. The names
are Mercury's; when its record lacks one, the Outbox Publisher takes both from
the form (:func:`dmer_common.form_driver.fill_names_from_form`) and the comment
says so. The licence and names are PII: they go to Mercury, never to logs.
"""

from __future__ import annotations

from typing import Any, Final

# Relative to MERCURY_WRITE_API_BASE_URL; {guid} is the DMER's
# documentRecordId (our document_guid), URL-quoted by the caller.
ADD_DRIVER_PATH: Final = "dmers/{guid}/add_driver"

# The note on the driver link: how the AI found the driver. No clinical
# content -- the outcome's reasoning goes with the outcome.
ADD_DRIVER_COMMENT: Final = (
    "Driver linked by the AI from the licence number read on the DMER."
)
_NAME_LABELS: Final = {"first_name": "first name", "last_name": "surname"}


def add_driver_comment(names_from_form: Any = None) -> str:
    """The ``add_driver`` comment; when Mercury's record of the driver lacked a
    name and it was taken from the form (``names_from_form``: payload keys),
    it says which."""
    labels = [_NAME_LABELS[k] for k in _NAME_LABELS if k in (names_from_form or ())]
    if not labels:
        return ADD_DRIVER_COMMENT
    verb = "was" if len(labels) == 1 else "were"
    return (
        f"{ADD_DRIVER_COMMENT} The driver's {' and '.join(labels)} {verb} taken "
        "from the DMER form, as Mercury's driver record did not have both."
    )


def add_driver_request(payload: dict[str, Any]) -> dict[str, Any]:
    """The ``add_driver`` body from a ``MAP_DRIVER`` outbox row's payload
    (``document_guid``, ``licence_number``, ``first_name``, ``last_name``;
    ``names_from_form`` when a name was taken from the form)."""
    return {
        "driverLicenceNumber": str(payload["licence_number"]),
        "firstName": str(payload["first_name"]),
        "surname": str(payload["last_name"]),
        "comments": add_driver_comment(payload.get("names_from_form")),
        "dmerId": str(payload["document_guid"]),
    }
