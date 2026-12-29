"""Проверки перевода TON <-> нанотоны строго без float (задача 4).

Человек пишет «до=10.5», фильтры принимают целые нанотоны. Проверяем и точную
арифметику на больших значениях, и отказ от мусора («abc», «1e3», минусы).
"""

import pytest

from bot.services.errors import SearchCommandError
from bot.services.ton_units import format_ton, ton_to_nanotons


class TestTonToNanotons:
    def test_whole_number(self):
        assert ton_to_nanotons("10") == 10_000_000_000

    def test_decimal_dot(self):
        assert ton_to_nanotons("10.5") == 10_500_000_000

    def test_decimal_comma(self):
        assert ton_to_nanotons("10,5") == 10_500_000_000

    def test_one_nano(self):
        assert ton_to_nanotons("0.000000001") == 1

    def test_whole_plus_one_nano(self):
        assert ton_to_nanotons("10.000000001") == 10_000_000_001

    def test_single_ton(self):
        assert ton_to_nanotons("1") == 1_000_000_000

    def test_zero(self):
        assert ton_to_nanotons("0") == 0

    def test_spaces_trimmed(self):
        assert ton_to_nanotons("  7  ") == 7_000_000_000

    def test_leading_zeros(self):
        assert ton_to_nanotons("007") == 7_000_000_000

    def test_trailing_zeros_in_fraction(self):
        assert ton_to_nanotons("2.50") == 2_500_000_000

    def test_big_value_exact_without_float(self):
        # 9_999_999_999.999999999 TON = 9_999_999_999_999_999_999 нанотонов:
        # float такую точность потерял бы, целочисленный разбор — нет.
        assert ton_to_nanotons("9999999999.999999999") == 9_999_999_999_999_999_999

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "   ",
            "abc",
            "12abc",
            "-1",
            "1e3",
            "1.2345678901",  # 10 знаков дробной части — нанотонов не существует
            "10 TON",
            "10.5.1",
            "+1",
            "1_000",
            "0x10",
            "Infinity",
            "NaN",
            "1,",
            "1.",
            ".5",
        ],
    )
    def test_rejects_junk(self, bad):
        with pytest.raises(SearchCommandError):
            ton_to_nanotons(bad)

    def test_error_message_mentions_example(self):
        with pytest.raises(SearchCommandError) as exc_info:
            ton_to_nanotons("abc")
        assert "до=10" in str(exc_info.value)


class TestFormatTon:
    def test_strips_trailing_zeros(self):
        assert format_ton(10_500_000_000) == "10.5"

    def test_live_price_from_task_two(self):
        # Живая цена из задачи 2: 7650000000 нанотонов = 7.65 TON.
        assert format_ton(7_650_000_000) == "7.65"

    def test_keeps_inner_zeros(self):
        assert format_ton(8_139_600_000) == "8.1396"

    def test_one_nano(self):
        assert format_ton(1) == "0.000000001"

    def test_whole_number_without_dot(self):
        assert format_ton(10_000_000_000) == "10"

    def test_zero(self):
        assert format_ton(0) == "0"

    def test_nine_digits_fraction(self):
        assert format_ton(12_345_678_901) == "12.345678901"

    def test_negative_rejected(self):
        with pytest.raises(ValueError):
            format_ton(-1)
