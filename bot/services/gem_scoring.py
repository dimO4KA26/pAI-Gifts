"""Оценка находок для сканера PORTALS: красивые номера, редкость, цвета, floor.

Чистый модуль: без сети, без aiogram/aiohttp/httpx и без float в ценах.
Цены на входе — только целые нанотоны (int); скидки от floor считаются
точным Decimal. Числовой score нужен ТОЛЬКО для сортировки выдачи внутри
одного скана: это не вероятность прибыли и не гарантия продажи.

Что здесь есть:

— ``classify_number`` / ``number_categories``: красивые номера (низкие,
  все одинаковые цифры, палиндромы, лесенки, круглые кратные 1000,
  повторяющиеся пары и особые 69/420/777/1337) с русскими метками;
— ``classify_rarity``: редкая модель (по умолчанию <= 10/1000) и редкий
  фон (<= 15/1000); None и 0 игнорируются (0 в живом API иногда значит
  «не заполнено»);
— ``is_dark_backdrop`` / ``is_neutral_backdrop``: тёмные/нейтральные фоны
  по яркости и насыщенности center_color/edge_color (без списков названий;
  нет RGB — False);
— доминирующий цвет модели из маленькой картинки 128x128
  (``dominant_color_from_bytes``; Pillow необязателен — без него None, и
  остальной скоринг продолжает работать) и сравнение с фоном по цветовому
  расстоянию (``is_monochrome``);
— ``score_lot``: прозрачный список причин и score для одного лота.
"""

from __future__ import annotations

import io
import math
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Callable, Iterable, Optional

from bot.sources.models import Attribute, Lot

# -- Пороги редкости (в тысячных) ------------------------------------------------

DEFAULT_MODEL_RARITY_THRESHOLD = 10
DEFAULT_BACKDROP_RARITY_THRESHOLD = 15
DEFAULT_SYMBOL_RARITY_THRESHOLD = 10

# -- Пороги цвета -----------------------------------------------------------------

# Максимум HSL-светлоты (0..255) для «тёмного» цвета: (max+min)//2 <= 85.
# Светлота (а не max-канал) отличает тёмное от насыщенного яркого:
# чистый красный (255,0,0) имеет светлоту 127 и тёмным не считается.
DARK_LIGHTNESS_MAX = 85
# Совместимое имя прежнего порога яркости (используется в тестах/докстрингах).
DARK_LUMINANCE_MAX = DARK_LIGHTNESS_MAX
# Максимум насыщенности (в тысячных) для «нейтрального» цвета: <= 150/1000.
NEUTRAL_SATURATION_PER_MILLE_MAX = 150
# Цветовое расстояние (евклидово по RGB, 0..441), внутри которого считаем
# цвет модели монохромом с фоном. Порог приблизительный — честно так и пишем.
DEFAULT_MONOCHROME_DISTANCE = 80

# Картинка модели уменьшается до такого квадрата перед подсчётом цвета.
DOMINANT_COLOR_SIZE = (128, 128)
# Потолок входных байтов и пикселей: защита от огромных/битых картинок
# (память сервера ограничена, считаем строго по одной картинке).
DOMINANT_COLOR_MAX_BYTES = 2_000_000
DOMINANT_COLOR_MAX_PIXELS = 4_000_000

# -- Красивые номера ---------------------------------------------------------------

NUMBER_LOW = "низкий номер"
NUMBER_SAME = "все цифры одинаковые"
NUMBER_PALINDROME = "палиндром"
NUMBER_LADDER = "лесенка"
NUMBER_ROUND = "круглый номер"
NUMBER_PAIRS = "повторяющиеся пары"
NUMBER_SPECIAL = "особый номер"

SPECIAL_NUMBERS = frozenset({69, 420, 777, 1337})
_NUMBER_LOW_MAX = 100

# Приоритет главной метки, если номер попадает сразу в несколько категорий.
_NUMBER_PRIORITY = (
    NUMBER_SPECIAL,
    NUMBER_SAME,
    NUMBER_PALINDROME,
    NUMBER_LADDER,
    NUMBER_PAIRS,
    NUMBER_ROUND,
    NUMBER_LOW,
)


def _valid_number(number: object) -> Optional[int]:
    """Номер подарка: настоящий int (не bool) больше нуля, иначе None."""
    if isinstance(number, bool) or not isinstance(number, int):
        return None
    return number if number > 0 else None


def number_categories(number: object) -> tuple[str, ...]:
    """Все категории красивого номера (русские метки), пустой кортеж — обычный.

    Категории могут пересекаться (например, #777 — особый и одинаковый);
    ``classify_number`` возвращает по приоритету самую главную одну.
    """
    value = _valid_number(number)
    if value is None:
        return ()
    text = str(value)
    categories: list[str] = []
    if value <= _NUMBER_LOW_MAX:
        categories.append(NUMBER_LOW)
    if len(text) >= 2 and len(set(text)) == 1:
        categories.append(NUMBER_SAME)
    if len(text) >= 3 and text == text[::-1]:
        categories.append(NUMBER_PALINDROME)
    if len(text) >= 3:
        digits = [int(char) for char in text]
        ascending = all(b - a == 1 for a, b in zip(digits, digits[1:]))
        descending = all(a - b == 1 for a, b in zip(digits, digits[1:]))
        if ascending or descending:
            categories.append(NUMBER_LADDER)
    if value >= 1000 and value % 1000 == 0:
        categories.append(NUMBER_ROUND)
    if len(text) >= 4 and len(text) % 2 == 0:
        half = len(text) // 2
        if text[:half] == text[half:]:
            categories.append(NUMBER_PAIRS)
    if value in SPECIAL_NUMBERS:
        categories.append(NUMBER_SPECIAL)
    return tuple(categories)


def classify_number(number: object) -> Optional[str]:
    """Главная категория красивого номера по-русски или None.

    Примеры: 5 -> «низкий номер», 777 -> «особый номер» (также попадает в
    «все цифры одинаковые» — см. ``number_categories``), 12321 -> «палиндром»,
    1234 -> «лесенка», 5000 -> «круглый номер», 1212 -> «повторяющиеся пары».
    """
    categories = set(number_categories(number))
    for label in _NUMBER_PRIORITY:
        if label in categories:
            return label
    return None


# -- Редкость ----------------------------------------------------------------------


def _valid_rarity(value: object) -> Optional[int]:
    """Редкость в тысячных: настоящий int больше нуля; None/0 — пропуск."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def classify_rarity(
    rarity_per_mille: object,
    *,
    kind: str = "model",
    threshold: Optional[int] = None,
) -> Optional[str]:
    """Метка редкости («редкая модель»/«редкий фон»/«редкий символ») или None.

    rarity_per_mille None, 0, отрицательное или не int — None (не редкость).
    Порог по умолчанию: модель/символ <= 10, фон <= 15; можно задать свой
    неотрицательный int-порог. Неизвестный kind — ValueError.
    """
    labels = {
        "model": ("редкая модель", DEFAULT_MODEL_RARITY_THRESHOLD),
        "backdrop": ("редкий фон", DEFAULT_BACKDROP_RARITY_THRESHOLD),
        "symbol": ("редкий символ", DEFAULT_SYMBOL_RARITY_THRESHOLD),
    }
    if kind not in labels:
        raise ValueError(f"неизвестный вид редкости: {kind!r}")
    label, default_threshold = labels[kind]
    limit = default_threshold if threshold is None else threshold
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise ValueError("порог редкости должен быть неотрицательным целым числом")
    rarity = _valid_rarity(rarity_per_mille)
    if rarity is None:
        return None
    return label if rarity <= limit else None


def is_rare_model(rarity_per_mille: object, *, threshold: int = DEFAULT_MODEL_RARITY_THRESHOLD) -> bool:
    return classify_rarity(rarity_per_mille, kind="model", threshold=threshold) is not None


def is_rare_backdrop(rarity_per_mille: object, *, threshold: int = DEFAULT_BACKDROP_RARITY_THRESHOLD) -> bool:
    return classify_rarity(rarity_per_mille, kind="backdrop", threshold=threshold) is not None


# -- Цвета: разбор, яркость, насыщенность ------------------------------------------


def rgb_to_tuple(value: object) -> Optional[tuple[int, int, int]]:
    """Привести цвет к (r, g, b): упакованный int 0..0xFFFFFF или кортеж.

    Всё остальное (None, bool, float, вне диапазона, не та длина) — None.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        if not 0 <= value <= 0xFFFFFF:
            return None
        return (value >> 16) & 0xFF, (value >> 8) & 0xFF, value & 0xFF
    if isinstance(value, (tuple, list)) and len(value) == 3:
        channels: list[int] = []
        for channel in value:
            if isinstance(channel, bool) or not isinstance(channel, int):
                return None
            if not 0 <= channel <= 255:
                return None
            channels.append(channel)
        return channels[0], channels[1], channels[2]
    return None


def color_luminance(value: object) -> Optional[int]:
    """Воспринимаемая яркость 0..255 целой арифметикой (299/587/114) или None."""
    rgb = rgb_to_tuple(value)
    if rgb is None:
        return None
    r, g, b = rgb
    return (299 * r + 587 * g + 114 * b) // 1000


def color_lightness(value: object) -> Optional[int]:
    """HSL-светлота 0..255: (max+min)//2 по каналам, или None если цвета нет."""
    rgb = rgb_to_tuple(value)
    if rgb is None:
        return None
    return (max(rgb) + min(rgb)) // 2


def color_saturation_per_mille(value: object) -> Optional[int]:
    """Насыщенность в тысячных 0..1000 целой арифметикой или None.

    Серый/чёрный/белый: max == min -> 0. Иначе (max-min)*1000 // max.
    """
    rgb = rgb_to_tuple(value)
    if rgb is None:
        return None
    high = max(rgb)
    low = min(rgb)
    if high == 0:
        return 0
    return (high - low) * 1000 // high


def is_dark_color(value: object) -> bool:
    """Тёмный ли один цвет (HSL-светлота <= DARK_LIGHTNESS_MAX). Нет цвета — False."""
    lightness = color_lightness(value)
    return lightness is not None and lightness <= DARK_LIGHTNESS_MAX


def is_neutral_color(value: object) -> bool:
    """Нейтральный ли один цвет (насыщенность <= порога). Нет цвета — False."""
    saturation = color_saturation_per_mille(value)
    return saturation is not None and saturation <= NEUTRAL_SATURATION_PER_MILLE_MAX


def _backdrop_colors(backdrop: object) -> list[tuple[int, int, int]]:
    """Известные цвета фона: принимает Attribute, int (один цвет) или None."""
    if backdrop is None:
        return []
    single = rgb_to_tuple(backdrop) if isinstance(backdrop, int) else None
    if single is not None:
        return [single]
    colors: list[tuple[int, int, int]] = []
    for raw in (getattr(backdrop, "center_color", None), getattr(backdrop, "edge_color", None)):
        parsed = rgb_to_tuple(raw)
        if parsed is not None:
            colors.append(parsed)
    return colors


def is_dark_backdrop(backdrop: object) -> bool:
    """Тёмный ли фон: все известные center/edge тёмные (хотя бы один известен).

    Если RGB фона нет — False (безопасно, ничего не выдумываем).
    """
    colors = _backdrop_colors(backdrop)
    if not colors:
        return False
    return all(
        color_lightness(color) is not None and color_lightness(color) <= DARK_LIGHTNESS_MAX
        for color in colors
    )


def is_neutral_backdrop(backdrop: object) -> bool:
    """Нейтральный ли фон: все известные center/edge ненасыщенные (есть хотя бы один)."""
    colors = _backdrop_colors(backdrop)
    if not colors:
        return False
    return all(
        color_saturation_per_mille(color) is not None
        and color_saturation_per_mille(color) <= NEUTRAL_SATURATION_PER_MILLE_MAX
        for color in colors
    )


def color_distance(left: object, right: object) -> Optional[int]:
    """Евклидово расстояние между двумя цветами (0..441, целое) или None."""
    a = rgb_to_tuple(left)
    b = rgb_to_tuple(right)
    if a is None or b is None:
        return None
    squared = sum((x - y) * (x - y) for x, y in zip(a, b))
    return math.isqrt(squared)


def closest_backdrop_distance(model_rgb: object, backdrop: object) -> Optional[int]:
    """Минимальное расстояние от цвета модели до center/edge фона или None."""
    model = rgb_to_tuple(model_rgb)
    if model is None:
        return None
    distances = [
        distance
        for distance in (color_distance(model, color) for color in _backdrop_colors(backdrop))
        if distance is not None
    ]
    return min(distances) if distances else None


def is_monochrome(
    model_rgb: object,
    backdrop: object,
    *,
    threshold: int = DEFAULT_MONOCHROME_DISTANCE,
) -> bool:
    """Строгий монохром: цвет модели близко к center или edge фона.

    Нет цвета модели или нет RGB фона — False (это не «монохром», а
    «не проверялось» — см. fallback в ``score_lot``).
    """
    distance = closest_backdrop_distance(model_rgb, backdrop)
    return distance is not None and distance <= threshold


# -- Доминирующий цвет картинки -----------------------------------------------------


def _load_pillow_image():
    """Модуль PIL.Image или None, если Pillow не установлен (мягкая деградация)."""
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001 — Pillow необязателен, скоринг не падает
        return None
    return Image


def dominant_color_from_pixels(
    pixels: Iterable[tuple[int, int, int]],
) -> Optional[tuple[int, int, int]]:
    """Средний цвет самого частого оттенка по пикселям (r, g, b).

    Пиксели группируются в корзины по старшим битам (канал >> 4): внутри
    корзины усредняются точные значения. Пустой вход — None.
    """
    buckets: dict[tuple[int, int, int], tuple[int, int, int, int]] = {}
    for pixel in pixels:
        rgb = rgb_to_tuple(pixel)
        if rgb is None:
            continue
        key = (rgb[0] >> 4, rgb[1] >> 4, rgb[2] >> 4)
        r_sum, g_sum, b_sum, count = buckets.get(key, (0, 0, 0, 0))
        buckets[key] = (r_sum + rgb[0], g_sum + rgb[1], b_sum + rgb[2], count + 1)
    if not buckets:
        return None
    _, (r_sum, g_sum, b_sum, count) = max(buckets.items(), key=lambda item: item[1][3])
    return r_sum // count, g_sum // count, b_sum // count


def dominant_color_from_bytes(
    data: object,
    *,
    size: tuple[int, int] = DOMINANT_COLOR_SIZE,
    image_loader: Optional[Callable[[], object]] = None,
) -> Optional[tuple[int, int, int]]:
    """Доминирующий цвет маленькой картинки из байтов, или None при любой беде.

    Экономно по памяти: картинка один раз уменьшается до 128x128, прозрачные
    пиксели пропускаются, буфер освобождается вызывающим после возврата
    трёх целых (r, g, b). Нет Pillow, битые байты, огромная картинка —
    None без исключения; скоринг по остальным правилам продолжается.
    ``image_loader`` позволяет тестам подменить отсутствие Pillow.
    """
    if not isinstance(data, (bytes, bytearray)) or not data:
        return None
    if len(data) > DOMINANT_COLOR_MAX_BYTES:
        return None
    loader = image_loader if image_loader is not None else _load_pillow_image
    try:
        image_module = loader()
    except Exception:  # noqa: BLE001 — см. выше
        return None
    if image_module is None:
        return None
    try:
        with image_module.open(io.BytesIO(bytes(data))) as opened:
            width, height = opened.size
            if width <= 0 or height <= 0 or width * height > DOMINANT_COLOR_MAX_PIXELS:
                return None
            # draft() позволяет JPEG-декодеру сразу отдать уменьшенный кадр.
            try:
                opened.draft("RGB", size)
            except Exception:  # noqa: BLE001 — draft необязателен
                pass
            with opened.copy() as copied:
                copied.thumbnail(size)
                rgba = copied.convert("RGBA")
                try:
                    # Pillow 13+: get_flattened_data; старые версии: getdata.
                    flattened = getattr(rgba, "get_flattened_data", None)
                    rows = flattened() if callable(flattened) else rgba.getdata()
                    pixels = [
                        (r, g, b)
                        for (r, g, b, a) in rows
                        if a >= 128
                    ]
                finally:
                    rgba.close()
        return dominant_color_from_pixels(pixels)
    except Exception:  # noqa: BLE001 — битая картинка не роняет скоринг
        return None


# -- Скидки от floor ------------------------------------------------------------------


def floor_discount_percent(price_nano: object, floor_nano: object) -> Optional[Decimal]:
    """На сколько процентов цена ниже floor (Decimal), или None.

    Floor неизвестен/неположителен или цена его не ниже — None. Только
    целые нанотоны и Decimal, без float.
    """
    if isinstance(price_nano, bool) or not isinstance(price_nano, int):
        return None
    if isinstance(floor_nano, bool) or not isinstance(floor_nano, int):
        return None
    if price_nano < 0 or floor_nano <= 0 or price_nano >= floor_nano:
        return None
    return Decimal(floor_nano - price_nano) * Decimal(100) / Decimal(floor_nano)


def format_discount_percent(value: Optional[Decimal]) -> Optional[str]:
    """Короткий текст процента скидки («12.5») без float; None — None."""
    if value is None:
        return None
    quantized = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    text = format(quantized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


# -- Оценка одного лота ---------------------------------------------------------------

_NUMBER_SCORES: dict[str, int] = {
    NUMBER_SPECIAL: 20,
    NUMBER_SAME: 18,
    NUMBER_PALINDROME: 15,
    NUMBER_LADDER: 15,
    NUMBER_PAIRS: 12,
    NUMBER_ROUND: 10,
    NUMBER_LOW: 10,
}


@dataclass(frozen=True)
class GemScore:
    """Результат оценки одного лота сканером находок.

    ``reasons`` — прозрачные причины текстом; ``score`` — только сортировка
    выдачи, не вероятность прибыли и не гарантия.
    """

    reasons: tuple[str, ...]
    score: int
    nice_number: bool = False
    number_category: Optional[str] = None
    number_categories: tuple[str, ...] = ()
    rare_model: bool = False
    rare_backdrop: bool = False
    dark_backdrop: bool = False
    neutral_backdrop: bool = False
    monochrome: bool = False
    monochrome_fallback: bool = False
    monochrome_distance: Optional[int] = None
    curated_monochrome: bool = False
    curated_seen_count: int = 0
    model_floor_nano: Optional[int] = None
    backdrop_floor_nano: Optional[int] = None
    model_floor_discount_percent: Optional[Decimal] = None
    backdrop_floor_discount_percent: Optional[Decimal] = None

    @property
    def is_curated_monochrome(self) -> bool:
        """Попала ли пара в каталог @gifts_monochrome."""
        return self.curated_monochrome

    @property
    def monochrome_source(self) -> Optional[str]:
        """Источник совпадения монохрома: канал, цвет иконки или fallback."""
        if self.curated_monochrome:
            return "curated_monochrome"
        if self.monochrome:
            return "color_match"
        if self.monochrome_fallback:
            return "fallback"
        return None

    @property
    def is_monochrome_any(self) -> bool:
        """Каталог @gifts_monochrome, строгий монохром или честный fallback.

        Каталог считается полноценным совпадением: пара отобрана вручную в
        канале. Цвет иконки — приближённая проверка; fallback — честный
        кандидат по тёмному/нейтральному фону.
        """
        return self.curated_monochrome or self.monochrome or self.monochrome_fallback


def _attr_rarity(attr: Optional[Attribute]) -> Optional[int]:
    return attr.rarity_per_mille if attr is not None else None


def _attr_floor(attr: Optional[Attribute]) -> Optional[int]:
    return attr.floor_nano if attr is not None else None


def score_lot(
    lot: Lot,
    *,
    model_info: Optional[Attribute] = None,
    backdrop_info: Optional[Attribute] = None,
    model_rgb: object = None,
    monochrome_combo: object = None,
) -> GemScore:
    """Оценить лот: причины находки и сортировочный score.

    ``model_info``/``backdrop_info`` — записи справочника коллекции (там
    floor, RGB-цвета, редкость); если их нет, берутся данные самого лота.
    ``model_rgb`` — уже посчитанный доминирующий цвет модели (или None,
    если картинку посчитать не удалось — тогда работает fallback монохрома
    по тёмному/нейтральному фону, помеченный в причинах честно).
    ``monochrome_combo`` — запись каталога @gifts_monochrome (любой объект
    с ``seen_count``) или None: если пара (коллекция, модель, фон) есть в
    каталоге, лот монохромный независимо от цвета иконки.
    """
    reasons: list[str] = []

    categories = number_categories(lot.number)
    nice = bool(categories)
    if nice:
        for category in categories:
            reasons.append(f"красивый номер: {category}")
        score_number = min(25, sum(_NUMBER_SCORES.get(c, 5) for c in categories))
    else:
        score_number = 0

    model_attr = model_info if model_info is not None else lot.model
    backdrop_attr = backdrop_info if backdrop_info is not None else lot.backdrop

    rare_model_label = classify_rarity(_attr_rarity(model_attr), kind="model")
    rare_model = rare_model_label is not None
    if rare_model:
        reasons.append(f"редкая модель ({_attr_rarity(model_attr)}/1000)")

    rare_backdrop_label = classify_rarity(_attr_rarity(backdrop_attr), kind="backdrop")
    rare_backdrop = rare_backdrop_label is not None
    if rare_backdrop:
        reasons.append(f"редкий фон ({_attr_rarity(backdrop_attr)}/1000)")

    dark = is_dark_backdrop(backdrop_attr)
    if dark:
        reasons.append("тёмный фон")
    neutral = is_neutral_backdrop(backdrop_attr)
    if neutral:
        reasons.append("нейтральный фон")

    curated = monochrome_combo is not None
    curated_seen = 0
    if curated:
        seen_value = getattr(monochrome_combo, "seen_count", None)
        if isinstance(seen_value, bool) or not isinstance(seen_value, int):
            seen_value = 0
        curated_seen = max(0, seen_value)

    distance = closest_backdrop_distance(model_rgb, backdrop_attr)
    monochrome = distance is not None and distance <= DEFAULT_MONOCHROME_DISTANCE
    fallback = False
    if curated:
        reasons.append(
            "монохром: пара из каталога @gifts_monochrome"
            + (f" (встречалась {curated_seen} раз)" if curated_seen else "")
        )
    elif monochrome:
        reasons.append("монохром: цвет модели близок к фону (по иконке)")
    elif distance is None and (dark or neutral):
        # Цвет модели не проверен (нет Pillow/картинки/RGB модели), но фон
        # тёмный/нейтральный: честно помечаем как кандидата, а не монохром.
        fallback = True
        reasons.append("монохром-кандидат: тёмный/нейтральный фон (цвет модели не проверен)")

    model_floor = _attr_floor(model_attr)
    backdrop_floor = _attr_floor(backdrop_attr)
    model_discount = floor_discount_percent(lot.price_nano, model_floor)
    if model_discount is not None:
        reasons.append(
            f"ниже floor модели на {format_discount_percent(model_discount)}%"
        )
    backdrop_discount = floor_discount_percent(lot.price_nano, backdrop_floor)
    if backdrop_discount is not None:
        reasons.append(
            f"ниже floor фона на {format_discount_percent(backdrop_discount)}%"
        )

    score = score_number
    if rare_model:
        score += 25
    if rare_backdrop:
        score += 15
    if curated:
        score += 35
    elif monochrome:
        score += 30
    elif fallback:
        score += 10
    if dark:
        score += 10
    if neutral:
        score += 5
    if model_discount is not None:
        score += min(20, int(model_discount))
    if backdrop_discount is not None:
        score += min(10, int(backdrop_discount))
    score = max(0, min(100, score))

    return GemScore(
        reasons=tuple(reasons),
        score=score,
        nice_number=nice,
        number_category=classify_number(lot.number),
        number_categories=categories,
        rare_model=rare_model,
        rare_backdrop=rare_backdrop,
        dark_backdrop=dark,
        neutral_backdrop=neutral,
        monochrome=monochrome,
        monochrome_fallback=fallback,
        monochrome_distance=distance,
        curated_monochrome=curated,
        curated_seen_count=curated_seen,
        model_floor_nano=model_floor,
        backdrop_floor_nano=backdrop_floor,
        model_floor_discount_percent=model_discount,
        backdrop_floor_discount_percent=backdrop_discount,
    )
