"""Bounded public TON Center v3 actions, without API keys or accounts.

One request per call; failures retry only on the next scheduler cycle.
No metadata URLs or wallet identities are followed or retained.
"""

from __future__ import annotations

import json
import math
import threading
import time
from email.utils import parsedate_to_datetime
from typing import Callable, Optional

import httpx

from .exceptions import SourceError, SourceHTTPError, SourceNetworkError, SourceNotReady, SourceParseError
from .models import CompletedSale, SalesPage
from .ton_address import normalize_ton_address

URL = "https://toncenter.com/api/v3/actions"
MAX_BODY_BYTES = 4_000_000


def _text(value, field: str) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > 256
            or any(ord(c) < 32 for c in value)):
        raise SourceParseError(f"TON Center: invalid {field}")
    return value


def _sale(action) -> Optional[CompletedSale]:
    if not isinstance(action, dict) or not isinstance(action.get("type"), str):
        raise SourceParseError("TON Center: invalid action")
    if action["type"] != "nft_purchase":
        return None
    if type(action.get("success")) is not bool:
        raise SourceParseError("TON Center: invalid purchase success")
    if not action["success"]:
        return None
    finality = action.get("finality")
    if finality in ("pending", "confirmed"):
        return None
    if finality != "finalized":
        raise SourceParseError("TON Center: unknown purchase finality")
    details = action.get("details")
    if not isinstance(details, dict) or details.get("is_purchase") is not True:
        raise SourceParseError("TON Center: inconsistent purchase")
    # Current classifier derives purchases from TON sale contracts/TON bids.
    # Explicit payment-asset extensions are not silently interpreted as TON.
    if (details.get("currency") not in (None, "TON")
            or any(details.get(key) is not None for key in (
                "jetton_master", "jetton", "payment_asset", "payment_jetton",
            ))):
        return None
    price = details.get("price")
    if isinstance(price, str) and price.isascii() and price.isdigit() and len(price) <= 19:
        price = int(price)
    if type(price) is not int or not 0 < price < 2**63:
        raise SourceParseError("TON Center: invalid purchase price")
    address = normalize_ton_address(details.get("nft_item"))
    collection = details.get("nft_collection")
    if collection is not None:
        collection = normalize_ton_address(collection)
        if collection is None:
            raise SourceParseError("TON Center: invalid collection address")
    when = action.get("trace_end_utime")
    if address is None:
        raise SourceParseError("TON Center: invalid NFT or purchase time")
    market = details.get("marketplace")
    if market is not None:
        market = _text(market, "marketplace")
    return CompletedSale(
        source="toncenter", trace_id=_text(action.get("trace_id"), "trace_id"),
        action_id=_text(action.get("action_id"), "action_id"),
        nft_address=address, price_nano=price, occurred_at=when,
        collection_address=collection, marketplace=market,
    )


class ToncenterSource:
    def __init__(
        self, *, client: Optional[httpx.Client] = None,
        clock: Optional[Callable[[], float]] = None,
        wall_clock: Optional[Callable[[], float]] = None,
        stop_event: Optional[threading.Event] = None,
        wait: Optional[Callable[[float], bool]] = None,
    ) -> None:
        self._client = client if client is not None else httpx.Client()
        self._owns_client = client is None
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock or time.time
        self._stop = stop_event if stop_event is not None else threading.Event()
        self._wait = wait
        self._lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._not_before = 0.0
        self._closed = False

    def set_stop_event(self, event: threading.Event) -> None:
        self._stop = event

    def interrupt(self) -> None:
        self._stop.set()
        with self._close_lock:
            if not self._closed:
                self._closed = True
                if self._owns_client:
                    self._client.close()

    def close(self) -> None:
        self.interrupt()

    def _retry_delay(self, value: Optional[str]) -> float:
        try:
            delay = float(value) if value is not None else 60.0
        except ValueError:
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    return 60.0
                delay = date.timestamp() - self._wall_clock()
            except (TypeError, ValueError, OverflowError):
                return 60.0
        return max(0.0, delay) if math.isfinite(delay) else 60.0

    def fetch_sales(
        self, *, start_utime: int, end_utime: int,
        cursor: Optional[str] = None, limit: int = 100,
        wait_until_ready: bool = True,
    ) -> SalesPage:
        if (type(start_utime) is not int or type(end_utime) is not int
                or not 0 <= start_utime <= end_utime <= 2**31 - 1
                or type(limit) is not int or not 1 <= limit <= 100):
            raise ValueError("invalid TON Center window or page limit")
        if cursor is not None and (not isinstance(cursor, str) or not cursor or len(cursor) > 4096):
            raise ValueError("invalid TON Center cursor")
        # Bounds are local only: TON Center's time-filtered route times out.
        params = {"action_type": "nft_purchase", "limit": limit, "sort": "desc"}
        if cursor is not None:
            params["cursor"] = cursor
        if not self._lock.acquire(blocking=wait_until_ready):
            raise SourceNotReady("TON Center: request in progress")
        try:
            delay = self._not_before - self._clock()
            if not wait_until_ready and delay > 0:
                raise SourceNotReady("TON Center: cooldown active")
            while delay > 0:
                # Chunk huge server delays to keep Event.wait within platform bounds.
                if self._stop.is_set() or (self._wait or self._stop.wait)(min(delay, 3600.0)):
                    raise SourceError("TON Center: stopped")
                delay = self._not_before - self._clock()
            if self._closed or self._stop.is_set():
                raise SourceError("TON Center: stopped")
            self._not_before = self._clock() + 1.0
            try:
                with self._client.stream(
                    "GET", URL, params=params, timeout=15.0, follow_redirects=False,
                    headers={"User-Agent": "pai-gifts/0.1"},
                ) as response:
                    if response.status_code in (429, 503):
                        self._not_before = max(
                            self._not_before,
                            self._clock() + self._retry_delay(response.headers.get("Retry-After")),
                        )
                    if response.status_code != 200:
                        raise SourceHTTPError(response.status_code, URL)
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_BODY_BYTES:
                            raise SourceParseError("TON Center: response too large")
            except httpx.HTTPError as exc:
                raise SourceNetworkError("TON Center: network unavailable") from exc
            try:
                data = json.loads(body)
            except (ValueError, UnicodeError) as exc:
                raise SourceParseError("TON Center: invalid JSON") from exc
            actions = data.get("actions") if isinstance(data, dict) else None
            if not isinstance(actions, list) or len(actions) > limit:
                raise SourceParseError("TON Center: invalid actions page")
            next_cursor = data.get("next_cursor")
            if next_cursor == "":
                next_cursor = None
            if next_cursor is not None and (not isinstance(next_cursor, str) or len(next_cursor) > 4096):
                raise SourceParseError("TON Center: invalid cursor")
            if (next_cursor == cursor and cursor is not None
                    or len(actions) == limit and not next_cursor):
                raise SourceParseError("TON Center: non-progressing or missing cursor")
            times = []
            sales = []
            for action in actions:
                when = action.get("trace_end_utime") if isinstance(action, dict) else None
                if type(when) is not int or not 0 <= when <= 2**31 - 1:
                    raise SourceParseError("TON Center: invalid action time")
                times.append(when)
                # Validate even out-of-range purchases; no partial page success.
                sale = _sale(action)
                if sale is not None and start_utime <= when <= end_utime:
                    sales.append(sale)
            return SalesPage(tuple(sales), next_cursor, len(actions),
                             min(times) if times else None, max(times) if times else None)
        finally:
            self._lock.release()
