"""Тонкий асинхронный отправитель уведомлений владельцу (только send_message)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import math
import threading
from typing import Iterable, Optional

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.services.links import Button

logger = logging.getLogger(__name__)


class TelegramNotificationSender:
    def __init__(
        self,
        bot: Bot,
        owner_id: int,
        loop: asyncio.AbstractEventLoop,
        max_retries: int = 2,
        timeout_seconds: float = 10.0,
    ) -> None:
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds должен быть конечным числом больше 0")
        self._bot = bot
        self._owner_id = owner_id
        self._loop = loop
        self._max_retries = max_retries
        self._timeout_seconds = timeout_seconds
        self._pending: set[concurrent.futures.Future] = set()
        self._pending_tasks: set[asyncio.Task] = set()
        self._future_tasks: dict[concurrent.futures.Future, asyncio.Task] = {}
        self._task_futures: dict[asyncio.Task, concurrent.futures.Future] = {}
        self._pending_lock = threading.RLock()
        self._closing = False

    def _forget(self, future: concurrent.futures.Future) -> None:
        with self._pending_lock:
            self._pending.discard(future)
            task = self._future_tasks.get(future)
            if task is None or task.done():
                self._future_tasks.pop(future, None)
                if task is not None:
                    self._task_futures.pop(task, None)

    def send(self, text: str, buttons: tuple[Button, ...]) -> bool:
        """Отправить с ограниченным ожиданием результата в event loop.

        Timeout не означает успешную доставку: возвращается False, будущее
        отменяется, а лот остаётся новым. ``cancel_pending`` используется при
        остановке бота до закрытия HTTP-сессии.
        """
        registration: dict[str, object] = {}
        coroutine = self._send_tracked(text, buttons, registration)
        try:
            # Регистрация future и проверка closing должны быть атомарны
            # относительно cancel_pending(), иначе shutdown мог пропустить
            # только что созданную отправку.
            with self._pending_lock:
                if self._closing:
                    coroutine.close()
                    return False
                future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
                registration["future"] = future
                self._pending.add(future)
                task = registration.get("task")
                if isinstance(task, asyncio.Task):
                    self._future_tasks[future] = task
                    self._task_futures[task] = future
        except Exception:
            coroutine.close()
            logger.exception("не удалось поставить отправку уведомления в event loop")
            return False
        future.add_done_callback(self._forget)
        try:
            return bool(future.result(timeout=self._timeout_seconds))
        except concurrent.futures.TimeoutError:
            logger.warning("таймаут ожидания отправки уведомления")
            try:
                self._loop.call_soon_threadsafe(self._cancel_one, future)
            except RuntimeError:
                future.cancel()
            return False
        except concurrent.futures.CancelledError:
            return False
        except Exception:
            logger.exception("не удалось отправить уведомление владельцу")
            return False
        finally:
            self._forget(future)

    @staticmethod
    def _cancel_futures(futures: Iterable[concurrent.futures.Future]) -> None:
        for future in futures:
            future.cancel()

    @staticmethod
    def _cancel_tasks(tasks: Iterable[asyncio.Task]) -> None:
        for task in tasks:
            task.cancel()

    def _cancel_one(self, future: concurrent.futures.Future) -> None:
        """Отменить future и связанный с ним asyncio Task в event loop."""
        with self._pending_lock:
            task = self._future_tasks.get(future)
        future.cancel()
        if task is not None:
            task.cancel()

    def _cancel_pending_in_loop(self) -> None:
        """Снять актуальные владения в момент исполнения callback.

        Snapshot делается здесь, а не в вызывающем потоке: coroutine мог
        зарегистрироваться между вызовом cancel_pending() и выполнением
        callback в event loop.
        """
        with self._pending_lock:
            pending = tuple(self._pending)
            tasks = tuple(self._pending_tasks)
        self._cancel_futures(pending)
        self._cancel_tasks(tasks)

    def cancel_pending(self) -> None:
        """Запросить отмену активных отправок до закрытия bot.session."""
        with self._pending_lock:
            self._closing = True
            pending = tuple(self._pending)
        try:
            self._loop.call_soon_threadsafe(self._cancel_pending_in_loop)
        except RuntimeError:
            # Loop уже закрыт: будущее всё равно нужно отменить напрямую.
            self._cancel_futures(pending)

    async def drain_pending(self, timeout_seconds: float = 1.0) -> None:
        """Дождаться фактического завершения отменённых asyncio Task.

        Отмена concurrent Future не гарантирует, что coroutine уже завершился.
        Ограниченный таймаут не позволяет shutdown зависнуть навсегда.
        """
        async def _drain() -> None:
            # Повторно снять task, зарегистрировавшийся после cancel_pending().
            self._cancel_pending_in_loop()
            while True:
                with self._pending_lock:
                    tasks = tuple(self._pending_tasks)
                    has_futures = bool(self._pending)
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                elif not has_futures:
                    return
                else:
                    # Дать scheduled wrapper-task начать и зарегистрироваться.
                    await asyncio.sleep(0)

        try:
            await asyncio.wait_for(_drain(), timeout_seconds)
        except asyncio.TimeoutError:
            logger.warning("таймаут ожидания завершения отменённых отправок")

    async def _send_tracked(
        self,
        text: str,
        buttons: tuple[Button, ...],
        registration: Optional[dict[str, object]] = None,
    ) -> bool:
        task = asyncio.current_task()
        try:
            if task is not None:
                with self._pending_lock:
                    self._pending_tasks.add(task)
                    future: Optional[concurrent.futures.Future] = None
                    if registration is not None:
                        registration["task"] = task
                        candidate = registration.get("future")
                        if isinstance(candidate, concurrent.futures.Future):
                            future = candidate
                            self._future_tasks[future] = task
                            self._task_futures[task] = future
                    closing = self._closing
                    cancelled = future is not None and future.cancelled()
                if closing or cancelled:
                    return False
            return await self._send(text, buttons)
        finally:
            if task is not None:
                with self._pending_lock:
                    self._pending_tasks.discard(task)
                    linked_future = self._task_futures.pop(task, None)
                    if linked_future is not None:
                        self._future_tasks.pop(linked_future, None)

    async def _send(self, text: str, buttons: tuple[Button, ...]) -> bool:
        markup = None
        if buttons:
            markup = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text=b.text, url=b.url)] for b in buttons]
            )
        retries = 0
        while True:
            try:
                result = await self._bot.send_message(
                    self._owner_id, text, reply_markup=markup
                )
                # Некоторые двойники/обёртки возвращают False вместо исключения.
                return result is not False
            except TelegramRetryAfter as exc:
                if retries >= self._max_retries:
                    logger.error("TelegramRetryAfter: повторы исчерпаны")
                    return False
                retries += 1
                try:
                    wait_seconds = float(exc.retry_after)
                except (TypeError, ValueError):
                    wait_seconds = 0.0
                if not math.isfinite(wait_seconds) or wait_seconds < 0:
                    wait_seconds = 0.0
                wait_seconds = min(wait_seconds, 300.0)
                await asyncio.sleep(wait_seconds)
