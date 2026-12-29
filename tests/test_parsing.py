"""Тесты строгого разбора цен: только целые нанотоны (int), без float."""

from __future__ import annotations

import pytest

from bot.sources.exceptions import SourceParseError
from bot.sources.parsing import parse_nanotons_strict, parse_rarity_per_mille


class TestParseNanotonsStrict:
    def test_string_nanotons(self) -> None:
        # Живой пример из пробного запроса: цена приходит строкой.
        assert parse_nanotons_strict("7650000000") == 7_650_000_000

    def test_string_with_underscores(self) -> None:
        assert parse_nanotons_strict("7_650_000_000") == 7_650_000_000

    def test_int_passthrough(self) -> None:
        assert parse_nanotons_strict(8_139_600_000) == 8_139_600_000

    def test_zero(self) -> None:
        assert parse_nanotons_strict("0") == 0

    def test_result_is_int_not_float(self) -> None:
        value = parse_nanotons_strict("7650000000")
        assert type(value) is int

    def test_fraction_string_rejected(self) -> None:
        with pytest.raises(SourceParseError):
            parse_nanotons_strict("7.65")

    def test_float_rejected(self) -> None:
        with pytest.raises(SourceParseError):
            parse_nanotons_strict(7.65e9)

    def test_garbage_rejected(self) -> None:
        with pytest.raises(SourceParseError):
            parse_nanotons_strict("abc")

    def test_mixed_garbage_rejected(self) -> None:
        with pytest.raises(SourceParseError):
            parse_nanotons_strict("12abc")

    def test_empty_string_rejected(self) -> None:
        with pytest.raises(SourceParseError):
            parse_nanotons_strict("")

    def test_negative_string_rejected(self) -> None:
        with pytest.raises(SourceParseError):
            parse_nanotons_strict("-100")

    def test_negative_int_rejected(self) -> None:
        with pytest.raises(SourceParseError):
            parse_nanotons_strict(-100)

    def test_exponent_rejected(self) -> None:
        with pytest.raises(SourceParseError):
            parse_nanotons_strict("1e9")

    def test_none_rejected(self) -> None:
        with pytest.raises(SourceParseError):
            parse_nanotons_strict(None)

    def test_bool_rejected(self) -> None:
        with pytest.raises(SourceParseError):
            parse_nanotons_strict(True)

    def test_error_message_is_clear(self) -> None:
        with pytest.raises(SourceParseError, match="нанотон"):
            parse_nanotons_strict("7.65")


class TestParseRarityPerMille:
    def test_int(self) -> None:
        assert parse_rarity_per_mille(25) == 25

    def test_none(self) -> None:
        assert parse_rarity_per_mille(None) is None

    def test_whole_float(self) -> None:
        assert parse_rarity_per_mille(25.0) == 25

    def test_fraction_rejected(self) -> None:
        with pytest.raises(SourceParseError):
            parse_rarity_per_mille(25.5)

    def test_garbage_rejected(self) -> None:
        with pytest.raises(SourceParseError):
            parse_rarity_per_mille("abc")
