"""Сборка и запуск Telegram-части: aiogram Bot + Dispatcher + polling.

Логики нет: создаются Bot и Dispatcher, подключается роутер из handlers.py,
запускается polling. Ошибки токена и сети передаются наверх — понятные
сообщения человеку печатает bot/main.py.
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Optional

from aiogram import Bot, Dispatcher

from bot.telegram.handlers import MessageService, build_router
from bot.telegram.sender import TelegramNotificationSender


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
    """
    async def _run() -> int:
        bot = Bot(token=token)
        dispatcher = Dispatcher()
        if notifications is None:
            notifications = getattr(service, "_notifications", None)
        notification_task = None
        dispatcher.include_router(build_router(service))
        try:
            # Сбрасываем «хвост» апдейтов, чтобы бот не отвечал на старые
            # сообщения после перезапуска.
            await bot.delete_webhook(drop_pending_updates=True)
            if notifications is not None:
                sender = TelegramNotificationSender(bot, notifications.owner_id, asyncio.get_running_loop())
                notifications.attach_sender(sender)
                async def _background_loop() -> None:
                    while True:
                        try:
                            await asyncio.to_thread(notifications.run_cycle)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            # Сервис логирует свои ошибки; фоновый цикл продолжает ждать.
                            pass
                        await asyncio.sleep(notifications.interval_seconds)
                notification_task = asyncio.create_task(_background_loop())
            await dispatcher.start_polling(bot, handle_signals=False)
        finally:
            if notification_task is not None:
                notification_task.cancel()
                try:
                    await notification_task
                except asyncio.CancelledError:
                    pass
            try:
                await bot.session.close()
            except Exception:  # noqa: BLE001 — закрытие не должно маскировать ошибку
                pass
            if close_service is not None:
                close_service()
        return 0

    return asyncio.run(_run())
