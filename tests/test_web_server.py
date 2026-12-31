"""Жизненный цикл Mini App: включение по .env, bind, остановка, run_bot (без сети)."""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path

import pytest
from aiohttp import ClientSession

import bot.main as bot_main
from bot.web.server import WebConfig, WebServer, WebServices
from tests.fakes import FakeGiftSource
from tests.web_helpers import BOT_TOKEN, OWNER_ID, build_services

ROOT = Path(__file__).resolve().parents[1]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def make_server(tmp_path: Path, port: int) -> WebServer:
    source = FakeGiftSource()
    storage, gift, filters, notifications = build_services(tmp_path, source)
    return WebServer(
        WebConfig(
            host="127.0.0.1",
            port=port,
            bot_token=BOT_TOKEN,
            owner_id=OWNER_ID,
            webapp_dir=ROOT / "webapp",
        ),
        WebServices(
            source=source,
            gift=gift,
            filters=filters,
            storage=storage,
            notifications=notifications,
        ),
    )


# -- включение по .env ---------------------------------------------------------------


@pytest.fixture
def clean_env(monkeypatch):
    for name in ("MINI_APP_URL", "MINI_APP_HOST", "MINI_APP_PORT"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_mini_app_disabled_without_url(clean_env):
    assert bot_main._mini_app_config(OWNER_ID) is None


def test_mini_app_disabled_for_http_url(clean_env, capsys):
    clean_env.setenv("MINI_APP_URL", "http://example.com/app")
    assert bot_main._mini_app_config(OWNER_ID) is None
    assert "https" in capsys.readouterr().out


def test_mini_app_disabled_without_owner(clean_env, capsys):
    clean_env.setenv("MINI_APP_URL", "https://example.com/app")
    assert bot_main._mini_app_config(None) is None
    assert "OWNER_ID" in capsys.readouterr().out


def test_mini_app_defaults_are_loopback_and_8080(clean_env):
    clean_env.setenv("MINI_APP_URL", "https://example.com/app")
    url, host, port = bot_main._mini_app_config(OWNER_ID)
    assert url == "https://example.com/app"
    assert host == "127.0.0.1"
    assert port == 8080


@pytest.mark.parametrize("port", ["0", "70000", "abc"])
def test_mini_app_bad_port_disables(clean_env, port):
    clean_env.setenv("MINI_APP_URL", "https://example.com/app")
    clean_env.setenv("MINI_APP_PORT", port)
    assert bot_main._mini_app_config(OWNER_ID) is None


@pytest.mark.parametrize("port", ["²", "８０８０", "٨٠٨٠"])
def test_mini_app_unicode_digits_port_does_not_crash(clean_env, capsys, port):
    # «²».isdigit() == True, но int("²") падает с ValueError: до запуска не должно быть падения.
    clean_env.setenv("MINI_APP_URL", "https://example.com/app")
    clean_env.setenv("MINI_APP_PORT", port)
    assert bot_main._mini_app_config(OWNER_ID) is None
    assert "MINI_APP_PORT" in capsys.readouterr().out


def test_env_example_documents_mini_app_defaults():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "# MINI_APP_URL=" in text
    assert "MINI_APP_HOST=127.0.0.1" in text
    assert "MINI_APP_PORT=8080" in text
    for line in text.splitlines():
        if line.startswith("MINI_APP_URL="):
            assert line == "MINI_APP_URL="
        if line.startswith("BOT_TOKEN="):
            assert line == "BOT_TOKEN="


# -- запуск и остановка -----------------------------------------------------------------


def test_server_binds_only_to_configured_host_and_stops(tmp_path):
    async def scenario():
        port = free_port()
        server = make_server(tmp_path, port)
        assert await server.start() is True
        assert server.running
        async with ClientSession() as session:
            async with session.get(f"http://127.0.0.1:{port}/style.css") as response:
                assert response.status == 200
        await server.stop()
        assert not server.running
        await server.stop()  # повторная остановка безопасна
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1).close()

    asyncio.run(scenario())


def test_busy_port_does_not_crash(tmp_path):
    async def scenario():
        with socket.socket() as blocker:
            blocker.bind(("127.0.0.1", 0))
            blocker.listen(1)
            port = blocker.getsockname()[1]
            server = make_server(tmp_path, port)
            assert await server.start() is False
            assert not server.running

    asyncio.run(scenario())


def test_run_bot_stops_web_server_even_when_polling_fails(monkeypatch):
    from bot.telegram import app as telegram_app

    events: list[str] = []

    class FakeWebServer:
        async def start(self):
            events.append("start")
            return True

        async def stop(self):
            events.append("stop")

    class FakeSession:
        async def close(self):
            events.append("session-closed")

    class FakeBot:
        def __init__(self, token):
            self.session = FakeSession()

        async def delete_webhook(self, drop_pending_updates=False):
            events.append("webhook")

    class FakeDispatcher:
        def include_router(self, router):
            pass

        async def start_polling(self, bot, handle_signals=False):
            events.append("polling")
            raise RuntimeError("сеть упала")

    monkeypatch.setattr(telegram_app, "Bot", FakeBot)
    monkeypatch.setattr(telegram_app, "Dispatcher", FakeDispatcher)
    monkeypatch.setattr(telegram_app, "build_router", lambda service: object())

    with pytest.raises(RuntimeError):
        telegram_app.run_bot(token=BOT_TOKEN, service=object(), web_server=FakeWebServer())

    assert events.index("start") < events.index("polling")
    assert events[-1] in ("session-closed",)
    assert "stop" in events


def test_run_bot_without_web_server_is_unchanged(monkeypatch):
    from bot.telegram import app as telegram_app

    events: list[str] = []

    class FakeBot:
        def __init__(self, token):
            self.session = type("S", (), {"close": staticmethod(lambda: _noop())})()

        async def delete_webhook(self, drop_pending_updates=False):
            events.append("webhook")

    class FakeDispatcher:
        def include_router(self, router):
            pass

        async def start_polling(self, bot, handle_signals=False):
            events.append("polling")

    async def _noop():
        return None

    monkeypatch.setattr(telegram_app, "Bot", FakeBot)
    monkeypatch.setattr(telegram_app, "Dispatcher", FakeDispatcher)
    monkeypatch.setattr(telegram_app, "build_router", lambda service: object())

    assert telegram_app.run_bot(token=BOT_TOKEN, service=object()) == 0
    assert events == ["webhook", "polling"]
