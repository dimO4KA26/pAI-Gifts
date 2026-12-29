"""Точка запуска бота: «python -m bot.main» (или start.bat / start.sh).

Здесь всё собирается вместе: настройки из .env, источник Thermos, логика,
Telegram. Без BOT_TOKEN в .env бот НЕ падает с traceback: печатает понятную
инструкцию и завершается с кодом 1. Токены никогда не запрашиваются в чате
и не хардкодятся — только файл .env (внесён в .gitignore).
"""

from __future__ import annotations

import logging
import math
import os
import re
import sys
from pathlib import Path
from typing import NoReturn

from dotenv import load_dotenv

# Токен бота Telegram — это цифры, двоеточие и длинный набор
# букв/цифр без пробелов. Полный пример токена в код не пишем (только
# описание словами), чтобы автоматические сканеры секретов не
# срабатывали ложно. Лёгкая проверка формата — до похода в сеть.
_TOKEN_PATTERN = re.compile(r"^\d{6,}:[A-Za-z0-9_-]{20,}$")

_NO_TOKEN_INSTRUCTION = """\
Не найден BOT_TOKEN — бот не может запуститься.

Как получить токен и запустить бота:
1. Откройте Telegram, найдите @BotFather и отправьте команду /newbot.
2. Придумайте имя и username бота — BotFather пришлёт длинный токен:
   сначала цифры, потом двоеточие и секретный код без пробелов.
3. Скопируйте токен ЦЕЛИКОМ. Это секрет: никому не пересылайте его
   и не присылайте в чат — боту он нужен только в файле .env.
4. В папке проекта создайте файл .env (скопируйте из .env.example)
   и впишите в него строку:
   BOT_TOKEN=ваш_токен_из_BotFather
5. Запустите бота снова: start.bat (Windows) или ./start.sh (Linux/macOS).

Подробная пошаговая инструкция — в README.md, раздел «Запуск бота для новичка».
"""

_BAD_TOKEN_INSTRUCTION = """\
BOT_TOKEN в .env не похож на токен Telegram-бота.

Токен состоит из цифр, двоеточия и длинного набора латинских
букв/цифр без пробелов — BotFather присылает его в одном сообщении.
Проверьте, что токен скопирован из @BotFather целиком (без лишних
пробелов и переносов), и запустите бота снова.
"""

_UNAUTHORIZED_INSTRUCTION = """\
Telegram отклонил токен бота (401 Unauthorized).

Похоже, BOT_TOKEN в .env устарел или скопирован не полностью. Возьмите
актуальный токен у @BotFather (команда /mybots или /token) и впишите его
в .env целиком, затем запустите бота снова.
"""

_NETWORK_INSTRUCTION = (
    "Не удалось связаться с Telegram (сбой сети или таймаут).\n"
    "Проверьте интернет и запустите бота снова."
)


def _looks_like_bot_token(token: str) -> bool:
    return bool(_TOKEN_PATTERN.fullmatch(token))


def main() -> int:
    """Собрать слои и запустить polling. Код выхода: 0 — ок, 1 — не запустился."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    load_dotenv()
    token = (os.getenv("BOT_TOKEN") or "").strip()
    owner_id_text = os.getenv("OWNER_ID")
    # X_AUTH_KEY — необязательный ключ доступа Thermos; пусто = не отправлять.
    auth_key = (os.getenv("X_AUTH_KEY") or "").strip() or None

    if not token:
        print(_NO_TOKEN_INSTRUCTION)
        return 1
    if not _looks_like_bot_token(token):
        print(_BAD_TOKEN_INSTRUCTION)
        return 1

    # Импорты «тяжёлых» слоёв — только после проверки токена: без токена
    # бот гарантированно не падает с traceback.
    from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError
    from aiogram.utils.token import TokenValidationError

    from bot.services.access import AccessPolicy
    from bot.services.filter_service import FilterService
    from bot.services.notification_service import NotificationService, NotificationSettings
    from bot.services.gift_service import GiftService
    from bot.services.message_router import MessageRouter
    from bot.sources.thermos import ThermosSource
    from bot.storage.database import FilterStorage
    from bot.telegram.app import run_bot

    source = ThermosSource(auth_key=auth_key)
    # Хранилище фильтров: база SQLite в data/bot.db (папка создаётся сама,
    # в репозиторий не попадает). Закрывается в finally ниже при любом выходе.
    storage = FilterStorage(Path("data") / "bot.db")
    access = AccessPolicy(owner_id_text)
    if owner_id_text is not None and owner_id_text.strip() and access.owner_id is None:
        print(
            "ВНИМАНИЕ: OWNER_ID в .env задан, но это не число — бот работает "
            "в режиме настройки (на /start покажет ваш ID)."
        )
    filter_service = FilterService(source, storage)
    notifications = None
    try:
        interval = float(os.getenv("CHECK_INTERVAL_SECONDS") or "60")
        max_hour = int(os.getenv("MAX_NOTIFICATIONS_PER_HOUR") or "10")
        if not math.isfinite(interval) or interval <= 0 or max_hour <= 0:
            raise ValueError("значения должны быть конечными числами больше 0")
    except ValueError as exc:
        print(
            f"ВНИМАНИЕ: не удалось прочитать CHECK_INTERVAL_SECONDS или "
            f"MAX_NOTIFICATIONS_PER_HOUR: {exc}. Фоновый цикл не запущен."
        )
    else:
        if access.owner_id is not None:
            notifications = NotificationService(
                source, storage, None, settings=NotificationSettings(interval, max_hour),
                owner_id=access.owner_id,
            )
    router_service = MessageRouter(
        access=access,
        gift_service=GiftService(source),
        filter_service=filter_service,
        notification_service=notifications,
    )

    try:
        return run_bot(token=token, service=router_service, close_service=source.close)
    except KeyboardInterrupt:
        print("\nБот остановлен.")
        return 0
    except TokenValidationError:
        print(_BAD_TOKEN_INSTRUCTION)
        return 1
    except TelegramUnauthorizedError:
        print(_UNAUTHORIZED_INSTRUCTION)
        return 1
    except TelegramNetworkError:
        print(_NETWORK_INSTRUCTION)
        return 1
    finally:
        storage.close()


def _run() -> NoReturn:
    sys.exit(main())


if __name__ == "__main__":
    _run()
