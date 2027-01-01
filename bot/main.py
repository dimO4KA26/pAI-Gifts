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
import sqlite3
import sys
from pathlib import Path
from typing import NoReturn, Optional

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

_ENV_READ_INSTRUCTION = (
    "Не удалось прочитать файл .env: {error}\n"
    "Проверьте, что файл .env существует, доступен для чтения и сохранён "
    "в кодировке UTF-8, затем запустите бота снова."
)

_MINI_APP_DEFAULT_HOST = "127.0.0.1"
_MINI_APP_DEFAULT_PORT = 8080


def _mini_app_config(owner_id: Optional[int]) -> Optional[tuple[str, str, int]]:
    """Прочитать настройки Mini App из .env или вернуть None (выключен).

    Включается только при строго https:// в MINI_APP_URL и валидном OWNER_ID.
    Неверные значения — предупреждение в консоль, бот работает без Mini App.
    """
    from bot.services.links import is_valid_url

    url = (os.getenv("MINI_APP_URL") or "").strip()
    if not url:
        return None
    if owner_id is None:
        print("ВНИМАНИЕ: MINI_APP_URL задан, но OWNER_ID не настроен — Mini App выключен.")
        return None
    if not url.startswith("https://") or not is_valid_url(url):
        print("ВНИМАНИЕ: MINI_APP_URL должен начинаться с https:// — Mini App выключен.")
        return None
    host = (os.getenv("MINI_APP_HOST") or "").strip() or _MINI_APP_DEFAULT_HOST
    port_text = (os.getenv("MINI_APP_PORT") or "").strip() or str(_MINI_APP_DEFAULT_PORT)
    # isascii() до int(): юникодные цифры («²») проходят isdigit(), но int() на них падает.
    if not (port_text.isascii() and port_text.isdigit()) or not 1 <= int(port_text) <= 65535:
        print("ВНИМАНИЕ: MINI_APP_PORT должен быть числом от 1 до 65535 — Mini App выключен.")
        return None
    return url, host, int(port_text)


_DB_OPEN_INSTRUCTION = (
    "Не удалось открыть или создать базу данных data/bot.db: {error}\n"
    "Проверьте, что папка проекта доступна для записи и файл data/bot.db "
    "не повреждён, затем запустите бота снова."
)


def _looks_like_bot_token(token: str) -> bool:
    return bool(_TOKEN_PATTERN.fullmatch(token))


def main() -> int:
    """Собрать слои и запустить polling. Код выхода: 0 — ок, 1 — не запустился."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        load_dotenv()
    except (OSError, UnicodeError, ValueError) as exc:
        # Некорректная кодировка .env (например, не UTF-8) и сбой чтения —
        # понятное сообщение и код 1, без traceback.
        print(_ENV_READ_INSTRUCTION.format(error=exc))
        return 1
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

    from bot.process_lock import ProcessAlreadyRunning, ProcessLock

    try:
        with ProcessLock(Path("data") / "bot.db.lock"):
            return _run_configured(token, owner_id_text, auth_key)
    except ProcessAlreadyRunning:
        print("Бот уже запущен с этой базой data/bot.db. Остановите другой процесс.")
        return 1


def _run_configured(token: str, owner_id_text: Optional[str], auth_key: Optional[str]) -> int:
    """Build resources only while main owns the database's process lock."""
    # Импорты «тяжёлых» слоёв — только после проверки токена: без токена
    # бот гарантированно не падает с traceback.
    from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError
    from aiogram.utils.token import TokenValidationError

    from bot.services.access import AccessPolicy
    from bot.services.filter_service import FilterService
    from bot.services.notification_service import NotificationService, NotificationSettings
    from bot.services.gift_service import GiftService
    from bot.services.message_router import MessageRouter
    from bot.services.monochrome_catalog import MonochromeSyncer
    from bot.services.scanner_service import ScannerService
    from bot.services.sales_service import SalesCollector, SalesService
    from bot.services.news_service import NewsService
    from bot.sources.thermos import ThermosSource
    from bot.storage.database import FilterStorage
    from bot.telegram.app import run_bot

    # Хранилище фильтров: база SQLite в data/bot.db (папка создаётся сама,
    # в репозиторий не попадает). Закрывается в finally ниже при любом выходе.
    try:
        storage = FilterStorage(Path("data") / "bot.db")
    except (OSError, sqlite3.Error, ValueError) as exc:
        # Нет прав на запись, путь занят папкой, битый файл базы и т.п. —
        # понятное сообщение и код 1, без traceback.
        print(_DB_OPEN_INSTRUCTION.format(error=exc))
        return 1

    source = None
    history_source = None
    news_source = None
    source_close_called = False

    def close_source() -> None:
        """Закрыть источник не более одного раза на любой пути запуска."""
        nonlocal source_close_called
        if source_close_called:
            return
        source_close_called = True
        for resource in (news_source, history_source, source):
            if resource is not None:
                try:
                    resource.close()
                except Exception:  # cleanup must still close the other resource
                    logging.getLogger(__name__).exception("не удалось закрыть источник")

    try:
        source = ThermosSource(auth_key=auth_key)
        access = AccessPolicy(owner_id_text)
        if owner_id_text is not None and owner_id_text.strip() and access.owner_id is None:
            print(
                "ВНИМАНИЕ: OWNER_ID в .env задан, но это не число — бот работает "
                "в режиме настройки (на /start покажет ваш ID)."
            )
        filter_service = FilterService(source, storage)
        # Каталог @gifts_monochrome лежит в той же SQLite-базе; при старте
        # бота канал НЕ обходится (только таблица создаётся) — догрузка
        # выполняется явно: /monochrome или python -m bot.scripts.sync_monochrome.
        scanner_service = ScannerService(
            source, storage, monochrome_catalog=storage
        )
        monochrome_syncer = MonochromeSyncer(storage)
        notifications = None
        sales_collector = None
        news_service = NewsService(storage)
        news_setting = (os.getenv("NEWS_ENABLED") or "").strip()
        if news_setting not in ("", "0", "1"):
            print("ВНИМАНИЕ: NEWS_ENABLED должен быть 0 или 1 — радар новостей выключен.")
        sales_setting = (os.getenv("TONCENTER_ENABLED") or "").strip()
        if sales_setting not in ("", "0", "1"):
            print("ВНИМАНИЕ: TONCENTER_ENABLED должен быть 0 или 1 — сбор истории выключен.")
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
                if sales_setting == "1":
                    from bot.sources.toncenter import ToncenterSource

                    history_source = ToncenterSource()
                    sales_collector = SalesCollector(history_source, storage)
                if news_setting == "1":
                    from bot.sources.news import NewsSource

                    news_source = NewsSource()
                    news_service = NewsService(storage, news_source)
                notifications = NotificationService(
                    source, storage, None, settings=NotificationSettings(interval, max_hour),
                    owner_id=access.owner_id,
                    scanner=scanner_service,
                    sales_collector=sales_collector,
                    news_service=news_service,
                )
        if sales_setting == "1" and sales_collector is None:
            print("ВНИМАНИЕ: TONCENTER_ENABLED=1, но автоцикл не запущен — сбор истории выключен.")
        if news_setting == "1" and news_source is None:
            print("ВНИМАНИЕ: NEWS_ENABLED=1, но автоцикл не запущен — радар новостей выключен.")
        sales_service = SalesService(storage, sales_collector)
        gift_service = GiftService(source)
        mini_app_url: Optional[str] = None
        web_server = None
        mini_app = _mini_app_config(access.owner_id)
        if mini_app is not None:
            # aiohttp импортируется только когда Mini App включён.
            from bot.web.server import WebConfig, WebServer, WebServices

            url, host, port = mini_app
            web_server = WebServer(
                WebConfig(
                    host=host,
                    port=port,
                    bot_token=token,
                    owner_id=access.owner_id,
                    webapp_dir=Path(__file__).resolve().parent.parent / "webapp",
                ),
                WebServices(
                    source=source,
                    gift=gift_service,
                    filters=filter_service,
                    storage=storage,
                    notifications=notifications,
                    scanner=scanner_service,
                ),
            )
            mini_app_url = url
        router_service = MessageRouter(
            access=access,
            gift_service=gift_service,
            filter_service=filter_service,
            notification_service=notifications,
            mini_app_url=mini_app_url,
            scanner_service=scanner_service,
            monochrome_syncer=monochrome_syncer,
            sales_service=sales_service,
            news_service=news_service,
        )

        try:
            # Сервис уведомлений передаётся явно: его же run_bot запустит
            # фоновым циклом внутри polling.
            run_kwargs = {}
            if web_server is not None:
                # Передаём только когда Mini App включён: без MINI_APP_URL вызов
                # run_bot прежний (совместимость с существующими тестами и кодом).
                run_kwargs["web_server"] = web_server
            return run_bot(
                token=token,
                service=router_service,
                close_service=close_source,
                notifications=notifications,
                **run_kwargs,
            )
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
        # Закрываем уже открытые ресурсы при любом выходе, в том числе если
        # run_bot был подменён двойником и не вызвал close_service.
        try:
            close_source()
        finally:
            storage.close()


def _run() -> NoReturn:
    sys.exit(main())


if __name__ == "__main__":
    _run()
