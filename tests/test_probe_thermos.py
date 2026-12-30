"""Строгие цены пробника Thermos: только целые нанотоны, без округления."""

import pytest

from scripts.probe_thermos import format_ton, parse_nanotons, price_ton_text


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0),
        (1, 1),
        (7_650_000_000, 7_650_000_000),
        ("0", 0),
        ("7650000000", 7_650_000_000),
        (" 42 ", 42),
    ],
)
def test_parse_integer_nanotons(value, expected):
    assert parse_nanotons(value) == expected


@pytest.mark.parametrize(
    "value",
    [None, True, False, -1, 1.0, 1.5, "", "-1", "1.0", "1e3", "12abc", "１２"],
)
def test_parse_rejects_floats_bools_negatives_and_garbage(value):
    assert parse_nanotons(value) is None


def test_format_uses_integer_arithmetic_not_float():
    assert format_ton(1) == "0.000000001"
    assert format_ton(7_650_000_000) == "7.650000000"
    assert format_ton(-1) == "-0.000000001"


def test_bad_price_is_not_rounded_into_a_price():
    text = price_ton_text({"price": 1.5})
    assert "не число" in text
    assert "1.5" in text
    assert "2 TON" not in text
