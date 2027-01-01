"""Сканер находок PORTALS: поиск по одному маркету и отбор «красивых» лотов.

Логика поверх общего интерфейса источника (без конкретного ThermosSource,
без aiogram/aiohttp/httpx): страницы по 20 и не больше SCAN_MAX_PAGES,
markets по умолчанию только ["PORTALS"], цены только целыми нанотонами.

Оценка лотов — чистый ``gem_scoring``. Здесь живёт всё, что связано с сетью
вокруг картинок и с хранилищем: доминирующий цвет модели скачивается строго
по одной картинке (https + проверенный хост, лимит байтов и таймаут),
считается в (r, g, b) и кэшируется в SQLite (таблица model_colors), чтобы
не скачивать повторно. Нет Pillow или картинка не скачалась — цветовой
скоринг пропускается без падения, остальные правила работают.

Сканер ничего не покупает и не торгует: только находит и честно показывает,
почему лот попал в выдачу.
"""

from __future__ import annotations

import logging
import re
import time
import urllib.request
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Callable, Optional
from urllib.parse import urlsplit

from bot.services.common import INTERNAL_ERROR_TEXT, source_error_text, NowProvider, utc_now
from bot.services.candidate_history import LocalHistory, read_local_history
from bot.services.candidate_ranking import ListingComparison, compare_listing, candidate_sort_key
from bot.services.errors import NameNotFoundError, SearchCommandError
from bot.services.formatting import format_ton
from bot.services.gem_scoring import (
    GemScore,
    dominant_color_from_bytes,
    format_discount_percent,
    rgb_to_tuple,
    score_lot,
)
from bot.services.links import Reply, buttons_for_lots, lot_button
from bot.services.lot_selection import (
    attr_name,
    dedupe_lots,
    load_lots,
    normalize_name,
    sample_note,
)
from bot.services.monochrome_catalog import find_monochrome_combo
from bot.services.references import resolve_collection
from bot.services.ton_units import ton_to_nanotons
from bot.sources.base import GiftSource, Ordering, SearchFilters
from bot.sources.exceptions import SourceError
from bot.sources.models import Attribute, Lot
from bot.sources.ton_address import normalize_ton_address
from bot.storage.database import FilterStorage, SavedScanRule, normalize_scan_markets

logger = logging.getLogger(__name__)

# Живой API Thermos: per_page не больше 20; страниц смотрим не больше пяти.
SCAN_SEARCH_PER_PAGE = 20
SCAN_MAX_PAGES = 5

DEFAULT_MARKETS: tuple[str, ...] = ("PORTALS",)

_SCAN_DISCLAIMER_TEMPLATE = (
    "Потенциально интересный лот на {market}; цены выставления до комиссий, "
    "история продаж не учтена, продажа дороже не гарантирована"
)
SCAN_DISCLAIMER = _SCAN_DISCLAIMER_TEMPLATE.format(market="PORTALS")

SCAN_LIMITATIONS: tuple[str, ...] = (
    "Заявки на покупку (bid-orders) в Thermos недоступны для PORTALS — "
    "ориентир идёт на floor модели/фона/коллекции и следующий похожий лот на PORTALS.",
    "Невыставленные свежие улучшения (как в Gift Check AI) через открытый "
    "Thermos API недоступны.",
    "Цвет модели оценивается приближённо по иконке и не гарантирует "
    "визуальный «монохром» на 100%.",
    "Пары из канала @gifts_monochrome — ручная подборка; цены канала (часто "
    "GRAM) не используются как цены в TON, настоящие цены и floor берутся из Thermos.",
)

# Сколько находок показываем в текстовом ответе /scan (в Mini App — все).
SCAN_REPLY_LIMIT = 5

# -- Скачивание картинок моделей (экономно, по одной) ----------------------------

IMAGE_MAX_BYTES = 512 * 1024
IMAGE_TIMEOUT_SECONDS = 5.0
_IMAGE_USER_AGENT = "pai-gifts/0.1 (+https://github.com/dimO4KA26/pAI-Gifts)"

# Проверенные хосты картинок: домены Thermos и Telegram, а также точный
# хост cdn.swap.coffee (живой Thermos отдаёт с него иконки моделей 128x128
# webp и картинки лотов; подтверждён на живом Thermos API). Запись
# "cdn.swap.coffee" разрешает только этот хост и его поддомены (правило
# равенства или суффикса с точкой в _host_allowed), но НЕ весь swap.coffee. Другие хосты –
# только если явно переданы в allowed_hosts (см. ScannerService).
ALLOWED_IMAGE_HOST_SUFFIXES: tuple[str, ...] = (
    "thermos.gifts",
    "telegram.org",
    "telegra.ph",
    "cdn.swap.coffee",
)


def _host_allowed(hostname: str, allowed_hosts: tuple[str, ...]) -> bool:
    host = hostname.casefold()
    for suffix in ALLOWED_IMAGE_HOST_SUFFIXES + tuple(allowed_hosts):
        suffix_clean = suffix.strip().strip(".").casefold()
        if not suffix_clean:
            continue
        if host == suffix_clean or host.endswith("." + suffix_clean):
            return True
    return False


def validate_image_url(
    url: object, *, allowed_hosts: tuple[str, ...] = ()
) -> bool:
    """Можно ли качать картинку: только https, без логина, проверенный хост."""
    if not isinstance(url, str):
        return False
    text = url.strip()
    if not text or len(text) > 2048:
        return False
    for char in text:
        if char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F:
            return False
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or not parts.hostname:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if port is not None and port != 443:
        return False
    return _host_allowed(parts.hostname, allowed_hosts)


class _ValidatedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Редиректы следуют только на проверенные https-адреса (иначе стоп)."""

    def __init__(self, allowed_hosts: tuple[str, ...]) -> None:
        super().__init__()
        self._allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        if not validate_image_url(newurl, allowed_hosts=self._allowed_hosts):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_image_bytes(
    url: object,
    *,
    allowed_hosts: tuple[str, ...] = (),
    timeout: float = IMAGE_TIMEOUT_SECONDS,
    max_bytes: int = IMAGE_MAX_BYTES,
) -> Optional[bytes]:
    """Скачать одну картинку (по одной, с лимитом размера и таймаутом).

    Не-https, непроверенный хост, редирект в непроверенное место, превышение
    лимита или любая сетевая беда — None без исключения (скоринг продолжит
    работать без цвета модели).
    """
    if not validate_image_url(url, allowed_hosts=allowed_hosts):
        return None
    assert isinstance(url, str)
    opener = urllib.request.build_opener(
        _ValidatedRedirectHandler(tuple(allowed_hosts))
    )
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": _IMAGE_USER_AGENT,
            "Accept": "image/png,image/jpeg,image/webp,image/gif",
        },
        method="GET",
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            if getattr(response, "status", 200) != 200:
                return None
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = response.read(8192)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    return None
                chunks.append(chunk)
            return b"".join(chunks) or None
    except Exception:  # noqa: BLE001 — картинка необязательна, скоринг не падает
        return None


ImageFetcher = Callable[[str], Optional[bytes]]
ColorExtractor = Callable[[bytes], Optional[tuple[int, int, int]]]


# -- Параметры и результаты скана ----------------------------------------------------


@dataclass(frozen=True)
class ScanOptions:
    """Что искать сканером. Цены — целые нанотоны; скидка — точный Decimal."""

    collection: str
    markets: tuple[str, ...] = DEFAULT_MARKETS
    max_price_nano: Optional[int] = None
    require_monochrome: bool = False
    require_rare_model: bool = False
    require_nice_number: bool = False
    require_dark_backdrop: bool = False
    min_discount_model_pct: Optional[Decimal] = None
    max_pages: int = SCAN_MAX_PAGES


@dataclass(frozen=True)
class ScanHit:
    """Один отобранный лот вместе с оценкой и картинкой модели (если есть)."""

    lot: Lot
    assessment: GemScore
    model_image_url: Optional[str] = None
    monochrome_combo: object = None
    comparison: Optional[ListingComparison] = None
    history: Optional[LocalHistory] = None
    observed_at: int = 0
    scope_viewed: int = 0
    scope_unique: int = 0
    scope_capped: bool = False
    requested_priority: int = 0

    @property
    def reasons(self) -> tuple[str, ...]:
        return self.assessment.reasons

    @property
    def score(self) -> int:
        return self.assessment.score

    @property
    def monochrome_source(self) -> Optional[str]:
        """Источник монохрома: curated_monochrome / color_match / fallback."""
        return self.assessment.monochrome_source


@dataclass(frozen=True)
class ScanResult:
    """Итог скана: запрошенные признаки, score, разница цен, затем цена."""

    collection: str
    markets: tuple[str, ...]
    hits: tuple[ScanHit, ...]
    viewed: int
    unique: int
    page_cap_hit: bool
    pages_visited: int
    max_pages: int
    per_page: int
    # Full local sample, including lots rejected by scoring/budget. A rise
    # outside the alert budget must still advance the observed price baseline.
    observed_lots: tuple[Lot, ...] = ()


def options_from_rule(rule: SavedScanRule) -> ScanOptions:
    """Параметры скана из сохранённого правила, включая выбранные рынки."""
    return ScanOptions(
        collection=rule.collection,
        markets=rule.markets,
        max_price_nano=rule.max_price_nano,
        require_monochrome=rule.require_monochrome,
        require_rare_model=rule.require_rare_model,
        require_nice_number=rule.require_nice_number,
        require_dark_backdrop=rule.require_dark_backdrop,
        min_discount_model_pct=rule.min_discount_model_pct,
    )


# -- Разбор команды /scan -------------------------------------------------------------

_FLAG_KEYS = {
    "монохром": "require_monochrome",
    "monochrome": "require_monochrome",
    "mono": "require_monochrome",
    "редкий": "require_rare_model",
    "редкая": "require_rare_model",
    "rare": "require_rare_model",
    "rare_model": "require_rare_model",
    "номер": "require_nice_number",
    "nice_number": "require_nice_number",
    "nice": "require_nice_number",
    "тёмный": "require_dark_backdrop",
    "темный": "require_dark_backdrop",
    "тёмная": "require_dark_backdrop",
    "темная": "require_dark_backdrop",
    "dark": "require_dark_backdrop",
    "dark_backdrop": "require_dark_backdrop",
}
_DISCOUNT_KEYS = {"скидка", "discount", "min_discount", "скидка_от_floor"}
_MARKET_KEYS = {"маркет", "market", "markets", "рынки"}
_MAX_PRICE_KEYS = {"до", "max"}
_TRUE_VALUES = {"1", "да", "yes", "true", "on"}
_FALSE_VALUES = {"0", "нет", "no", "false", "off"}
_PERCENT_PATTERN = re.compile(r"^\d+(?:[.,]\d+)?$")

SCAN_EXAMPLE = "/scan Xmas Stocking; монохром; до=10"


def _parse_flag_value(key_text: str, value: str) -> bool:
    folded = value.strip().casefold()
    if folded in _TRUE_VALUES:
        return True
    if folded in _FALSE_VALUES:
        return False
    raise SearchCommandError(
        f"у флага «{key_text}» непонятное значение «{value}». "
        f"Пример: {SCAN_EXAMPLE} (или без значения: «монохром»)"
    )


def _parse_discount_value(value: str) -> Decimal:
    cleaned = value.strip()
    if not _PERCENT_PATTERN.fullmatch(cleaned):
        raise SearchCommandError(
            f"скидка должна быть числом процентов, получено «{value}». "
            "Пример: скидка=15"
        )
    try:
        percent = Decimal(cleaned.replace(",", "."))
    except InvalidOperation:
        raise SearchCommandError(
            f"скидка должна быть числом процентов, получено «{value}»"
        ) from None
    if percent < 0 or percent > 99:
        raise SearchCommandError("скидка от floor должна быть от 0 до 99 процентов")
    return percent


def parse_scan_command(args: Optional[str]) -> ScanOptions:
    """Разобрать аргументы /scan КОЛЛЕКЦИЯ; до=...; монохром; ... в ScanOptions.

    Опции после коллекции через точку с запятой: ``до=`` (цена в TON),
    ``скидка=`` (мин. скидка от floor модели, %), ``маркет=`` (по умолчанию
    PORTALS) и флаги без значения: монохром, редкий, номер, тёмный.
    """
    text = (args or "").strip()
    parts = [" ".join(part.split()) for part in text.split(";")]
    collection = parts[0] if parts else ""
    if not collection:
        raise SearchCommandError(f"не указана коллекция. Пример: {SCAN_EXAMPLE}")

    markets: tuple[str, ...] = DEFAULT_MARKETS
    max_price_nano: Optional[int] = None
    discount: Optional[Decimal] = None
    flags: dict[str, bool] = {
        "require_monochrome": False,
        "require_rare_model": False,
        "require_nice_number": False,
        "require_dark_backdrop": False,
    }

    for part in parts[1:]:
        if not part:
            continue
        if "=" not in part:
            canonical = _FLAG_KEYS.get(part.casefold())
            if canonical is None:
                raise SearchCommandError(
                    f"не понял часть «{part}»: ожидался флаг (монохром, редкий, "
                    f"номер, тёмный) или ключ=значение (до, скидка, маркет). "
                    f"Пример: {SCAN_EXAMPLE}"
                )
            flags[canonical] = True
            continue
        key_raw, value_raw = part.split("=", 1)
        key = key_raw.strip().casefold()
        value = " ".join(value_raw.split())
        if not value:
            raise SearchCommandError(
                f"у ключа «{key_raw.strip()}» пустое значение. Пример: {SCAN_EXAMPLE}"
            )
        if key in _FLAG_KEYS:
            flags[_FLAG_KEYS[key]] = _parse_flag_value(key_raw.strip(), value)
        elif key in _MAX_PRICE_KEYS:
            max_price_nano = ton_to_nanotons(value)
        elif key in _DISCOUNT_KEYS:
            discount = _parse_discount_value(value)
        elif key in _MARKET_KEYS:
            names = [name.strip().upper() for name in value.split(",") if name.strip()]
            if not names:
                raise SearchCommandError("у «маркет=» пустое значение")
            markets = tuple(names)
        else:
            raise SearchCommandError(
                f"неизвестный ключ «{key_raw.strip()}». Разрешены: до, скидка, "
                f"маркет и флаги монохром, редкий, номер, тёмный. "
                f"Пример: {SCAN_EXAMPLE}"
            )

    return ScanOptions(
        collection=collection,
        markets=markets,
        max_price_nano=max_price_nano,
        require_monochrome=flags["require_monochrome"],
        require_rare_model=flags["require_rare_model"],
        require_nice_number=flags["require_nice_number"],
        require_dark_backdrop=flags["require_dark_backdrop"],
        min_discount_model_pct=discount,
    )


# -- Служба сканера ---------------------------------------------------------------------


class ScannerService:
    """Разовый скан PORTALS и сохранённые правила для фоновых уведомлений."""

    def __init__(
        self,
        source: GiftSource,
        storage: Optional[FilterStorage] = None,
        *,
        image_fetcher: Optional[ImageFetcher] = None,
        color_extractor: Optional[ColorExtractor] = None,
        allowed_image_hosts: tuple[str, ...] = (),
        max_pages: int = SCAN_MAX_PAGES,
        per_page: int = SCAN_SEARCH_PER_PAGE,
        monochrome_catalog: object = None,
        now_provider: NowProvider = utc_now,
    ) -> None:
        self._source = source
        self._storage = storage
        self._now = now_provider
        # Хранилище с таблицей monochrome_combos (или None): каталог
        # @gifts_monochrome необязателен, без него работает цветовая проверка.
        self._monochrome_catalog = monochrome_catalog
        self._allowed_image_hosts = tuple(allowed_image_hosts)
        self._image_fetcher: ImageFetcher = (
            image_fetcher if image_fetcher is not None else self._fetch_default_image
        )
        self._color_extractor: ColorExtractor = (
            color_extractor if color_extractor is not None else dominant_color_from_bytes
        )
        if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1:
            raise ValueError("max_pages сканера должен быть положительным целым числом")
        self._max_pages = min(max_pages, SCAN_MAX_PAGES)
        if isinstance(per_page, bool) or not isinstance(per_page, int) or not 1 <= per_page <= 20:
            raise ValueError("per_page сканера должен быть от 1 до 20")
        self._per_page = per_page

    def _fetch_default_image(self, url: str) -> Optional[bytes]:
        return fetch_image_bytes(url, allowed_hosts=self._allowed_image_hosts)

    # -- цвета моделей ---------------------------------------------------------------

    def _model_color(
        self,
        canonical_collection: str,
        model_info: Optional[Attribute],
        *,
        need_color: bool,
        local_cache: dict[str, Optional[tuple[int, int, int]]],
    ) -> Optional[tuple[int, int, int]]:
        """Цвет модели: SQLite-кэш -> одна картинка -> кэш; иначе None."""
        if model_info is None or not need_color:
            return None
        key = normalize_name(model_info.name)
        if key in local_cache:
            return local_cache[key]
        rgb: Optional[tuple[int, int, int]] = None
        if self._storage is not None:
            try:
                cached = self._storage.get_cached_model_color(
                    canonical_collection, model_info.name
                )
            except Exception:  # noqa: BLE001 — кэш не должен ронять скан
                logger.exception("не удалось прочитать кэш цветов моделей")
                cached = None
            if cached is not None:
                rgb = rgb_to_tuple(cached)
        if rgb is None and model_info.image_url and validate_image_url(
            model_info.image_url, allowed_hosts=self._allowed_image_hosts
        ):
            try:
                data = self._image_fetcher(model_info.image_url)
            except Exception:  # noqa: BLE001 — см. fetch_image_bytes
                logger.info("картинка модели не скачалась; цветовой скоринг пропущен")
                data = None
            if data:
                try:
                    extracted = self._color_extractor(data)
                except Exception:  # noqa: BLE001 — битая картинка не роняет скан
                    extracted = None
                rgb = rgb_to_tuple(extracted)
                # Буфер байтов освобождается здесь: дальше живёт только (r, g, b).
                del data
            if rgb is not None and self._storage is not None:
                try:
                    self._storage.set_cached_model_color(
                        canonical_collection, model_info.name, rgb
                    )
                except Exception:  # noqa: BLE001 — запись кэша не критична
                    logger.exception("не удалось сохранить цвет модели в кэш")
        local_cache[key] = rgb
        return rgb

    # -- основной скан -----------------------------------------------------------------

    def run_scan(self, options: ScanOptions) -> ScanResult:
        """Один скан: резолв коллекции, страницы PORTALS, оценка и отбор."""
        observed_at = int(self._now().timestamp())
        canonical, error_text = resolve_collection(
            self._source, options.collection, command_hint="/scan"
        )
        if error_text is not None or canonical is None:
            raise NameNotFoundError(error_text or INTERNAL_ERROR_TEXT)

        max_pages = options.max_pages
        if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1:
            raise SearchCommandError("max_pages должно быть положительным целым числом")
        effective_pages = min(max_pages, self._max_pages)

        markets = tuple(
            name.strip().upper() for name in (options.markets or DEFAULT_MARKETS) if name.strip()
        ) or DEFAULT_MARKETS
        allowed_markets = {name.casefold() for name in markets}

        attributes = self._source.get_collection_attributes(canonical)
        models_by_name = {
            normalize_name(item.name): item for item in attributes.models
        }
        backdrops_by_name = {
            normalize_name(item.name): item for item in attributes.backdrops
        }

        filters = SearchFilters(
            collection=canonical,
            markets=list(markets),
            ordering=Ordering.PRICE_ASC,
            page=1,
            per_page=self._per_page,
        )
        loaded = load_lots(
            self._source, filters, max_pages=effective_pages, per_page=self._per_page
        )

        # Локальная защита в дополнение к markets в запросе: только своя
        # коллекция и только запрошенные маркеты (по умолчанию PORTALS).
        local_lots = [
            lot
            for lot in loaded.items
            if normalize_name(lot.collection) == normalize_name(canonical)
            and lot.marketplace.strip().casefold() in allowed_markets
        ]
        unique_lots = dedupe_lots(local_lots)

        hits: list[ScanHit] = []
        color_cache: dict[str, Optional[tuple[int, int, int]]] = {}
        history_cache: dict[Optional[str], LocalHistory] = {}
        for lot in unique_lots:
            model_name = attr_name(lot.model)
            backdrop_name = attr_name(lot.backdrop)
            model_info = (
                models_by_name.get(normalize_name(model_name))
                if model_name is not None
                else None
            )
            backdrop_info = (
                backdrops_by_name.get(normalize_name(backdrop_name))
                if backdrop_name is not None
                else None
            )
            backdrop_attr = backdrop_info if backdrop_info is not None else lot.backdrop
            # Качать цвет есть смысл, только когда фон вообще с чем сравнивать.
            need_color = backdrop_attr is not None and (
                backdrop_attr.center_color is not None
                or backdrop_attr.edge_color is not None
            )
            model_rgb = self._model_color(
                canonical, model_info, need_color=need_color, local_cache=color_cache
            )
            combo = find_monochrome_combo(
                self._monochrome_catalog,
                lot.collection,
                model_name,
                backdrop_name,
            )
            assessment = score_lot(
                lot,
                model_info=model_info,
                backdrop_info=backdrop_info,
                model_rgb=model_rgb,
                monochrome_combo=combo,
            )
            if not self._passes_filters(lot, assessment, options):
                continue
            address_key = normalize_ton_address(lot.address) if lot.address else None
            history_key = address_key or lot.address
            if history_key not in history_cache:
                history_cache[history_key] = read_local_history(self._storage, lot.address, now=observed_at)
            mono_priority = 0
            if options.require_monochrome:
                mono_priority = (3 if assessment.curated_monochrome else
                                 2 if assessment.monochrome else 1)
            hits.append(
                ScanHit(
                    lot=lot,
                    assessment=assessment,
                    model_image_url=(
                        model_info.image_url if model_info is not None else None
                    ),
                    monochrome_combo=combo,
                    comparison=compare_listing(lot, tuple(local_lots)),
                    history=history_cache[history_key],
                    observed_at=observed_at,
                    scope_viewed=len(loaded.items), scope_unique=len(unique_lots),
                    scope_capped=loaded.page_cap_hit,
                    requested_priority=mono_priority,
                )
            )

        hits.sort(key=candidate_sort_key)
        return ScanResult(
            collection=canonical,
            markets=markets,
            hits=tuple(hits),
            viewed=len(loaded.items),
            unique=len(unique_lots),
            page_cap_hit=loaded.page_cap_hit,
            pages_visited=loaded.pages_visited,
            max_pages=effective_pages,
            per_page=self._per_page,
            observed_lots=tuple(unique_lots),
        )

    def run_scans(
        self,
        options_list: list[ScanOptions],
        *,
        page_delay_seconds: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
    ) -> list[ScanResult]:
        """Последовательно просканировать несколько коллекций.

        Между коллекциями — пауза: запросы к Thermos идут без перегрузки.
        Сбой по одной коллекции (не найдена, ошибка источника, внутренняя
        ошибка) не отменяет остальные: результат по ней просто не добавляется,
        а вызывающий увидит это по возвращённому списку (и по своему списку
        ошибок при необходимости).
        """
        results: list[ScanResult] = []
        for index, options in enumerate(options_list):
            if index:
                try:
                    sleep(page_delay_seconds)
                except Exception:  # noqa: BLE001 — пауза не критична
                    logger.exception("пауза между коллекциями не выполнена")
            try:
                results.append(self.run_scan(options))
            except Exception as error:  # noqa: BLE001 — частичный сбой допустим
                logger.warning(
                    "скан коллекции %r не удался: %s",
                    options.collection,
                    type(error).__name__,
                )
                continue
        return results

    @staticmethod
    def _passes_filters(lot: Lot, assessment: GemScore, options: ScanOptions) -> bool:
        """Все заданные пользователем фильтры обязательны (AND).

        Без заданных фильтров проходит лот хотя бы с одним сработавшим
        правилом (непустой список причин из gem_scoring).
        """
        if options.max_price_nano is not None and lot.price_nano > options.max_price_nano:
            return False
        if options.require_monochrome and not assessment.is_monochrome_any:
            return False
        if options.require_rare_model and not assessment.rare_model:
            return False
        if options.require_nice_number and not assessment.nice_number:
            return False
        if options.require_dark_backdrop and not assessment.dark_backdrop:
            return False
        if options.min_discount_model_pct is not None:
            discount = assessment.model_floor_discount_percent
            if discount is None or discount < options.min_discount_model_pct:
                return False
        has_user_filter = (
            options.max_price_nano is not None
            or options.require_monochrome
            or options.require_rare_model
            or options.require_nice_number
            or options.require_dark_backdrop
            or options.min_discount_model_pct is not None
        )
        if not has_user_filter and not assessment.reasons:
            return False
        return True

    # -- сохранённые правила -----------------------------------------------------------

    def save_scan_rule(
        self, options: ScanOptions, *, canonical_collection: Optional[str] = None
    ) -> SavedScanRule:
        """Сохранить правило сканера (одинаковое существующее — включить и вернуть)."""
        if self._storage is None:
            raise ValueError("хранилище не настроено: правило сканера не сохранить")
        collection = (canonical_collection or options.collection).strip()
        if not collection:
            raise ValueError("коллекция правила сканера обязательна")
        markets = normalize_scan_markets(options.markets)
        for existing in self._storage.list_scan_rules():
            if (
                normalize_name(existing.collection) == normalize_name(collection)
                and existing.markets == markets
                and existing.max_price_nano == options.max_price_nano
                and existing.require_monochrome == options.require_monochrome
                and existing.require_rare_model == options.require_rare_model
                and existing.require_nice_number == options.require_nice_number
                and existing.require_dark_backdrop == options.require_dark_backdrop
                and existing.min_discount_model_pct == options.min_discount_model_pct
            ):
                if not existing.enabled:
                    self._storage.set_scan_rule_enabled(existing.id, True)
                    refreshed = self._storage.get_scan_rule(existing.id)
                    if refreshed is not None:
                        return refreshed
                return existing
        return self._storage.add_scan_rule(
            collection,
            markets=markets,
            max_price_nano=options.max_price_nano,
            require_monochrome=options.require_monochrome,
            require_rare_model=options.require_rare_model,
            require_nice_number=options.require_nice_number,
            require_dark_backdrop=options.require_dark_backdrop,
            min_discount_model_pct=options.min_discount_model_pct,
            enabled=True,
        )

    # -- ответы для бота -----------------------------------------------------------------

    def scan_reply(self, args: str) -> Reply:
        """Полная обработка /scan: разбор, скан, текст с причинами и кнопками."""
        try:
            options = parse_scan_command(args)
        except SearchCommandError as error:
            return Reply(text=f"⚠️ {error}")
        try:
            result = self.run_scan(options)
        except NameNotFoundError as error:
            return Reply(text=str(error))
        except SearchCommandError as error:
            return Reply(text=f"⚠️ {error}")
        except SourceError as error:
            return Reply(text=source_error_text(error))
        except Exception:
            logger.exception("внутренняя ошибка при обработке /scan")
            return Reply(text=INTERNAL_ERROR_TEXT)
        return format_scan_result(result)


def _floor_text(floor_nano: Optional[int]) -> str:
    return f"{format_ton(floor_nano)} TON" if floor_nano is not None else "неизвестен"


def format_scan_result(result: ScanResult) -> Reply:
    """Текст /scan: находки с причинами, floor, ограничения и дисклеймер."""
    markets_text = ", ".join(result.markets)
    lines: list[str] = [
        f"🔎 Находки ({markets_text}): {result.collection} — найдено: {len(result.hits)}",
        sample_note(
            viewed=result.viewed,
            unique=result.unique,
            page_cap_hit=result.page_cap_hit,
            max_pages=result.max_pages,
            per_page=result.per_page,
        ),
    ]
    if not result.hits:
        lines.append("Подходящих лотов с хотя бы одним правилом в проверенной выборке нет.")
    for index, hit in enumerate(result.hits[:SCAN_REPLY_LIMIT], start=1):
        lot = hit.lot
        title = lot.collection + (f" #{lot.number}" if lot.number is not None else "")
        lines.append("")
        lines.append(
            f"{index}. {title} — {format_ton(lot.price_nano)} TON ({lot.marketplace})"
        )
        lines.append(
            f"   модель: {attr_name(lot.model) or 'неизвестна'} · "
            f"фон: {attr_name(lot.backdrop) or 'не указан'}"
        )
        lines.append(
            f"   floor модели: {_floor_text(hit.assessment.model_floor_nano)} · "
            f"floor фона: {_floor_text(hit.assessment.backdrop_floor_nano)}"
        )
        if hit.reasons:
            lines.append("   причины: " + "; ".join(hit.reasons))
        if hit.assessment.curated_monochrome:
            lines.append("   монохром: @gifts_monochrome (ручная подборка)")
        elif hit.assessment.monochrome:
            lines.append("   монохром: цвет иконки (приближённо)")
    lines.append("")
    lines.append("Ограничения: " + " ".join(SCAN_LIMITATIONS))
    lines.append(f"⚠️ {SCAN_DISCLAIMER}")
    text = "\n".join(lines)
    buttons = tuple(buttons_for_lots([hit.lot for hit in result.hits]))
    return Reply(text=text, buttons=buttons)


def format_scan_hit(hit: ScanHit) -> Reply:
    """Одно уведомление о находке для фонового цикла (текст + кнопка t.me/nft)."""
    lot = hit.lot
    title = lot.collection + (f" #{lot.number}" if lot.number is not None else "")
    lines = [
        f"🔎 Находка на {lot.marketplace}",
        f"Подарок: {title}",
        f"Модель: {attr_name(lot.model) or 'неизвестна'}",
        f"Фон: {attr_name(lot.backdrop) or 'не указан'}",
        f"Маркет: {lot.marketplace}",
        f"Цена: {format_ton(lot.price_nano)} TON",
        f"Floor модели: {_floor_text(hit.assessment.model_floor_nano)}",
        f"Floor фона: {_floor_text(hit.assessment.backdrop_floor_nano)}",
    ]
    if hit.assessment.model_floor_discount_percent is not None:
        lines.append(
            "Скидка от floor модели: "
            f"{format_discount_percent(hit.assessment.model_floor_discount_percent)}%"
        )
    if hit.assessment.backdrop_floor_discount_percent is not None:
        lines.append(
            "Скидка от floor фона: "
            f"{format_discount_percent(hit.assessment.backdrop_floor_discount_percent)}%"
        )
    if hit.reasons:
        lines.append("Почему находка:")
        lines.extend(f"— {reason}" for reason in hit.reasons)
    if hit.assessment.curated_monochrome:
        lines.append("Монохром: @gifts_monochrome (ручная подборка)")
    elif hit.assessment.monochrome:
        lines.append("Монохром: цвет иконки (приближённо)")
    lines.append("")
    lines.append("Ограничения: " + " ".join(SCAN_LIMITATIONS))
    lines.append("⚠️ " + _SCAN_DISCLAIMER_TEMPLATE.format(market=lot.marketplace))
    button = lot_button(lot)
    return Reply(text="\n".join(lines), buttons=(button,) if button else ())
