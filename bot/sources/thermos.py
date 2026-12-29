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
import time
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
    Collection,
    CollectionAttributes,
    Lot,
    SearchResult,
)
from .parsing import (
    as_text,
    decode_json,
    parse_attribute,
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
USER_AGENT = "pai-gifts/0.1 (+https://github.com/dimO4KA26/pAI-Gifts)"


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
        sleep: Optional[Callable[[float], None]] = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        # X-Auth-Key берётся ТОЛЬКО из переданных настроек. Не хардкодим, не требуем.
        self._auth_key = auth_key
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._min_pause_seconds = min_pause_seconds
        self._backoff_base_seconds = backoff_base_seconds
        self._clock = clock if clock is not None else time.monotonic
        self._sleep = sleep if sleep is not None else time.sleep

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

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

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

    def _wait_before_request(self, retry_after: Optional[float], attempt: int) -> None:
        """Выдержать паузу между запросами (и растущую при повторе/Retry-After)."""
        now = self._clock()
        if self._last_request_at is None:
            self._last_request_at = now
            return

        wait = self._min_pause_seconds
        if retry_after is not None:
            wait = max(wait, retry_after)
        if attempt > 0:
            # Растущая пауза: base * 2^(attempt-1).
            wait = max(wait, self._backoff_base_seconds * (2 ** (attempt - 1)))

        elapsed = now - self._last_request_at
        remaining = wait - elapsed
        if remaining > 0:
            self._sleep(remaining)
        self._last_request_at = self._clock()

    @staticmethod
    def _parse_retry_after(response: httpx.Response) -> Optional[float]:
        value = response.headers.get("Retry-After")
        if value is None:
            return None
        text = value.strip()
        try:
            return float(text)
        except ValueError:
            # Возможен HTTP-date — парсить не обязательно, игнорируем (вернём None).
            return None

    def _request(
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
        while True:
            self._wait_before_request(retry_after, attempt)
            try:
                response = self._client.request(
                    method, url, content=content, headers=headers
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt < self._max_retries:
                    attempt += 1
                    retry_after = None
                    continue
                raise SourceNetworkError(
                    f"сбой сети/таймаут при запросе {method} {url}: {exc}"
                ) from exc

            status = response.status_code
            if 200 <= status < 300:
                return response
            if status == 429 or 500 <= status < 600:
                if attempt < self._max_retries:
                    attempt += 1
                    retry_after = self._parse_retry_after(response)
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
        cached, stored_at = self._collections_cache
        if cached is not None and self._is_fresh(stored_at, self._collections_ttl):
            return cached
        data = self._request_json("GET", "/api/v1/collections")
        collections = self._parse_collections(data)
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
        result: list[Collection] = []
        for item in data:
            name = as_text(item.get("name") if isinstance(item, dict) else item)
            if not name:
                raise SourceParseError("у коллекции нет обязательного имени")
            thumbnail_url = (
                as_text(item.get("thumbnail_url")) if isinstance(item, dict) else None
            )
            gifts_count = (
                parse_int_lenient(item.get("gifts_count"))
                if isinstance(item, dict)
                else None
            )
            result.append(
                Collection(name=name, thumbnail_url=thumbnail_url, gifts_count=gifts_count)
            )
        return result

    def get_collection_attributes(self, collection_name: str) -> CollectionAttributes:
        if not collection_name:
            raise SourceConfigError("для атрибутов коллекции нужно её имя")
        cache_key = collection_name.lower()
        cached_entry = self._attributes_cache.get(cache_key)
        if cached_entry is not None and self._is_fresh(
            cached_entry[1], self._attributes_ttl
        ):
            return cached_entry[0]

        path = "/api/v1/collections/" + quote(collection_name, safe="")
        data = self._request_json("GET", path)
        attrs = self._parse_collection_attributes(data, collection_name)
        self._attributes_cache[cache_key] = (attrs, self._clock())
        return attrs

    @staticmethod
    def _parse_collection_attributes(
        data: Any, collection_name: str
    ) -> CollectionAttributes:
        if not isinstance(data, dict):
            raise SourceParseError(
                f"ответ атрибутов коллекции не является объектом JSON: "
                f"{type(data).__name__}"
            )
        return CollectionAttributes(
            name=collection_name,
            models=ThermosSource._parse_attribute_list(data.get("models")),
            backdrops=ThermosSource._parse_attribute_list(data.get("backdrops")),
            symbols=ThermosSource._parse_attribute_list(data.get("symbols")),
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
        if not (1 <= depth <= 10):
            raise SourceConfigError(
                f"глубина выборки depth должна быть от 1 до 10, получено {depth}"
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
        top = self._parse_buy_order_level(top_raw) if top_raw is not None else None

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
        return BuyOrderLevel(
            price_nano=price_nano, quantity=parse_int_lenient(value.get("quantity"))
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
