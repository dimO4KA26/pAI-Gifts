"""Bounded descending pages in the existing worker; local-only owner history."""

from __future__ import annotations

import logging
import threading
from dataclasses import replace
from datetime import datetime, timezone
from typing import Optional

from bot.services.common import NowProvider, utc_now
from bot.services.sales_analysis import analyze_sales
from bot.services.ton_units import format_ton
from bot.sources.base import SalesSource
from bot.sources.exceptions import SourceNotReady, SourceParseError
from bot.sources.ton_address import normalize_ton_address
from bot.storage.database import FilterStorage, SalesCheckpoint

logger = logging.getLogger(__name__)


def _utc(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


class SalesCollector:
    def __init__(self, source: SalesSource, storage: FilterStorage, *,
                 now_provider: NowProvider = utc_now, max_pages: int = 1) -> None:
        if type(max_pages) is not int or not 1 <= max_pages <= 10:
            raise ValueError("sales max_pages must be an integer from 1 to 10")
        self._source = source
        self._storage = storage
        self._now = now_provider
        self._max_pages = max_pages
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.set_stop_event(self._stop)

    def set_stop_event(self, event: threading.Event) -> None:
        self._stop = event
        setter = getattr(self._source, "set_stop_event", None)
        if callable(setter):
            setter(event)

    def stop(self) -> None:
        self._stop.set()
        interrupt = getattr(self._source, "interrupt", None)
        if callable(interrupt):
            interrupt()

    def sync_once(self) -> int:
        if self._stop.is_set() or not self._lock.acquire(blocking=False):
            return 0
        processed = 0
        try:
            now = int(self._now().timestamp())
            checkpoint = self._storage.get_sales_checkpoint("toncenter")
            if checkpoint is None or checkpoint.complete or checkpoint.watermark is None:
                watermark = 0
                if checkpoint is not None:
                    watermark = checkpoint.watermark
                    if watermark is None:
                        watermark = checkpoint.window_end if checkpoint.complete else 0
                horizon = max(watermark, now-300, 0)
                if checkpoint is None:
                    start = max(0, horizon-86400)
                elif checkpoint.watermark is None:
                    # An ascending cursor cannot be reused with descending sort.
                    # Replay its full lower range; sales dedup makes this safe.
                    start = min(checkpoint.window_start, horizon)
                else:
                    start = max(0, watermark-600)
                checkpoint = SalesCheckpoint("toncenter", start, horizon,
                                             None, False,
                                              checkpoint.updated_at if checkpoint else 0,
                                              watermark=watermark)
                # Freeze bounds even on first GET failure; never skip a partial tail.
                self._storage.save_sales_page((), checkpoint, now=now)
            cursors = {checkpoint.cursor} if checkpoint.cursor is not None else set()
            for _ in range(self._max_pages):
                if self._stop.is_set():
                    break
                page = self._source.fetch_sales(start_utime=checkpoint.window_start,
                                               end_utime=checkpoint.window_end,
                                               cursor=checkpoint.cursor, limit=100,
                                               wait_until_ready=False)
                if self._stop.is_set():
                    break
                if ((page.next_cursor is not None and page.next_cursor in cursors)
                        or page.action_count == 100 and not page.next_cursor):
                    raise SourceParseError("TON Center: cursor did not progress")
                # Use ALL raw times, never the min or only the accepted TON sales.
                # Follow equality to retain distinct identities across page ties.
                complete = (page.next_cursor is None or page.newest_utime is not None
                            and page.newest_utime < checkpoint.window_start)
                saved = replace(checkpoint, cursor=None if complete else page.next_cursor,
                                complete=complete, updated_at=now, last_error=None,
                                watermark=checkpoint.window_end if complete else checkpoint.watermark)
                self._storage.save_sales_page(page.sales, saved, now=now)
                processed += len(page.sales)
                checkpoint = saved
                if complete:
                    break
                cursors.add(page.next_cursor)
            return processed
        except SourceNotReady:
            # Not an empty successful page and not an error: leave cursor,
            # last success and actual provider error untouched for next cycle.
            return processed
        except Exception as exc:  # history must never prevent delivery of alerts
            category = type(exc).__name__
            logger.warning("on-chain history page failed: %s", category)
            try:
                self._storage.record_sales_error("toncenter", category)
            except Exception:
                logger.warning("could not save on-chain history error")
            return processed
        finally:
            self._lock.release()

    def status_text(self) -> str:
        checkpoint = self._storage.get_sales_checkpoint("toncenter")
        if checkpoint is None:
            return "Сбор TON Center включён; первая страница ещё не получена."
        now = int(self._now().timestamp())
        watermark = (_utc(checkpoint.watermark) if checkpoint.watermark else "ещё нет")
        result = (f"Сбор TON Center включён; локальный диапазон {_utc(checkpoint.window_start)} — "
                  f"{_utc(checkpoint.window_end)}; "
                  f"{'диапазон прочитан' if checkpoint.complete else 'пагинация не завершена'}; "
                  f"watermark: {watermark}.")
        if checkpoint.watermark:
            result += f" Отставание watermark: {max(0, now-checkpoint.watermark)} с."
        if checkpoint.updated_at:
            result += f" Последняя страница: {_utc(checkpoint.updated_at)}."
        if checkpoint.last_error:
            result += f" Последняя ошибка: {checkpoint.last_error}."
        return result


class SalesService:
    def __init__(self, storage: FilterStorage, collector: Optional[SalesCollector] = None, *,
                 now_provider: NowProvider = utc_now) -> None:
        self._storage = storage
        self._collector = collector
        self._now = now_provider

    def history(self, args: str) -> str:
        address = normalize_ton_address(args)
        if address is None:
            return "Использование: /sales <адрес NFT>. Нужен mainnet raw или friendly TON адрес с верной checksum."
        try:
            now = int(self._now().timestamp())
            sales = self._storage.list_sales(address, now=now)
            result = analyze_sales(sales, address, now=now)
            lines = ["On-chain история: TON Center v3", f"NFT: {address}"]
            if not result.count:
                lines.append("Нет данных по этому NFT в сохранённой выборке; это не означает отсутствия продаж.")
            else:
                lines.extend([
                    f"Покупок в выборке: {result.count}",
                    f"Первая: {_utc(result.earliest_at)}; последняя: {_utc(result.latest_at)}",
                    f"Наблюдавшиеся цены: минимум {format_ton(result.min_price_nano)} TON; "
                    f"медиана {format_ton(result.median_price_nano)} TON.",
                ])
                markets = sorted({s.marketplace for s in sales if s.marketplace})
                lines.append("Рынок: " + (", ".join(markets) if markets else "неизвестен"))
            lines.append(self._collector.status_text() if self._collector is not None
                         else "Сбор TON Center выключен; показана только локальная история.")
            lines.extend([
                "Только точный адрес NFT, не сходство атрибутов. Это не история всех маркетов: "
                "feed включает и другие NFT, off-chain сделки не покрывает.",
                "Стартовая глубина 24 ч; хранение до 30 суток, максимум 10000 записей глобально. "
                "Индексация может запаздывать; полнота и возможность догнать feed не гарантированы.",
                "Комиссии и расходы не подтверждены: чистый результат неизвестен. "
                "/deal и /scan — цены объявлений; эта история в их оценку пока не включена.",
            ])
            return "\n".join(lines)
        except Exception:
            logger.exception("local sales history unavailable")
            return "История TON Center временно недоступна; чистый результат неизвестен."
