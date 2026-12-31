"""Тесты чистого скоринга находок: номера, редкость, цвета, floor (без сети)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from bot.services.gem_scoring import (
    classify_number,
    classify_rarity,
    color_distance,
    dominant_color_from_bytes,
    dominant_color_from_pixels,
    floor_discount_percent,
    format_discount_percent,
    is_dark_backdrop,
    is_dark_color,
    is_monochrome,
    is_neutral_backdrop,
    is_rare_backdrop,
    is_rare_model,
    number_categories,
    rgb_to_tuple,
    score_lot,
)
from bot.sources.models import Attribute, Lot
from tests.fakes import make_lot


def pack(r: int, g: int, b: int) -> int:
    return (r << 16) | (g << 8) | b


class TestClassifyNumber:
    @pytest.mark.parametrize(
        ("number", "expected"),
        [
            (1, "низкий номер"),
            (5, "низкий номер"),
            (100, "низкий номер"),
            (777, "особый номер"),
            (8888, "все цифры одинаковые"),
            (11111, "все цифры одинаковые"),
            (12321, "палиндром"),
            (1221, "палиндром"),
            (1234, "лесенка"),
            (4321, "лесенка"),
            (987, "лесенка"),
            (1000, "круглый номер"),
            (5000, "круглый номер"),
            (1212, "повторяющиеся пары"),
            (2525, "повторяющиеся пары"),
            (69, "особый номер"),
            (420, "особый номер"),
            (1337, "особый номер"),
        ],
    )
    def test_categories(self, number, expected):
        assert classify_number(number) == expected

    @pytest.mark.parametrize("number", [None, 0, -5, True, "777", 12.5])
    def test_not_a_number(self, number):
        assert classify_number(number) is None
        assert number_categories(number) == ()

    def test_ordinary_numbers_have_no_category(self):
        assert classify_number(123456) == "лесенка"  # 1-2-3-4-5-6 подряд
        assert classify_number(124568) is None
        assert classify_number(2024) is None
        assert classify_number(101) == "палиндром"

    def test_overlaps_are_all_listed(self):
        # #777 одновременно особый и «все одинаковые»; главная метка — особый.
        assert set(number_categories(777)) == {"особый номер", "все цифры одинаковые", "палиндром"}  # 777 читается одинаково в обе стороны
        # #1234 — лесенка, но не палиндром и не низкий.
        assert number_categories(1234) == ("лесенка",)
        # #1000 — круглый и в диапазоне проверки палиндрома нет.
        assert "круглый номер" in number_categories(1000)

    def test_round_requires_multiple_of_1000(self):
        assert classify_number(1100) is None
        assert classify_number(2000) == "круглый номер"


class TestClassifyRarity:
    def test_model_threshold_default_10(self):
        assert classify_rarity(10, kind="model") == "редкая модель"
        assert classify_rarity(1, kind="model") == "редкая модель"
        assert classify_rarity(11, kind="model") is None

    def test_backdrop_threshold_default_15(self):
        assert classify_rarity(15, kind="backdrop") == "редкий фон"
        assert classify_rarity(16, kind="backdrop") is None

    def test_zero_and_none_are_ignored(self):
        # В живом API 0 иногда значит «не заполнено» — редкостью не считаем.
        assert classify_rarity(0, kind="model") is None
        assert classify_rarity(0, kind="backdrop") is None
        assert classify_rarity(None, kind="model") is None
        assert is_rare_model(0) is False
        assert is_rare_model(None) is False
        assert is_rare_backdrop(0) is False

    def test_helpers_and_custom_threshold(self):
        assert is_rare_model(10) is True
        assert is_rare_model(11) is False
        assert is_rare_backdrop(15) is True
        assert is_rare_backdrop(20, threshold=25) is True
        assert classify_rarity(7, threshold=5) is None

    def test_invalid_inputs(self):
        assert classify_rarity(True) is None
        assert classify_rarity("5") is None
        assert classify_rarity(-3) is None
        with pytest.raises(ValueError):
            classify_rarity(5, kind="unknown")
        with pytest.raises(ValueError):
            classify_rarity(5, threshold=-1)


class TestBackdropColors:
    def test_rgb_to_tuple(self):
        assert rgb_to_tuple(0x102030) == (16, 32, 48)
        assert rgb_to_tuple((1, 2, 3)) == (1, 2, 3)
        assert rgb_to_tuple(None) is None
        assert rgb_to_tuple(0x1_000_000) is None
        assert rgb_to_tuple((256, 0, 0)) is None
        assert rgb_to_tuple(True) is None

    def test_dark_and_neutral_by_rgb_not_names(self):
        black = pack(0, 0, 0)
        gray_dark = pack(32, 32, 32)
        white = pack(255, 255, 255)
        navy = pack(0, 0, 128)
        bright_red = pack(255, 0, 0)

        dark_attr = Attribute(name="Whatever", center_color=gray_dark, edge_color=black)
        assert is_dark_backdrop(dark_attr) is True
        assert is_neutral_backdrop(dark_attr) is True

        assert is_dark_backdrop(Attribute(name="X", center_color=navy, edge_color=navy)) is True
        assert is_neutral_backdrop(Attribute(name="X", center_color=navy, edge_color=navy)) is False

        assert is_dark_backdrop(Attribute(name="X", center_color=white, edge_color=white)) is False
        assert is_neutral_backdrop(Attribute(name="X", center_color=white, edge_color=white)) is True

        assert is_dark_backdrop(Attribute(name="X", center_color=bright_red, edge_color=bright_red)) is False
        assert is_dark_color(black) is True
        assert is_dark_color(white) is False

    def test_missing_rgb_is_safe_false(self):
        assert is_dark_backdrop(Attribute(name="NoColors")) is False
        assert is_neutral_backdrop(Attribute(name="NoColors")) is False
        assert is_dark_backdrop(None) is False
        assert is_neutral_backdrop(None) is False
        assert is_dark_color(None) is False

    def test_one_known_color_is_enough_to_judge(self):
        only_center = Attribute(name="X", center_color=pack(10, 10, 10))
        assert is_dark_backdrop(only_center) is True
        assert is_neutral_backdrop(only_center) is True


class TestMonochromeColor:
    def test_color_distance(self):
        assert color_distance((255, 0, 0), (255, 0, 0)) == 0
        assert color_distance(pack(0, 0, 0), pack(255, 255, 255)) == 441
        assert color_distance(None, (0, 0, 0)) is None

    def test_monochrome_close_and_far(self):
        backdrop = Attribute(
            name="Reds", center_color=pack(200, 30, 30), edge_color=pack(120, 10, 10)
        )
        assert is_monochrome((210, 35, 35), backdrop) is True
        assert is_monochrome((0, 200, 200), backdrop) is False
        assert is_monochrome(None, backdrop) is False
        assert is_monochrome((200, 30, 30), Attribute(name="NoColors")) is False

    def test_dominant_from_pixels_buckets(self):
        pixels = [(250, 10, 10)] * 10 + [(10, 10, 250)] * 3
        result = dominant_color_from_pixels(pixels)
        assert result is not None
        assert result[0] > 200 and result[1] < 60 and result[2] < 60
        assert dominant_color_from_pixels([]) is None

    def test_dominant_from_bytes_with_pillow(self):
        image_module = pytest.importorskip("PIL.Image")
        import io

        buffer = io.BytesIO()
        image_module.new("RGB", (32, 32), (220, 30, 30)).save(buffer, format="PNG")
        result = dominant_color_from_bytes(buffer.getvalue())
        assert result is not None
        assert result[0] > 180 and result[1] < 80 and result[2] < 80

    def test_dominant_fallback_without_pillow(self, monkeypatch):
        import bot.services.gem_scoring as gem

        monkeypatch.setattr(gem, "_load_pillow_image", lambda: None)
        assert gem.dominant_color_from_bytes(b"not an image") is None
        # Отдельно: битые байты при живом Pillow тоже None, а не исключение.
        assert dominant_color_from_bytes(b"definitely not png") is None
        assert dominant_color_from_bytes(None) is None
        assert dominant_color_from_bytes(b"") is None


class TestFloorDiscount:
    def test_discount_is_decimal_without_float(self):
        value = floor_discount_percent(5_000_000_000, 10_000_000_000)
        assert value == Decimal("50")
        assert isinstance(value, Decimal)

    def test_not_below_floor_is_none(self):
        assert floor_discount_percent(10_000_000_000, 10_000_000_000) is None
        assert floor_discount_percent(11_000_000_000, 10_000_000_000) is None
        assert floor_discount_percent(5_000_000_000, None) is None
        assert floor_discount_percent(5_000_000_000, 0) is None
        assert floor_discount_percent("5", 10) is None

    def test_format(self):
        assert format_discount_percent(Decimal("12.500")) == "12.5"
        assert format_discount_percent(None) is None


class TestScoreLot:
    def test_collects_transparent_reasons(self):
        lot = make_lot(
            marketplace="PORTALS",
            external_id="p1",
            price_nano=5_000_000_000,
            model="RareRed",
            backdrop="DarkGray",
            number=777,
        )
        model_info = Attribute(
            name="RareRed", rarity_per_mille=5, floor_nano=10_000_000_000
        )
        backdrop_info = Attribute(
            name="DarkGray",
            rarity_per_mille=10,
            center_color=pack(20, 20, 20),
            edge_color=pack(0, 0, 0),
            floor_nano=8_000_000_000,
        )
        scored = score_lot(
            lot, model_info=model_info, backdrop_info=backdrop_info, model_rgb=(205, 25, 25)
        )
        assert scored.rare_model is True
        assert scored.rare_backdrop is True
        assert scored.nice_number is True
        assert scored.dark_backdrop is True
        assert scored.neutral_backdrop is True
        # Красная модель на тёмно-сером фоне — не монохром, но fallback по
        # тёмному фону не срабатывает, когда цвет модели известен и далёк.
        assert scored.monochrome is False
        assert scored.monochrome_fallback is False
        assert scored.model_floor_discount_percent == Decimal("50")
        assert scored.backdrop_floor_discount_percent == Decimal("37.5")
        assert any("floor модели" in r and "50%" in r for r in scored.reasons)
        assert any("floor фона" in r for r in scored.reasons)
        assert 0 <= scored.score <= 100

    def test_monochrome_strict(self):
        lot = make_lot(marketplace="PORTALS", external_id="p2", price_nano=9_000_000_000, number=123456)
        backdrop_info = Attribute(
            name="Reds", center_color=pack(200, 30, 30), edge_color=pack(90, 5, 5)
        )
        scored = score_lot(lot, backdrop_info=backdrop_info, model_rgb=(195, 28, 28))
        assert scored.monochrome is True
        assert any("монохром:" in r for r in scored.reasons)

    def test_monochrome_fallback_without_model_color(self):
        # Нет цвета модели (Pillow/скачивание не сработали), но фон тёмный:
        # честный кандидат, а не уверенный монохром.
        lot = make_lot(marketplace="PORTALS", external_id="p3", price_nano=9_000_000_000, number=123456)
        backdrop_info = Attribute(name="Onyx", center_color=pack(16, 16, 16), edge_color=0)
        scored = score_lot(lot, backdrop_info=backdrop_info, model_rgb=None)
        assert scored.monochrome is False
        assert scored.monochrome_fallback is True
        assert scored.is_monochrome_any is True
        assert any("не проверен" in r for r in scored.reasons)

    def test_plain_lot_has_no_reasons(self):
        lot = make_lot(
            marketplace="PORTALS",
            external_id="p4",
            price_nano=9_000_000_000,
            model="Common",
            model_rarity=500,
            backdrop="Bright",
            backdrop_rarity=900,
            number=124568,
        )
        scored = score_lot(
            lot,
            model_info=Attribute(name="Common", rarity_per_mille=500),
            backdrop_info=Attribute(
                name="Bright",
                rarity_per_mille=900,
                center_color=pack(255, 240, 200),
                edge_color=pack(255, 255, 255),
            ),
            model_rgb=(255, 200, 100),
        )
        assert scored.reasons == ()
        assert scored.score == 0

    def test_zero_rarity_from_lot_is_not_rare(self):
        lot: Lot = Lot(
            marketplace="PORTALS",
            external_id="p5",
            collection="X",
            price_nano=1_000_000_000,
            model=Attribute(name="M", rarity_per_mille=0),
        )
        scored = score_lot(lot)
        assert scored.rare_model is False
