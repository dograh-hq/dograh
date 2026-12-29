import pytest

from api.utils.telephony_address import normalize_telephony_address


@pytest.mark.parametrize(
    ("raw", "country_hint", "expected"),
    [
        ("00919262175513", "IN", "+919262175513"),
        ("+00919262175513", "IN", "+919262175513"),
        ("00 91 92621-75513", "IN", "+919262175513"),
        ("00442079460958", "IN", "+442079460958"),
        ("+14155550100", "IN", "+14155550100"),
        ("+44 20 7946 0958", "US", "+442079460958"),
        ("00919262175513", None, "+919262175513"),
    ],
)
def test_country_hint_is_not_added_to_an_international_number(
    raw, country_hint, expected
):
    assert normalize_telephony_address(raw, country_hint).canonical == expected


@pytest.mark.parametrize(
    ("raw", "country_hint", "expected"),
    [
        ("09262175513", "IN", "+919262175513"),
        ("080 4307 1383", "IN", "+918043071383"),
        ("8043071383", "IN", "+918043071383"),
        ("919262175513", "IN", "+919262175513"),
        ("+919262175513", "IN", "+919262175513"),
        # A national number behind a stray "+" still needs the hint.
        ("+08043071383", "IN", "+918043071383"),
        ("+14155550100", None, "+14155550100"),
    ],
)
def test_national_and_matching_numbers_keep_their_canonical_form(
    raw, country_hint, expected
):
    assert normalize_telephony_address(raw, country_hint).canonical == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("00919262175513", "IN"),
        ("09262175513", "IN"),
        ("+14155550100", None),
        ("00442079460958", None),
    ],
)
def test_hinted_country_is_reported_only_for_its_own_numbers(raw, expected):
    assert normalize_telephony_address(raw, "IN").country_code == expected


@pytest.mark.parametrize("raw", ["1001", "001001"])
def test_short_extensions_are_left_alone(raw):
    address = normalize_telephony_address(raw, "IN")
    assert (address.canonical, address.address_type) == (raw, "sip_extension")
