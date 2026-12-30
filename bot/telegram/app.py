"""Сборка и запуск Telegram-части: aiogram Bot + Dispatcher + polling.

Логики нет: создаются Bot и Dispatcher, подключается роутер из handlers.py,
запускается polling. Ошибки токена и сети передаются наверх — понятные
сообщения человеку печатает bot/main.py.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Callable, Optional

from aiogram import Bot, Dispatcher

from bot.telegram.handlers import MessageService, build_router
from bot.telegram.sender import TelegramNotificationSender

logger = logging.getLogger(__name__)


def run_bot(
    *,
    token: str,
    service: MessageService,
    close_service: Optional[Callable[[], None]] = None,
    notifications=None,
) -> int:
    """Запустить polling бота. Вернуть код выхода (0 — штатная остановка).

    Остановка — Ctrl+C (KeyboardInterrupt); обработку сигналов внутри aiogram
    не включаем (на Windows loop.add_signal_handler не поддерживается).

    ``notifications`` передаётся явно из bot/main.py. Если его не передали,
    берём сервис уведомлений из самой службы сообщений (``_notifications``).
    Зависимость разрешаем ДО вложённой ``_run()``: иначе присваивание внутри
    ``_run`` делало переменную локальной, и чтение падало с UnboundLocalError.
    """
    active_notifications = notifications

    async def _run() -> int:
        bot: Optional[Bot] = None
        notification_task = None
        try:
            bot = Bot(token=token)
            dispatcher = Dispatcher()
            dispatcher.include_router(build_router(service))
            # Сбрасываем «хвост» апдейтов, чтобы бот не отвечал на старые
            # сообщения после перезапуска.
            await bot.delete_webhook(drop_pending_updates=True)
            if active_notifications is not None:
                sender = TelegramNotificationSender(
                    bot, active_notifications.owner_id, asyncio.get_running_loop()
                )
                active_notifications.attach_sender(sender)

                async def _background_loop() -> None:
                    while True:
                        try:
                            await asyncio.to_thread(active_notifications.run_cycle)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            # Сервис логирует свои ошибки; фоновый цикл продолжает ждать.
                            pass
                        await asyncio.sleep(active_notifications.interval_seconds)

                notification_task = asyncio.create_task(_background_loop())
            await dispatcher.start_polling(bot, handle_signals=False)
            return 0
        finally:
            if notification_task is not None:
                notification_task.cancel()
                try:
                    await notification_task
                except asyncio.CancelledError:
                    pass
                except Exception:  # noqa: BLE001 — cleanup не должен маскировать сбой
                    logger.exception("не удалось остановить фоновый цикл уведомлений")
            if bot is not None:
                try:
                    await bot.session.close()
                except Exception:  # noqa: BLE001 — закрытие не должно маскировать ошибку
                    logger.exception("не удалось закрыть сессию Telegram")

    try:
        # Разрешаем зависимость до запуска вложенной корутины. Внешний finally
        # гарантирует close_service даже если Bot/Dispatcher не создались или
        # asyncio.run само упало до входа в _run.
        if active_notifications is None:
            active_notifications = getattr(service, "_notifications", None)
        return asyncio.run(_run())
    finally:
        if close_service is not None:
            try:
                close_service()
            except Exception:  # noqa: BLE001 — закрытие не должно маскировать ошибку
                logger.exception("не удалось закрыть сервис")
