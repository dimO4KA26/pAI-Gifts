"""Проверки разбора /search (задача 4): все параметры, пробелы, ошибки, «до=10.5»."""

import pytest

from bot.services.errors import SearchCommandError
from bot.services.search_parsing import parse_search_command


class TestFullCommand:
    def test_all_parameters(self):
        parsed = parse_search_command(
            "Xmas Stocking; модель=Snow; фон=Red; символ=Star; номер=123; "
            "до=10; маркет=MRKT"
        )
        assert parsed.collection == "Xmas Stocking"
        assert parsed.model == "Snow"
        assert parsed.backdrop == "Red"
        assert parsed.symbol == "Star"
        assert parsed.number == 123
        assert parsed.markets == ("MRKT",)
        assert parsed.price_max_nano == 10_000_000_000
        # «до» без «от»: нижняя граница ровно 0 (целое, без float).
        assert parsed.price_min_nano == 0

    def test_decimal_max_price(self):
        parsed = parse_search_command("Xmas Stocking; до=10.5")
        assert parsed.price_max_nano == 10_500_000_000
        assert parsed.price_min_nano == 0

    def test_extra_spaces_everywhere(self):
        parsed = parse_search_command(
            "   Xmas   Stocking  ;   модель  =  Snow  ;   до = 10.5  ;  "
        )
        assert parsed.collection == "Xmas Stocking"
        assert parsed.model == "Snow"
        assert parsed.price_max_nano == 10_500_000_000

    def test_keys_case_insensitive(self):
        parsed = parse_search_command("Lol Pop; Модель=Snow; ФОН=Red; ДО=10")
        assert parsed.model == "Snow"
        assert parsed.backdrop == "Red"
        assert parsed.price_max_nano == 10_000_000_000

    def test_english_aliases(self):
        parsed = parse_search_command(
            "Lol Pop; model=Snow; backdrop=Red; symbol=Star; number=7; "
            "max=10; min=1; market=MRKT"
        )
        assert parsed.model == "Snow"
        assert parsed.backdrop == "Red"
        assert parsed.symbol == "Star"
        assert parsed.number == 7
        assert parsed.price_max_nano == 10_000_000_000
        assert parsed.price_min_nano == 1_000_000_000

    def test_both_bounds_from_and_to(self):
        parsed = parse_search_command("Lol Pop; от=1.5; до=10")
        assert parsed.price_min_nano == 1_500_000_000
        assert parsed.price_max_nano == 10_000_000_000

    def test_only_collection(self):
        parsed = parse_search_command("Xmas Stocking")
        assert parsed.collection == "Xmas Stocking"
        assert parsed.model is None
        assert parsed.number is None
        assert parsed.markets == ()
        assert parsed.price_min_nano is None
        assert parsed.price_max_nano is None

    def test_several_markets(self):
        parsed = parse_search_command("Lol Pop; маркет=MRKT, TONNEL")
        assert parsed.markets == ("MRKT", "TONNEL")

    def test_empty_parts_between_semicolons_ignored(self):
        parsed = parse_search_command("Lol Pop;;  ; модель=Snow;;")
        assert parsed.model == "Snow"

    def test_duplicate_key_last_wins(self):
        parsed = parse_search_command("Lol Pop; до=1; до=2")
        assert parsed.price_max_nano == 2_000_000_000


class TestErrors:
    def test_missing_collection(self):
        with pytest.raises(SearchCommandError):
            parse_search_command("")

    def test_missing_collection_only_slash_args(self):
        with pytest.raises(SearchCommandError):
            parse_search_command("   ")

    def test_collection_cannot_be_empty_part(self):
        with pytest.raises(SearchCommandError):
            parse_search_command("; модель=Snow")

    def test_part_without_equals(self):
        with pytest.raises(SearchCommandError) as exc_info:
            parse_search_command("Lol Pop; просто текст")
        assert "ключ=значение" in str(exc_info.value)

    def test_unknown_key(self):
        with pytest.raises(SearchCommandError) as exc_info:
            parse_search_command("Lol Pop; цвет=Red")
        message = str(exc_info.value)
        assert "цвет" in message
        assert "модель" in message  # список разрешённых ключей в подсказке

    def test_empty_value(self):
        with pytest.raises(SearchCommandError):
            parse_search_command("Lol Pop; модель=")

    def test_number_not_a_number(self):
        with pytest.raises(SearchCommandError):
            parse_search_command("Lol Pop; номер=12abc")

    def test_number_negative(self):
        with pytest.raises(SearchCommandError):
            parse_search_command("Lol Pop; номер=-5")

    def test_number_float(self):
        with pytest.raises(SearchCommandError):
            parse_search_command("Lol Pop; номер=1.5")

    def test_price_junk(self):
        with pytest.raises(SearchCommandError):
            parse_search_command("Lol Pop; до=abc")

    def test_price_negative(self):
        with pytest.raises(SearchCommandError):
            parse_search_command("Lol Pop; до=-1")

    def test_min_without_max(self):
        with pytest.raises(SearchCommandError) as exc_info:
            parse_search_command("Lol Pop; от=1")
        assert "до" in str(exc_info.value)

    def test_min_greater_than_max(self):
        with pytest.raises(SearchCommandError):
            parse_search_command("Lol Pop; от=5; до=1")

    def test_equal_bounds_allowed(self):
        parsed = parse_search_command("Lol Pop; от=5; до=5")
        assert parsed.price_min_nano == 5_000_000_000
        assert parsed.price_max_nano == 5_000_000_000

    def test_zero_max_allowed(self):
        parsed = parse_search_command("Lol Pop; до=0")
        assert parsed.price_min_nano == 0
        assert parsed.price_max_nano == 0


class TestMarketsNotes:
    def test_known_market_no_notes(self):
        parsed = parse_search_command("Lol Pop; маркет=MRKT")
        assert parsed.notes == ()

    def test_unknown_market_note(self):
        parsed = parse_search_command("Lol Pop; маркет=MRKTT")
        assert parsed.markets == ("MRKTT",)
        assert len(parsed.notes) == 1
        assert "MRKT" in parsed.notes[0]  # в примечании — известный список

    def test_market_case_insensitive_check(self):
        parsed = parse_search_command("Lol Pop; маркет=mrkt")
        assert parsed.markets == ("mrkt",)
        assert parsed.notes == ()  # регистр маркета не делает его неизвестным
