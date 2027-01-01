"""Источник данных Thermos (Thermos Proxy API 1.1.0, бета) на httpx.

Бесплатно, без admin-методов. Реализует общий интерфейс ``GiftSource``.
Не использует Telegram и не знает про логику бота.

Надёжность (см. требования задачи 3):
- пауза не меньше ``min_pause_seconds`` (по умолчанию 1.0 с) между запросами;
- таймаут, ограниченные повторы с растущей паузой на 429, 5xx и сетевые сбои;
- уважение заголовка Retry-After;
- понятные собственные исключения (без молчаливого проглатывания и выдумки);
- кэш списка коллекций и атрибутов коллекции в памяти с TTL.

clock/sleep инжектируются для быстрых тестов (по умолчанию time.monotonic/time.sleep).
"""

from __future__ import annotations

import json
import logging
import math
import time
import threading
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Optional
from urllib.parse import quote

import httpx

from .base import GiftSource, Ordering, SearchFilters
from .exceptions import (
    SourceConfigError,
    SourceError,
    SourceHTTPError,
    SourceNetworkError,
    SourceParseError,
)
from .models import (
    Attribute,
    BuyOrderLevel,
    BuyOrderResult,
    BuyOrderTop,
    Collection,
    CollectionAttributes,
    Lot,
    SearchResult,
)
from .parsing import (
    as_text,
    decode_json,
    parse_attribute,
    parse_collection_attribute,
    parse_float_lenient,
    parse_int_lenient,
    parse_nanotons_strict,
)

DEFAULT_BASE_URL = "https://proxy.thermos.gifts"
DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_MIN_PAUSE_SECONDS = 1.0
DEFAULT_BACKOFF_BASE_SECONDS = 1.0
DEFAULT_COLLECTIONS_TTL_SECONDS = 300.0
DEFAULT_ATTRIBUTES_TTL_SECONDS = 300.0
# Потолок для заголовка Retry-After: больше этого не ждём (защита от мусора).
RETRY_AFTER_MAX_SECONDS = 300.0
USER_AGENT = "pai-gifts/0.1 (+https://github.com/dimO4KA26/pAI-Gifts)"

logger = logging.getLogger(__name__)


class ThermosSource(GiftSource):
    """Источник данных Thermos."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        auth_key: Optional[str] = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        min_pause_seconds: float = DEFAULT_MIN_PAUSE_SECONDS,
        backoff_base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
        collections_cache_ttl: float = DEFAULT_COLLECTIONS_TTL_SECONDS,
        attributes_cache_ttl: float = DEFAULT_ATTRIBUTES_TTL_SECONDS,
        client: Optional[httpx.Client] = None,
        clock: Optional[Callable[[], float]] = None,
        wall_clock: Optional[Callable[[], float]] = None,
        sleep: Optional[Callable[[float], None]] = None,
        stop_event: Optional[threading.Event] = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        # X-Auth-Key берётся ТОЛЬКО из переданных настроек. Не хардкодим, не требуем.
        self._auth_key = auth_key
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._min_pause_seconds = min_pause_seconds
        self._backoff_base_seconds = backoff_base_seconds
        self._clock = clock if clock is not None else time.monotonic
        self._wall_clock = wall_clock if wall_clock is not None else time.time
        # Own a complete retry sequence, not just a future start reservation.
        # Otherwise a concurrent caller can pass the rate gate before a slow
        # in-flight response announces its Retry-After.
        self._request_lock = threading.RLock()
        self._retry_not_before: Optional[float] = None
        self._cache_lock = threading.Lock()
        # Отдельный lock не даёт close() закрыть client во время активного
        # HTTP-вызова. Длинные паузы по умолчанию ждут через Event.wait().
        self._client_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._interrupted = False
        self._sleep = sleep
        self._stop_event = stop_event if stop_event is not None else threading.Event()

        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            self._client = httpx.Client(
                base_url=self._base_url,
                timeout=timeout_seconds,
                follow_redirects=True,
            )
            self._owns_client = True

        # Кэш списка коллекций (одно значение) и атрибутов (по имени коллекции).
        self._collections_cache: tuple[Optional[list[Collection]], Optional[float]] = (
            None,
            None,
        )
        self._collections_ttl = collections_cache_ttl
        self._attributes_cache: dict[str, tuple[CollectionAttributes, float]] = {}
        self._attributes_ttl = attributes_cache_ttl

        self._last_request_at: Optional[float] = None

    # -- управление жизненным циклом ------------------------------------------------

    def set_stop_event(self, event: threading.Event) -> None:
        """Подключить общий признак остановки бота к паузам источника."""
        self._stop_event = event

    def _close_client(self) -> None:
        with self._close_lock:
            self._client.close()

    def interrupt(self) -> None:
        """Прервать shutdown-ожидания, не ожидая активный HTTP-вызов.

        Обычный ``close()`` ждёт активный request. При остановке бота нужно
        наоборот закрыть owned client немедленно: stop-event прерывает паузы,
        а закрытие transport помогает завершить активный network wait.
        Внешний client, переданный вызывающему, не закрываем.
        """
        self._interrupted = True
        self._stop_event.set()
        if self._owns_client:
            try:
                self._close_client()
            except Exception:  # noqa: BLE001 — interrupt не должен ронять shutdown
                self._interrupted = False
                logger.exception("не удалось закрыть HTTP client при остановке")

    def close(self) -> None:
        self._stop_event.set()
        if self._owns_client:
            if self._interrupted:
                # interrupt уже закрыл client; не ждём повторно активный request.
                return
            # Ждём активного HTTP-вызова, а не закрываем client посреди него.
            with self._client_lock:
                self._close_client()

    def __enter__(self) -> "ThermosSource":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- низкоуровневые запросы -----------------------------------------------------

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if self._auth_key:
            headers["X-Auth-Key"] = self._auth_key
        return headers

    def _wait_before_request(
        self,
        retry_after: Optional[float],
        attempt: int,
        retry_after_received_at: Optional[float] = None,
    ) -> None:
        """Выдержать паузу, измеряя Retry-After от получения ответа 429."""
        with self._request_lock:
            if self._stop_event.is_set():
                raise SourceNetworkError("запрос прерван остановкой бота")
            now = self._clock()
            regular_wait = self._min_pause_seconds
            if attempt > 0:
                regular_wait = max(
                    regular_wait,
                    self._backoff_base_seconds * (2 ** (attempt - 1)),
                )
            remaining = 0.0
            if self._last_request_at is not None:
                remaining = regular_wait - (now - self._last_request_at)
            if self._retry_not_before is not None:
                remaining = max(remaining, self._retry_not_before - now)

            if retry_after is not None:
                # Важно: время медленного ответа не вычитается из Retry-After. Отсчёт
                # начинается в момент получения ответа, а не начала запроса.
                received_at = (
                    retry_after_received_at
                    if retry_after_received_at is not None
                    else now
                )
                retry_remaining = retry_after - (now - received_at)
                remaining = max(remaining, retry_remaining)

            if remaining > 0:
                if self._sleep is not None:
                    # Инжектированный sleep нужен для мгновенных тестов с часами.
                    self._sleep(remaining)
                elif self._stop_event.wait(remaining):
                    raise SourceNetworkError("запрос прерван остановкой бота")
            if self._stop_event.is_set():
                raise SourceNetworkError("запрос прерван остановкой бота")
            self._last_request_at = self._clock()

    @staticmethod
    def _parse_retry_after(response: httpx.Response, *, now: Optional[float] = None) -> Optional[float]:
        value = response.headers.get("Retry-After")
        if value is None:
            return None
        text = value.strip()
        try:
            seconds = float(text)
        except ValueError:
            try:
                deadline = parsedate_to_datetime(text)
                if deadline.tzinfo is None:
                    deadline = deadline.replace(tzinfo=timezone.utc)
                seconds = max(0.0, deadline.timestamp() - (time.time() if now is None else now))
            except (ValueError, TypeError, OverflowError):
                return None
        # Защита от мусора в заголовке: NaN, бесконечность и отрицательные
        # значения отклоняем, слишком большие — ограничиваем разумным потолком.
        if not math.isfinite(seconds) or seconds < 0:
            return None
        return min(seconds, RETRY_AFTER_MAX_SECONDS)

    def _request(
        self, method: str, path: str, json_body: Optional[dict[str, Any]] = None
    ) -> httpx.Response:
        # Manual commands and automatic rules share the same rate/cooldown.
        # interrupt() never needs this lock, so shutdown can still wake waits.
        with self._request_lock:
            return self._request_serialized(method, path, json_body)

    def _request_serialized(
        self, method: str, path: str, json_body: Optional[dict[str, Any]] = None
    ) -> httpx.Response:
        """Один HTTP-запрос с паузой, таймаутом и ограниченными повторами.

        Повторяет при 429, 5xx и временных сбоях сети/таймаута, уважая Retry-After.
        На исчерпании повторов поднимает SourceHTTPError / SourceNetworkError.
        Постоянные 4xx (не 429) сразу поднимают SourceHTTPError без повторов.
        """
        url = self._base_url + path
        headers = self._headers()
        content = None
        if json_body is not None:
            content = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        attempt = 0
        retry_after: Optional[float] = None
        retry_after_received_at: Optional[float] = None
        while True:
            self._wait_before_request(
                retry_after, attempt, retry_after_received_at
            )
            try:
                with self._client_lock:
                    response = self._client.request(
                        method, url, content=content, headers=headers
                    )
                response_received_at = self._clock()
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt < self._max_retries:
                    attempt += 1
                    retry_after = None
                    retry_after_received_at = None
                    continue
                raise SourceNetworkError(
                    f"сбой сети/таймаут при запросе {method} {url}: {exc}"
                ) from exc
            except RuntimeError as exc:
                if self._stop_event.is_set():
                    raise SourceNetworkError(
                        f"запрос прерван остановкой бота: {exc}"
                    ) from exc
                raise

            if self._stop_event.is_set():
                raise SourceNetworkError("запрос прерван остановкой бота")
            status = response.status_code
            if 200 <= status < 300:
                return response
            if status == 429 or 500 <= status < 600:
                retry_after = self._parse_retry_after(response, now=self._wall_clock())
                retry_after_received_at = response_received_at
                if retry_after is not None:
                    # Keep server cooldown even when this call has no retries
                    # left: the next endpoint must not bypass the deadline.
                    deadline = response_received_at + retry_after
                    self._retry_not_before = max(self._retry_not_before or deadline, deadline)
                if attempt < self._max_retries:
                    attempt += 1
                    continue
                raise SourceHTTPError(
                    status, url=url, body=response.text[:500]
                )
            # Прочие 4xx — не повторяем.
            raise SourceHTTPError(status, url=url, body=response.text[:500])

    def _request_json(
        self, method: str, path: str, json_body: Optional[dict[str, Any]] = None
    ) -> Any:
        response = self._request(method, path, json_body)
        return decode_json(response.content, url=path)

    # -- разбор лота ---------------------------------------------------------------

    def _parse_lot(self, item: Any) -> Lot:
        if not isinstance(item, dict):
            raise SourceParseError(
                f"лот не является объектом JSON, получен {type(item).__name__}"
            )
        marketplace = as_text(item.get("marketplace"))
        if not marketplace:
            raise SourceParseError("у лота нет обязательного поля marketplace")
        external_id = as_text(item.get("external_id"))
        if not external_id:
            raise SourceParseError("у лота нет обязательного поля external_id")
        collection = as_text(item.get("collection"))
        if not collection:
            raise SourceParseError("у лота нет обязательного поля collection")

        try:
            price_nano = parse_nanotons_strict(item.get("price"))
        except SourceParseError as exc:
            raise SourceParseError(
                f"лот {marketplace}/{external_id}: {exc}"
            ) from exc

        return Lot(
            marketplace=marketplace,
            external_id=external_id,
            collection=collection,
            price_nano=price_nano,
            model=parse_attribute(item.get("model")),
            backdrop=parse_attribute(item.get("backdrop")),
            symbol=parse_attribute(item.get("symbol")),
            number=parse_int_lenient(item.get("number")),
            unlock_date=as_text(item.get("unlock_date")),
            image_url=as_text(item.get("image_url")),
            lottie_url=as_text(item.get("lottie_url")),
            rarity_score=parse_float_lenient(item.get("rarity_score")),
            emoji_id=as_text(item.get("emoji_id")),
            address=as_text(item.get("address")),
        )

    # -- методы интерфейса ---------------------------------------------------------

    def search_lots(self, filters: SearchFilters) -> SearchResult:
        body = self._build_search_body(filters)
        data = self._request_json("POST", "/api/v1/gifts", body)
        if not isinstance(data, dict):
            raise SourceParseError(
                f"ответ поиска не является объектом JSON, получен {type(data).__name__}"
            )
        items_raw = data.get("items")
        if items_raw is None:
            raise SourceParseError("в ответе поиска нет обязательного поля items")
        if not isinstance(items_raw, list):
            raise SourceParseError(
                f"поле items не список, а {type(items_raw).__name__}"
            )

        lots = [self._parse_lot(it) for it in items_raw]

        # Запрошенные маркеты уходят в POST /api/v1/gifts именно полем
        # "markets" (см. _build_search_body). Но источник/кэш может прислать
        # лишнее, поэтому дополнительно отбрасываем чужие маркеты локально:
        # для markets=["PORTALS"] в выдаче не останется лотов других площадок.
        requested_markets: list[str] = []
        if filters.markets:
            requested_markets = list(filters.markets)
        elif filters.marketplace:
            requested_markets = [filters.marketplace]
        if requested_markets:
            allowed = {name.strip().casefold() for name in requested_markets if name.strip()}
            if allowed:
                lots = [
                    lot for lot in lots if lot.marketplace.strip().casefold() in allowed
                ]

        # API не гарантирует строгого порядка по цене между маркетами,
        # поэтому пересортировываем локально.
        if filters.ordering is Ordering.PRICE_ASC:
            lots.sort(key=lambda lot: lot.price_nano)
        elif filters.ordering is Ordering.PRICE_DESC:
            lots.sort(key=lambda lot: lot.price_nano, reverse=True)

        count = parse_int_lenient(data.get("count"))
        if count is None:
            count = len(lots)
        return SearchResult(
            items=lots,
            count=count,
            page=parse_int_lenient(data.get("page")),
            pages=parse_int_lenient(data.get("pages")),
        )

    @staticmethod
    def _build_search_body(filters: SearchFilters) -> dict[str, Any]:
        for name, value in (("page", filters.page), ("per_page", filters.per_page)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise SourceConfigError(f"{name} должен быть целым числом, получено {value!r}")
        if filters.page < 1:
            raise SourceConfigError(f"page должен быть не меньше 1, получено {filters.page}")
        if not 1 <= filters.per_page <= 20:
            raise SourceConfigError(
                f"per_page должен быть от 1 до 20, получено {filters.per_page}"
            )
        body: dict[str, Any] = {
            "page": filters.page,
            "per_page": filters.per_page,
        }
        if filters.ordering is not None:
            body["ordering"] = filters.ordering.value
        if filters.query:
            body["query"] = filters.query
        if filters.collection:
            body["collections"] = [filters.collection]
        if filters.model:
            body["models"] = [filters.model]
        if filters.backdrop:
            body["backdrops"] = [filters.backdrop]
        if filters.symbol:
            body["symbols"] = [filters.symbol]
        if filters.markets:
            body["markets"] = list(filters.markets)
        elif filters.marketplace:
            body["markets"] = [filters.marketplace]
        if filters.number is not None:
            body["number"] = filters.number
        if filters.price_min is not None or filters.price_max is not None:
            if filters.price_min is None or filters.price_max is None:
                raise SourceConfigError(
                    "для фильтра цены нужны обе границы сразу: price_min и price_max"
                )
            if filters.price_min > filters.price_max:
                raise SourceConfigError(
                    "нижняя граница цены больше верхней: "
                    f"price_min={filters.price_min} > price_max={filters.price_max}"
                )
            body["price_range"] = {
                "min": str(filters.price_min),
                "max": str(filters.price_max),
            }
        return body

    def get_lot(self, marketplace: str, external_id: str) -> Lot:
        if not marketplace or not external_id:
            raise SourceConfigError(
                "для получения лота нужны marketplace и external_id"
            )
        path = (
            "/api/v1/gifts/"
            f"{quote(marketplace, safe='')}/{quote(external_id, safe='')}"
        )
        data = self._request_json("GET", path)
        if not isinstance(data, dict):
            raise SourceParseError(
                f"ответ карточки лота не является объектом JSON: {type(data).__name__}"
            )
        gift = data.get("gift")
        if not isinstance(gift, dict):
            raise SourceParseError("в ответе карточки лота нет обязательного объекта gift")
        return self._parse_lot(gift)

    def list_collections(self) -> list[Collection]:
        with self._cache_lock:
            cached, stored_at = self._collections_cache
            if cached is not None and self._is_fresh(stored_at, self._collections_ttl):
                return cached
        data = self._request_json("GET", "/api/v1/collections")
        collections = self._parse_collections(data)
        with self._cache_lock:
            self._collections_cache = (collections, self._clock())
        return collections

    def _parse_collections(self, data: Any) -> list[Collection]:
        if isinstance(data, dict):
            for key in ("collections", "items", "data"):
                if isinstance(data.get(key), list):
                    data = data[key]
                    break
            else:
                raise SourceParseError(
                    "ответ списка коллекций не содержит списка коллекций"
                )
        if not isinstance(data, list):
            raise SourceParseError(
                f"ответ списка коллекций не является списком: {type(data).__name__}"
            )
        # Живой элемент списка (проверено ревьюером на реальном API):
        # {"name": "Evil Eye", "image_url": "https://...",
        #  "stats": {"count": 1758, "floor": "15000000000"}, "id": "..."}.
        result: list[Collection] = []
        for item in data:
            name = as_text(item.get("name") if isinstance(item, dict) else item)
            if not name:
                raise SourceParseError("у коллекции нет обязательного имени")
            thumbnail_url: Optional[str] = None
            gifts_count: Optional[int] = None
            floor_nano: Optional[int] = None
            if isinstance(item, dict):
                thumbnail_url = as_text(item.get("image_url"))
                stats = item.get("stats")
                if isinstance(stats, dict):
                    gifts_count = parse_int_lenient(stats.get("count"))
                    floor_raw = stats.get("floor")
                    if floor_raw is not None:
                        try:
                            floor_nano = parse_nanotons_strict(floor_raw)
                        except SourceParseError as exc:
                            raise SourceParseError(
                                f"коллекция {name}: некорректный floor — {exc}"
                            ) from exc
            result.append(
                Collection(
                    name=name,
                    thumbnail_url=thumbnail_url,
                    gifts_count=gifts_count,
                    floor_nano=floor_nano,
                )
            )
        return result

    def get_collection_attributes(self, collection_name: str) -> CollectionAttributes:
        if not collection_name:
            raise SourceConfigError("для атрибутов коллекции нужно её имя")
        cache_key = collection_name.lower()
        with self._cache_lock:
            cached_entry = self._attributes_cache.get(cache_key)
            if cached_entry is not None and self._is_fresh(
                cached_entry[1], self._attributes_ttl
            ):
                return cached_entry[0]

        path = "/api/v1/collections/" + quote(collection_name, safe="")
        data = self._request_json("GET", path)
        attrs = self._parse_collection_attributes(data, collection_name)
        with self._cache_lock:
            self._attributes_cache[cache_key] = (attrs, self._clock())
        return attrs

    @staticmethod
    def _parse_collection_attributes(
        data: Any, collection_name: str
    ) -> CollectionAttributes:
        """Разобрать живой ответ GET /api/v1/collections/{collection_name}.

        Реальная форма (проверено ревьюером на живом API):
        {"collection": {...}, "attributes": {"models": [...], "backdrops": [...],
        "symbols": [...]}} — списки атрибутов лежат внутри объекта attributes.
        Если attributes отсутствует или не объект — это ошибка формата,
        а не повод молча вернуть пустые списки.
        """
        if not isinstance(data, dict):
            raise SourceParseError(
                f"ответ атрибутов коллекции не является объектом JSON: "
                f"{type(data).__name__}"
            )
        attributes = data.get("attributes")
        if not isinstance(attributes, dict):
            raise SourceParseError(
                "в ответе атрибутов коллекции нет обязательного объекта attributes "
                f"(получено: {type(attributes).__name__})"
            )
        return CollectionAttributes(
            name=collection_name,
            models=ThermosSource._parse_collection_attribute_list(
                attributes.get("models")
            ),
            backdrops=ThermosSource._parse_collection_attribute_list(
                attributes.get("backdrops")
            ),
            symbols=ThermosSource._parse_collection_attribute_list(
                attributes.get("symbols")
            ),
        )

    @staticmethod
    def _parse_attribute_list(value: Any) -> list[Attribute]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise SourceParseError(
                f"список атрибутов не является списком: {type(value).__name__}"
            )
        result: list[Attribute] = []
        for item in value:
            attr = parse_attribute(item)
            if attr is not None:
                result.append(attr)
        return result

    @staticmethod
    def _parse_collection_attribute_list(value: Any) -> list[Attribute]:
        """Справочник коллекции: дополнительные поля мягко (битое — None).

        Сохраняются живые поля API: rarity_per_mille, image_url (только
        валидный https://), stats.count, stats.floor (строго целые нанотоны)
        для моделей/символов и дополнительно RGB-цвета для фонов.
        """
        if value is None:
            return []
        if not isinstance(value, list):
            raise SourceParseError(
                f"список атрибутов не является списком: {type(value).__name__}"
            )
        result: list[Attribute] = []
        for item in value:
            attr = parse_collection_attribute(item)
            if attr is not None:
                result.append(attr)
        return result

    def get_best_buy_order(
        self,
        collection: str,
        model: Optional[str] = None,
        backdrop: Optional[str] = None,
        symbol: Optional[str] = None,
        markets: Optional[list[str]] = None,
        depth: int = 1,
    ) -> BuyOrderResult:
        if not collection:
            raise SourceConfigError(
                "для лучшей заявки на покупку нужна коллекция"
            )
        if (
            isinstance(depth, bool)
            or not isinstance(depth, int)
            or not (1 <= depth <= 10)
        ):
            raise SourceConfigError(
                f"глубина выборки depth должна быть целым числом от 1 до 10, "
                f"получено {depth!r}"
            )

        gift: dict[str, Any] = {"collection": collection}
        if model:
            gift["model"] = model
        if backdrop:
            gift["backdrop"] = backdrop
        if symbol:
            gift["symbol"] = symbol

        body: dict[str, Any] = {"gift": gift, "depth": depth}
        if markets:
            body["markets"] = list(markets)

        data = self._request_json("POST", "/api/v1/bid-orders/top", body)
        if not isinstance(data, dict):
            raise SourceParseError(
                f"ответ bid-orders/top не является объектом JSON: {type(data).__name__}"
            )

        # Поле top необязательное — его может не быть при пустом списке заявок.
        top_raw = data.get("top")
        top = self._parse_buy_order_top(top_raw) if top_raw is not None else None

        levels_raw = data.get("levels")
        if levels_raw is None:
            raise SourceParseError(
                "в ответе bid-orders/top нет обязательного поля levels"
            )
        if not isinstance(levels_raw, list):
            raise SourceParseError(
                f"поле levels не список: {type(levels_raw).__name__}"
            )
        levels = [
            lvl
            for lvl in (self._parse_buy_order_level(lv) for lv in levels_raw)
            if lvl is not None
        ]
        return BuyOrderResult(top=top, levels=levels)

    @staticmethod
    def _parse_buy_order_level(value: Any) -> Optional[BuyOrderLevel]:
        """Разобрать один уровень заявок.

        Живая форма (проверено ревьюером): {"price": "7850100000", "orders": 1,
        "available": 9, "marketplaces": ["MRKT"]}. Поля quantity в реальном API нет.
        """
        if value is None:
            return None
        if not isinstance(value, dict):
            raise SourceParseError(
                f"уровень заявки не является объектом JSON: {type(value).__name__}"
            )
        try:
            price_nano = parse_nanotons_strict(value.get("price"))
        except SourceParseError as exc:
            raise SourceParseError(f"уровень заявки: {exc}") from exc
        marketplaces: Optional[list[str]] = None
        marketplaces_raw = value.get("marketplaces")
        if isinstance(marketplaces_raw, list):
            marketplaces = [
                text
                for text in (as_text(entry) for entry in marketplaces_raw)
                if text
            ]
        return BuyOrderLevel(
            price_nano=price_nano,
            orders=parse_int_lenient(value.get("orders")),
            available=parse_int_lenient(value.get("available")),
            marketplaces=marketplaces,
        )

    @staticmethod
    def _parse_buy_order_top(value: Any) -> BuyOrderTop:
        """Разобрать верхнюю (лучшую) заявку.

        Живая форма (проверено ревьюером): {"external_id": ..., "marketplace":
        "MRKT", "collection": "Tama Gadget", "price": "7850100000",
        "price_min": "500000000", "available": 9, "is_transferable": true,
        "created_at": ..., "expires_at": ...}. Поля model/backdrop/symbol
        необязательны: если их нет — заявка на всю коллекцию (это важно
        для сравнения цен в задаче 5, поэтому поля сохраняются).
        """
        if not isinstance(value, dict):
            raise SourceParseError(
                f"верхняя заявка не является объектом JSON: {type(value).__name__}"
            )
        try:
            price_nano = parse_nanotons_strict(value.get("price"))
        except SourceParseError as exc:
            raise SourceParseError(f"верхняя заявка: {exc}") from exc
        price_min_nano: Optional[int] = None
        price_min_raw = value.get("price_min")
        if price_min_raw is not None:
            try:
                price_min_nano = parse_nanotons_strict(price_min_raw)
            except SourceParseError as exc:
                raise SourceParseError(f"верхняя заявка (price_min): {exc}") from exc
        is_transferable = value.get("is_transferable")
        if not isinstance(is_transferable, bool):
            is_transferable = None
        return BuyOrderTop(
            price_nano=price_nano,
            marketplace=as_text(value.get("marketplace")),
            collection=as_text(value.get("collection")),
            model=as_text(value.get("model")),
            backdrop=as_text(value.get("backdrop")),
            symbol=as_text(value.get("symbol")),
            external_id=as_text(value.get("external_id")),
            price_min_nano=price_min_nano,
            available=parse_int_lenient(value.get("available")),
            is_transferable=is_transferable,
            created_at=as_text(value.get("created_at")),
            expires_at=as_text(value.get("expires_at")),
        )

    # -- кэш ------------------------------------------------------------------------

    def _is_fresh(self, stored_at: Optional[float], ttl: float) -> bool:
        if stored_at is None:
            return False
        if ttl is None:
            return True
        return (self._clock() - stored_at) <= ttl

    def clear_cache(self) -> None:
        """Сбросить кэш коллекций и атрибутов (для тестов и принудительного обновления)."""
        self._collections_cache = (None, None)
        self._attributes_cache.clear()
