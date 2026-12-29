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


def run_bot(
    *,
    token: str,
    service: MessageService,
    close_service: Optional[Callable[[], None]] = None,
) -> int:
    """Запустить polling бота. Вернуть код выхода (0 — штатная остановка).

    Остановка — Ctrl+C (KeyboardInterrupt); обработку сигналов внутри aiogram
    не включаем (на Windows loop.add_signal_handler не поддерживается).
    """
    async def _run() -> int:
        bot = Bot(token=token)
        dispatcher = Dispatcher()
        dispatcher.include_router(build_router(service))
        try:
            # Сбрасываем «хвост» апдейтов, чтобы бот не отвечал на старые
            # сообщения после перезапуска.
            await bot.delete_webhook(drop_pending_updates=True)
            await dispatcher.start_polling(bot, handle_signals=False)
        finally:
            try:
                await bot.session.close()
            except Exception:  # noqa: BLE001 — закрытие не должно маскировать ошибку
                pass
            if close_service is not None:
                close_service()
        return 0

    return asyncio.run(_run())
