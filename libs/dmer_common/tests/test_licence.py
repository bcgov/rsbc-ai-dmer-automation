"""Unit tests for BC driver's licence normalization (7 or 8 digits, canonical 8)."""

from __future__ import annotations

import pytest
from dmer_common.licence import is_placeholder_licence, normalize_licence


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("01234567", "01234567"),  # 8-digit (issued since July 2023)
        ("1234567", "01234567"),  # 7-digit (older) -> zero-padded
        ("12345678", "12345678"),
        ("0123 4567", "01234567"),  # OCR/keyed separators stripped
        (" 0123-4567 ", "01234567"),
        ("123.4567", "01234567"),
    ],
)
def test_valid_licences_normalize_to_8_digits(raw, expected):
    assert normalize_licence(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # The three shapes seen in PROD extraction (made-up digits here).
        ("DL#:01234567", "01234567"),  # the form's printed label read with it
        (":01234567", "01234567"),
        ("01234567:", "01234567"),
        ("#01234567", "01234567"),
        (" :# 01234567 #: ", "01234567"),
        # Other spellings of the label.
        ("DL 1234567", "01234567"),
        ("DL: 01234567", "01234567"),
        ("dl#01234567", "01234567"),
        ("DL # 01234567", "01234567"),
        ("DL No. 01234567", "01234567"),
        ("DL No.01234567", "01234567"),
        ("DL Number: 01234567", "01234567"),
        ("  DL#: 0123-4567 ", "01234567"),
    ],
)
def test_label_and_punctuation_around_a_licence_are_stripped(raw, expected):
    assert normalize_licence(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "DL01234567",  # label run into the digits: not stripped
        "DL#:O1234567",  # label stripped, but O is still not coerced to 0
        "DL#:",  # label only
        "DL#:123456",  # too short once the label is gone
        "DL#:00000000",  # still the placeholder
        "01234567 DL",  # label only stripped at the start
        "BCDL#:01234567",  # other letters before the label
        "Licence 01234567",  # only the DL label is recognized
        "DL#:01234567 x",
        "DL#:0123*4567",  # other symbols still invalid
        "DL#:0123#4567",  # ':' / '#' only stripped around the number
        "0123:4567",
        ":0123:4567",
    ],
)
def test_label_stripping_never_guesses(raw):
    assert normalize_licence(raw) is None


def test_extraction_and_mercury_forms_match():
    # GIVEN the page read with its label, and Mercury's plain value
    # THEN both normalize to the same canonical licence
    assert normalize_licence("DL#:01234567") == normalize_licence("01234567")


def test_seven_and_padded_eight_are_the_same_driver():
    # GIVEN an older 7-digit number and its backend zero-padded form
    # THEN both normalize to the same canonical value
    assert normalize_licence("1234567") == normalize_licence("01234567")


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        "123456",  # too short
        "123456789",  # too long
        "O1234567",  # letter O is not coerced to 0
        "0123456l",  # letter l is not coerced to 1
        "DL01234567",
        "0123#4567",  # '#' between digits: may be a misread digit
        "0123*4567",  # unexpected symbol
        "00000000",  # Mercury's placeholder for an unmapped DMER
        "0000-0000",
        "0000000",  # 7 digits, canonical 00000000 -- the placeholder
        "0000000000",  # too long
    ],
)
def test_invalid_licences_are_rejected(raw):
    assert normalize_licence(raw) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("00000000", True),
        (" 0000-0000 ", True),
        ("DL#:00000000", True),  # labelled, as normalize_licence reads it
        ("0000000000", False),  # only 00000000 is the placeholder
        ("0000000", False),
        ("01234567", False),
        ("10000000", False),
        ("", False),
        (None, False),
    ],
)
def test_placeholder_licence_is_all_zeros(raw, expected):
    assert is_placeholder_licence(raw) is expected
