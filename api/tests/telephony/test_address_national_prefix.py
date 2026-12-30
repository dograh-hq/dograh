"""National numbers whose first digits equal their country's dial code."""

import pytest

from api.utils.telephony_address import normalize_telephony_address


@pytest.mark.parametrize(
    ("raw", "country", "expected"),
    [
        ("9123456780", "IN", "+919123456780"),
        ("91234 56780", "IN", "+919123456780"),
        ("47123456", "NO", "+4747123456"),
        ("45123456", "DK", "+4545123456"),
        ("412345678", "CH", "+41412345678"),
        ("32123456", "BE", "+3232123456"),
        ("331234567", "FR", "+33331234567"),
        ("313123456", "NL", "+31313123456"),
        ("46123456", "SE", "+4646123456"),
        ("5532221234", "BR", "+555532221234"),
        ("55991234567", "BR", "+5555991234567"),
        ("3921234567", "IT", "+393921234567"),
    ],
)
def test_national_number_starting_with_its_dial_code_gets_the_prefix(
    raw, country, expected
):
    assert normalize_telephony_address(raw, country).canonical == expected


@pytest.mark.parametrize(
    "raw", ["9123456780", "09123456780", "919123456780", "+919123456780"]
)
def test_every_spelling_of_one_number_has_one_canonical_form(raw):
    assert normalize_telephony_address(raw, "IN").canonical == "+919123456780"


@pytest.mark.parametrize(
    ("raw", "country", "expected"),
    [
        ("9876543210", "IN", "+919876543210"),
        ("919876543210", "IN", "+919876543210"),
        ("4155552671", "US", "+14155552671"),
        ("14155552671", "US", "+14155552671"),
        ("4747123456", "NO", "+4747123456"),
        # German lengths vary, so the digits stay ambiguous.
        ("4930123456", "DE", "+4930123456"),
        # Could be an Italian landline that already has its country code.
        ("3906123456", "IT", "+3906123456"),
        # "+" says the country code is already there.
        ("+9123456780", "IN", "+9123456780"),
    ],
)
def test_other_numbers_are_unchanged(raw, country, expected):
    assert normalize_telephony_address(raw, country).canonical == expected
