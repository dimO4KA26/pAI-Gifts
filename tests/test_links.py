"""Проверки построителя ссылок и кнопок (задача 6) — без Telegram и сети.

Чистая логика bot/services/links.py:slug для t.me/nft, валидация URL,
выбор кнопки для каждого из шести маркетов, отсутствие реферальных меток,
экранирование апострофов (Durov's Cap) и лимиты на кнопки.
"""

import pytest

from bot.services.links import (
    BUTTON_TEXT_MAX,
    MAX_BUTTONS_PER_MESSAGE,
    MARKETPLACE_URL_BUILDERS,
    Button,
    Reply,
    buttons_for_lots,
    collection_slug,
    is_valid_url,
    lot_button,
    telegram_gift_url,
)
from fakes import make_lot

MARKETPLACES = ["MRKT", "TONNEL", "GETGEMS", "PORTALS", "THERMOS", "THERMOS_ONCHAIN"]


# -- slug для t.me/nft ------------------------------------------------------------

class TestCollectionSlug:
    def test_durovs_cap_apostrophe_removed(self):
        # Реальная страница Telegram: https://t.me/nft/DurovsCap-3046
        assert collection_slug("Durov's Cap") == "DurovsCap"

    def test_spaces_removed(self):
        assert collection_slug("Pool Float") == "PoolFloat"
        assert collection_slug("Xmas Stocking") == "XmasStocking"

    def test_case_preserved(self):
        # Регистр букв сохраняется, как в реальных ссылках (PlushPepe).
        assert collection_slug("Plush Pepe") == "PlushPepe"

    def test_hyphen_removed_inferred(self):
        # По аналогии с Fragment («B-Day Candle» -> bdaycandle); для t.me/nft
        # удаление дефиса не проверено отдельно.
        assert collection_slug("B-Day Candle") == "BDayCandle"

    def test_non_latin_rejected(self):
        # Кириллица и не-ASCII символы: формат не подтверждён, не «чистим» насильно.
        assert collection_slug("Подарок") is None
        assert collection_slug("Café") is None

    def test_empty(self):
        assert collection_slug("") is None


# -- Ссылка на подарок в Telegram -------------------------------------------------

class TestTelegramGiftUrl:
    def test_builds_confirmed_url(self):
        assert (
            telegram_gift_url("Durov's Cap", 3046)
            == "https://t.me/nft/DurovsCap-3046"
        )

    def test_no_number_no_url(self):
        assert telegram_gift_url("Durov's Cap", None) is None

    def test_non_latin_no_url(self):
        assert telegram_gift_url("Подарок", 5) is None

    @pytest.mark.parametrize("number", [0, -1, -3046])
    def test_non_positive_number_no_url(self, number):
        # Задача 9: номера 0 и отрицательные ссылкой не становятся
        # (иначе получился бы адрес вида «...--1» или «...-0»).
        assert telegram_gift_url("Durov's Cap", number) is None

    @pytest.mark.parametrize("number", [True, False])
    def test_bool_number_no_url(self, number):
        # Задача 9: bool — подвид int в Python, но номером подарка не является.
        assert telegram_gift_url("Durov's Cap", number) is None

    def test_zero_and_bool_lots_have_no_button(self):
        # Следствие для кнопок: lot_button для таких лотов кнопки не строит.
        assert lot_button(make_lot(collection="Xmas Stocking", number=0)) is None
        assert lot_button(make_lot(collection="Xmas Stocking", number=True)) is None


# -- Валидация URL ----------------------------------------------------------------

class TestIsValidUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "https://t.me/nft/DurovsCap-3046",
            "https://example.com/a/b?x=1",
        ],
    )
    def test_valid_https(self, url):
        assert is_valid_url(url) is True

    @pytest.mark.parametrize(
        "url",
        [
            "http://example.com",  # не https
            "ftp://example.com",
            "https://exa mple.com",  # пробел
            "https://example.com/a\nb",  # управляющий символ
            "https://",  # нет хоста
            "",
            None,
            123,
        ],
    )
    def test_invalid(self, url):
        assert is_valid_url(url) is False


# -- Кнопка для каждого из шести маркетов (ни один формат не подтверждён) ---------

class TestLotButtonMarketplaces:
    @pytest.mark.parametrize("marketplace", MARKETPLACES)
    def test_unconfirmed_marketplace_falls_back_to_telegram(self, marketplace):
        # Формат площадки НЕ подтверждён -> не выдумываем «Открыть лот»,
        # а даём подтверждённую страницу подарка в Telegram.
        lot = make_lot(marketplace=marketplace, collection="Durov's Cap", number=3046)
        button = lot_button(lot)
        assert button is not None
        assert button.url == "https://t.me/nft/DurovsCap-3046"
        assert button.text.startswith("Посмотреть подарок")
        assert not button.text.startswith("Открыть лот")

    @pytest.mark.parametrize("marketplace", MARKETPLACES)
    def test_no_referral_tags(self, marketplace):
        lot = make_lot(marketplace=marketplace, collection="Xmas Stocking", number=7)
        button = lot_button(lot)
        assert button is not None
        url = button.url
        assert "ref" not in url
        assert "startapp" not in url
        assert "?" not in url
        assert "&" not in url

    def test_confirmed_marketplace_builds_open_lot(self, monkeypatch):
        # Подтверждённый формат (подменяем реестр в тесте): «Открыть лот».
        monkeypatch.setitem(
            MARKETPLACE_URL_BUILDERS, "FAKE", lambda lot: "https://example.com/lot/1"
        )
        lot = make_lot(marketplace="FAKE", collection="Xmas Stocking", number=5)
        button = lot_button(lot)
        assert button is not None
        assert button.url == "https://example.com/lot/1"
        assert button.text.startswith("Открыть лот")

    def test_confirmed_marketplace_invalid_url_falls_back(self, monkeypatch):
        # Подтверждённый формат, но ссылка невалидна (http) -> fallback на Telegram.
        monkeypatch.setitem(
            MARKETPLACE_URL_BUILDERS, "FAKE", lambda lot: "http://example.com/lot/1"
        )
        lot = make_lot(marketplace="FAKE", collection="Xmas Stocking", number=5)
        button = lot_button(lot)
        assert button is not None
        assert button.url.startswith("https://t.me/nft/")
        assert button.text.startswith("Посмотреть подарок")


# -- Отсутствие кнопки при отсутствии данных --------------------------------------

class TestNoButton:
    def test_no_number(self):
        lot = make_lot(marketplace="MRKT", collection="Xmas Stocking", number=None)
        assert lot_button(lot) is None

    def test_empty_collection(self):
        lot = make_lot(marketplace="MRKT", collection="", number=5)
        assert lot_button(lot) is None

    def test_non_latin_collection(self):
        lot = make_lot(marketplace="MRKT", collection="Подарок", number=5)
        assert lot_button(lot) is None


# -- Список кнопок: лимиты и пропуск ----------------------------------------------

class TestButtonsForLots:
    def test_caps_at_max_buttons(self):
        lots = [
            make_lot(collection="Xmas Stocking", number=i, marketplace="MRKT")
            for i in range(1, 30)
        ]
        assert len(buttons_for_lots(lots, max_buttons=3)) == 3
        assert len(buttons_for_lots(lots)) == MAX_BUTTONS_PER_MESSAGE

    def test_skips_lots_without_button(self):
        lots = [
            make_lot(collection="Xmas Stocking", number=None),  # без номера — нет кнопки
            make_lot(collection="Xmas Stocking", number=5),  # есть кнопка
        ]
        buttons = buttons_for_lots(lots)
        assert len(buttons) == 1
        assert buttons[0].url == "https://t.me/nft/XmasStocking-5"

    def test_button_text_truncated(self):
        long_collection = "Abcdefghij" * 20  # только латиница -> slug строится
        lot = make_lot(collection=long_collection, number=5, marketplace="MRKT")
        button = lot_button(lot)
        assert button is not None
        assert len(button.text) <= BUTTON_TEXT_MAX
        assert button.text.endswith("…")


# -- Простые данные ---------------------------------------------------------------

def test_reply_default_has_no_buttons():
    reply = Reply(text="hello")
    assert reply.buttons == ()


def test_button_is_simple_data():
    button = Button(text="t", url="https://example.com")
    assert button.text == "t"
    assert button.url == "https://example.com"
