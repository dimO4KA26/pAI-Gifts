"""Проверки форматирования ответов (задача 4): unlock_date, пустой ответ,
обрезка под 4096 символов, цены целочисленным форматированием."""

from datetime import datetime, timezone

from bot.services.formatting import (
    SEARCH_LIMIT,
    format_models,
    format_search_result,
    parse_unlock_date,
    truncate_for_telegram,
)
from bot.sources.models import Attribute, CollectionAttributes, SearchResult
from fakes import NOW, make_lot


def make_result(lots, count=None):
    return SearchResult(items=lots, count=len(lots) if count is None else count)


class TestFormatSearchResult:
    def test_single_lot_full(self):
        text = format_search_result(
            make_result(
                [
                    make_lot(
                        collection="Xmas Stocking",
                        number=123,
                        price_nano=7_650_000_000,
                        model="Snow",
                        backdrop="Red",
                        symbol="Star",
                        marketplace="MRKT",
                    )
                ]
            ),
            now=NOW,
        )
        assert "Найдено лотов: 1" in text
        assert "1. Xmas Stocking #123 — 7.65 TON (MRKT)" in text
        assert "модель: Snow · фон: Red · символ: Star" in text

    def test_cache_and_listing_prices_note_required(self):
        text = format_search_result(make_result([make_lot()]), now=NOW)
        assert "кэша поиска" in text
        assert "ВЫСТАВЛЕНИЯ" in text
        assert "не продаж" in text

    def test_shows_limit_ten(self):
        assert "до 10 самых дешёвых" in format_search_result(
            make_result([make_lot()]), now=NOW
        )
        assert SEARCH_LIMIT == 10

    def test_unlock_in_future_marked(self):
        text = format_search_result(
            make_result(
                [make_lot(unlock_date="2030-03-01T00:00:00Z", number=5)]
            ),
            now=NOW,
        )
        assert "🔒" in text
        assert "2030-03-01 00:00 UTC" in text

    def test_unlock_in_past_not_marked(self):
        text = format_search_result(
            make_result([make_lot(unlock_date="2020-01-01T00:00:00Z")]),
            now=NOW,
        )
        assert "🔒" not in text

    def test_unlock_naive_treated_as_utc_future(self):
        text = format_search_result(
            make_result([make_lot(unlock_date="2030-03-01 00:00:00")]),
            now=NOW,
        )
        assert "🔒" in text

    def test_unlock_garbage_ignored(self):
        text = format_search_result(
            make_result([make_lot(unlock_date="not-a-date")]),
            now=NOW,
        )
        assert "🔒" not in text  # не выдумываем дату и не падаем

    def test_no_unlock_field(self):
        text = format_search_result(make_result([make_lot()]), now=NOW)
        assert "🔒" not in text
        assert "разблокируется" not in text

    def test_empty_result(self):
        text = format_search_result(make_result([], count=0), now=NOW)
        assert "Ничего не найдено" in text
        assert "кэш" in text  # честно: пусто и в кэше поиска

    def test_price_nano_precision(self):
        text = format_search_result(
            make_result([make_lot(price_nano=1, number=1)]), now=NOW
        )
        assert "0.000000001 TON" in text

    def test_missing_attributes_omitted(self):
        text = format_search_result(
            make_result([make_lot(model=None, backdrop=None, symbol=None)]),
            now=NOW,
        )
        assert "модель:" not in text
        assert "фон:" not in text
        assert "символ:" not in text

    def test_missing_number_omitted(self):
        text = format_search_result(make_result([make_lot(number=None)]), now=NOW)
        assert "#" not in text.split("\n")[2]  # строка лота без #номера


class TestTruncation:
    def test_short_untouched(self):
        assert truncate_for_telegram("привет") == "привет"

    def test_exactly_4096_untouched(self):
        text = "а" * 4096
        assert truncate_for_telegram(text) == text

    def test_long_cut_to_limit_with_suffix(self):
        text = "б" * 5000
        result = truncate_for_telegram(text)
        assert len(result) == 4096
        assert result.endswith("(ответ обрезан под лимит Telegram)")

    def test_many_lots_stay_within_limit(self):
        lots = [
            make_lot(
                collection="Очень Длинное Название Коллекции Подарков",
                number=index,
                model="Модель С Длинным Названием",
                backdrop="Фон С Длинным Названием",
                symbol="Символ С Длинным Названием",
                price_nano=1_000_000_000 + index,
                external_id=f"id-{index}",
            )
            for index in range(60)
        ]
        result = SearchResult(items=lots, count=60)
        text = format_search_result(result, now=NOW)
        assert len(text) <= 4096
        assert text.startswith("🔍")  # шапка с пометкой про кэш не отрезается

    def test_only_first_ten_lots_shown(self):
        lots = [make_lot(number=index, price_nano=index) for index in range(15)]
        text = format_search_result(SearchResult(items=lots, count=15), now=NOW)
        shown_numbers = [str(number) for number in range(15)]
        assert all(f"#{number}" in text for number in shown_numbers[:10])
        assert f"#{shown_numbers[10]}" not in text


class TestFormatModels:
    def test_models_list_with_rarity(self):
        attrs = CollectionAttributes(
            name="Xmas Stocking",
            models=[Attribute("Snow", 30), Attribute("Rain", 12)],
        )
        text = format_models(attrs)
        assert "Snow — редкость 30/1000" in text
        assert "Rain — редкость 12/1000" in text
        assert "Xmas Stocking" in text

    def test_model_without_rarity(self):
        attrs = CollectionAttributes(name="X", models=[Attribute("Snow")])
        text = format_models(attrs)
        assert "1. Snow" in text
        assert "редкость" not in text.split("\n")[1]

    def test_empty_models(self):
        text = format_models(CollectionAttributes(name="Xmas Stocking"))
        assert "нет моделей" in text
        assert "Xmas Stocking" in text


class TestParseUnlockDate:
    def test_iso_with_z(self):
        parsed = parse_unlock_date("2026-03-01T00:00:00Z")
        assert parsed is not None
        assert parsed.tzinfo is not None
        assert parsed.year == 2026

    def test_naive_becomes_utc(self):
        parsed = parse_unlock_date("2026-03-01 00:00:00")
        assert parsed is not None
        assert parsed.tzinfo == timezone.utc

    def test_garbage_is_none(self):
        assert parse_unlock_date("скоро") is None

    def test_empty_is_none(self):
        assert parse_unlock_date("") is None
        assert parse_unlock_date(None) is None

    def test_fixed_now_is_aware(self):
        assert NOW.tzinfo is not None
        assert NOW == datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
