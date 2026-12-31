"""Запуск aiohttp-сервера Mini App внутри event loop бота.

Сервер поднимается только если в .env заданы корректные MINI_APP_URL (https://)
и OWNER_ID (bot/main.py решает это и создаёт WebServer). Слушает строго
MINI_APP_HOST:MINI_APP_PORT. Остановка — stop() из finally run_bot().

Middleware (порядок снаружи внутрь):
1. заголовки безопасности (nosniff, no-referrer, CSP, no-store для /api/*);
2. перевод исключений в JSON {"error": ...} без traceback;
3. проверка X-Telegram-Init-Data для каждого /api/* (до обработчика).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from aiohttp import web

from bot.services.errors import NameNotFoundError, SearchCommandError
from bot.services.filter_service import FilterLimitError
from bot.services.notification_service import CheckBusyError
from bot.sources.exceptions import SourceError
from bot.storage.database import PriceTooLargeError, TooManyFiltersError
from bot.web import api
from bot.web.auth import AUTH_HEADER, AuthError, validate_init_data
from bot.web.routes import register_routes

logger = logging.getLogger(__name__)

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' https:; connect-src 'self'; base-uri 'none'; "
    "form-action 'none'; object-src 'none'; frame-ancestors https://web.telegram.org "
    "https://telegram.org https://*.telegram.org"
)

_HTTP_MESSAGES = {
    400: "некорректный запрос",
    401: "нужна авторизация Telegram",
    403: "доступ только для владельца бота",
    404: "не найдено",
    405: "метод не поддерживается",
    413: "запрос слишком большой",
    429: "слишком много запросов, попробуйте позже",
    502: "внешний сервис недоступен",
}


def _apply_security_headers(request: web.Request, response: web.StreamResponse) -> None:
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = CSP
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"


@web.middleware
async def security_headers_middleware(request: web.Request, handler):
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        # 404/405 статики приходят исключением; заголовки ставим и на него.
        _apply_security_headers(request, exc)
        raise
    _apply_security_headers(request, response)
    return response


@web.middleware
async def error_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except web.HTTPException as exc:
        if not request.path.startswith("/api/") or exc.status < 400:
            raise
        return api.error_response(exc.status, _HTTP_MESSAGES.get(exc.status, "ошибка запроса"))
    except api.ApiError as exc:
        return api.error_response(exc.status, exc.message)
    except AuthError as exc:
        return api.error_response(exc.status, exc.message)
    except NameNotFoundError as exc:
        return api.error_response(404, str(exc))
    except (FilterLimitError, TooManyFiltersError, PriceTooLargeError, SearchCommandError) as exc:
        return api.error_response(400, str(exc))
    except CheckBusyError as exc:
        return api.error_response(429, str(exc))
    except SourceError as exc:
        # В ответ — только безопасная категория, без адресов и тел ответов.
        logger.warning("ошибка источника в Mini App: %s", type(exc).__name__)
        return api.error_response(502, "источник данных недоступен или прислал неожиданный ответ")
    except Exception:  # noqa: BLE001 — наружу не уходит traceback
        logger.exception("внутренняя ошибка Mini App")
        return api.error_response(500, "внутренняя ошибка сервера")


@web.middleware
async def auth_middleware(request: web.Request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)
    ctx = request.app[api.CTX_KEY]
    try:
        user_id = validate_init_data(
            request.headers.get(AUTH_HEADER),
            bot_token=ctx.bot_token,
            owner_id=ctx.owner_id,
            now=time.time(),
        )
    except AuthError as exc:
        return api.error_response(exc.status, exc.message)
    request["user_id"] = user_id
    return await handler(request)


@dataclass
class WebServices:
    """Службы, которые получает веб-слой (собираются в bot/main.py)."""

    source: object
    gift: object
    filters: object
    storage: object
    notifications: Optional[object]
    scanner: Optional[object] = None


@dataclass(frozen=True)
class WebConfig:
    host: str
    port: int
    bot_token: str
    owner_id: int
    webapp_dir: Path


def create_app(config: WebConfig, services: WebServices) -> web.Application:
    app = web.Application(
        middlewares=[security_headers_middleware, error_middleware, auth_middleware],
        client_max_size=api.MAX_BODY_BYTES,
    )
    app[api.CTX_KEY] = api.WebContext(
        bot_token=config.bot_token,
        owner_id=config.owner_id,
        source=services.source,
        gift=services.gift,
        filters=services.filters,
        storage=services.storage,
        notifications=services.notifications,
        webapp_dir=config.webapp_dir,
        scanner=getattr(services, "scanner", None),
    )
    register_routes(app, config.webapp_dir)
    return app


class WebServer:
    """Жизненный цикл aiohttp: AppRunner + TCPSite в текущем event loop."""

    def __init__(self, config: WebConfig, services: WebServices) -> None:
        self._config = config
        self._app = create_app(config, services)
        self._runner: Optional[web.AppRunner] = None

    @property
    def running(self) -> bool:
        return self._runner is not None

    async def start(self) -> bool:
        """Запустить сервер. Ошибка порта не роняет бота: вернуть False и предупредить."""
        runner = web.AppRunner(self._app, access_log=None, handle_signals=False)
        await runner.setup()
        site = web.TCPSite(runner, host=self._config.host, port=self._config.port)
        try:
            await site.start()
        except OSError as exc:
            await runner.cleanup()
            logger.warning(
                "Mini App не запущен на %s:%s: %s",
                self._config.host,
                self._config.port,
                exc.strerror or type(exc).__name__,
            )
            return False
        self._runner = runner
        logger.info("Mini App слушает %s:%s", self._config.host, self._config.port)
        return True

    async def stop(self) -> None:
        """Остановить сайт и runner. Безопасно вызывать повторно."""
        runner = self._runner
        self._runner = None
        if runner is not None:
            await runner.cleanup()
