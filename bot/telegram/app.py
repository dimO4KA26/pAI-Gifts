"""Сборка и запуск Telegram-части: aiogram Bot + Dispatcher + polling.

Логики нет: создаются Bot и Dispatcher, подключается роутер из handlers.py,
запускается polling. Ошибки токена и сети передаются наверх — понятные
сообщения человеку печатает bot/main.py.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
from typing import Callable, Optional

from aiogram import Bot, Dispatcher

from bot.telegram.handlers import MessageService, build_router
from bot.telegram.sender import TelegramNotificationSender

logger = logging.getLogger(__name__)

NOTIFICATION_SHUTDOWN_TIMEOUT_SECONDS = 1.0


async def _run_daemon(func: Callable[[], object]) -> object:
    """Выполнить sync-функцию в daemon thread без ожидания default executor.

    ``asyncio.to_thread`` не останавливает поток при cancellation, а
    ``asyncio.run`` затем ждёт его в ``shutdown_default_executor``. Для
    фонового цикла это означает бесконечный Ctrl+C при заблокированном HTTP.
    Daemon thread не блокирует выход процесса; future связывает результат с
    event loop. Если отмена пришла до запуска потока, функция не выполняется;
    уже запущенный sync-wait нельзя принудительно остановить, поэтому shutdown
    использует stop-event и ограниченное ожидание.
    """
    loop = asyncio.get_running_loop()
    future: concurrent.futures.Future = concurrent.futures.Future()
    async_future = loop.create_future()

    def copy_result() -> None:
        if async_future.done():
            return
        if future.cancelled():
            async_future.cancel()
            return
        try:
            error = future.exception()
        except concurrent.futures.CancelledError:
            async_future.cancel()
            return
        if error is not None:
            async_future.set_exception(error)
        else:
            async_future.set_result(future.result())

    def on_done(_future: concurrent.futures.Future) -> None:
        if loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(copy_result)
        except RuntimeError:
            # Loop уже закрыт во время shutdown; результат никому не нужен.
            pass

    future.add_done_callback(on_done)

    def target() -> None:
        if not future.set_running_or_notify_cancel():
            return
        try:
            result = func()
        except BaseException as exc:  # noqa: BLE001 — передаём и в asyncio
            future.set_exception(exc)
        else:
            future.set_result(result)

    threading.Thread(
        target=target,
        name="pai-gifts-notification-cycle",
        daemon=True,
    ).start()
    try:
        return await async_future
    finally:
        if async_future.cancelled():
            future.cancel()


def run_bot(
    *,
    token: str,
    service: MessageService,
    close_service: Optional[Callable[[], None]] = None,
    notifications=None,
    web_server=None,
) -> int:
    """Запустить polling бота. Вернуть код выхода (0 — штатная остановка).

    Остановка — Ctrl+C (KeyboardInterrupt); обработку сигналов внутри aiogram
    не включаем (на Windows loop.add_signal_handler не поддерживается).

    ``web_server`` — необязательный объект с ``async start()``/``async stop()``
    (Mini App, bot/web/server.py). Он запускается в ЭТОМ ЖЕ event loop перед
    polling и останавливается в finally, даже если polling завершился ошибкой.
    Без него поведение бота прежнее.

    ``notifications`` передаётся явно из bot/main.py. Если его не передали,
    берём сервис уведомлений из самой службы сообщений (``_notifications``).
    Зависимость разрешаем ДО вложённой ``_run()``: иначе присваивание внутри
    ``_run`` делало переменную локальной, и чтение падало с UnboundLocalError.
    """
    active_notifications = notifications
    if active_notifications is None:
        active_notifications = getattr(service, "_notifications", None)
    stop_event = threading.Event()
    if active_notifications is not None:
        service_stop_event = getattr(active_notifications, "stop_event", None)
        if isinstance(service_stop_event, threading.Event):
            stop_event = service_stop_event

    close_started = False

    def close_service_once() -> None:
        nonlocal close_started
        if close_started:
            return
        close_started = True
        if close_service is not None:
            try:
                close_service()
            except Exception:  # noqa: BLE001 — cleanup не маскирует ошибку
                logger.exception("не удалось закрыть сервис")

    async def _run() -> int:
        bot: Optional[Bot] = None
        notification_task = None
        sender = None
        web_started = False
        try:
            bot = Bot(token=token)
            dispatcher = Dispatcher()
            dispatcher.include_router(build_router(service))
            # Сбрасываем «хвост» апдейтов, чтобы бот не отвечал на старые
            # сообщения после перезапуска.
            await bot.delete_webhook(drop_pending_updates=True)
            if web_server is not None:
                # Сбой запуска веб-сервера не должен ронять бота: start() сам предупредит.
                web_started = bool(await web_server.start())
            if active_notifications is not None:
                sender = TelegramNotificationSender(
                    bot, active_notifications.owner_id, asyncio.get_running_loop()
                )
                active_notifications.attach_sender(sender)

                async def _background_loop() -> None:
                    while not stop_event.is_set():
                        try:
                            await _run_daemon(active_notifications.run_cycle)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            # Сервис логирует свои ошибки; фоновый цикл продолжает ждать.
                            pass
                        if stop_event.is_set():
                            break
                        # Event.wait прерывается общей stop-event; daemon
                        # adapter не оставляет non-daemon поток при отмене.
                        await _run_daemon(
                            lambda: stop_event.wait(
                                active_notifications.interval_seconds
                            )
                        )

                notification_task = asyncio.create_task(_background_loop())
            await dispatcher.start_polling(bot, handle_signals=False)
            return 0
        finally:
            # Сначала останавливаем worker и активные ожидания. Daemon adapter
            # не оставляет non-daemon поток, а cancellation sender завершает
            # активную отправку до закрытия bot.session.
            stop_event.set()
            if active_notifications is not None:
                stop = getattr(active_notifications, "stop", None)
                if callable(stop):
                    try:
                        stop()
                    except Exception:  # noqa: BLE001 — cleanup продолжает выполняться
                        logger.exception("не удалось остановить сервис уведомлений")
            if sender is not None:
                sender.cancel_pending()
                drain = getattr(sender, "drain_pending", None)
                if callable(drain):
                    try:
                        await drain()
                    except Exception:  # noqa: BLE001 — cleanup не маскирует ошибку
                        logger.exception("не удалось завершить отменённые отправки")
            # Закрываем source до bounded ожидания worker: callback может
            # прервать активный HTTP-вызов, а не только паузу между циклами.
            close_service_once()
            if notification_task is not None:
                try:
                    await asyncio.wait_for(
                        notification_task,
                        timeout=NOTIFICATION_SHUTDOWN_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    # Sync-wait нельзя остановить принудительно; source.interrupt
                    # должен прервать network wait. Не даём cleanup ждать бесконечно.
                    notification_task.cancel()
                    logger.warning("таймаут остановки фонового цикла уведомлений")
                except asyncio.CancelledError:
                    pass
                except Exception:  # noqa: BLE001 — cleanup не должен маскировать сбой
                    logger.exception("не удалось остановить фоновый цикл уведомлений")
            if web_server is not None and web_started:
                try:
                    await web_server.stop()
                except Exception:  # noqa: BLE001 — cleanup не маскирует ошибку
                    logger.exception("не удалось остановить Mini App")
            if bot is not None:
                try:
                    await bot.session.close()
                except Exception:  # noqa: BLE001 — закрытие не должно маскировать ошибку
                    logger.exception("не удалось закрыть сессию Telegram")

    try:
        # Разрешаем зависимость до запуска вложенной корутины. Внешний finally
        # гарантирует close_service даже если Bot/Dispatcher не создались или
        # asyncio.run само упало до входа в _run.
        return asyncio.run(_run())
    finally:
        close_service_once()
