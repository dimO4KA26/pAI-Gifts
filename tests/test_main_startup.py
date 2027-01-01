"""Запуск бота: сборка main() и настоящий run_bot() с двойниками Telegram.

Сеть и настоящий Telegram не используются. В тестах main() подменяется только
run_bot, а в тестах run_bot — только Bot и Dispatcher; сама функция запуска
вызывается настоящая. Токен фиктивный и собран из частей.
"""

import asyncio
import threading
from pathlib import Path

import pytest

from bot import main as bot_main
from bot.services.links import Reply
from bot.storage.database import FilterStorage
from bot.telegram.app import run_bot

FAKE_TOKEN = "123456:" + "A" * 24


@pytest.mark.parametrize("setting", [None, "", "0", "true", "invalid"])
def test_disabled_news_does_not_allocate_reader(startup_env, monkeypatch, setting):
    if setting is None:
        monkeypatch.delenv("NEWS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("NEWS_ENABLED", setting)

    def unexpected(*args, **kwargs):
        pytest.fail("disabled news allocated HTTP reader")

    monkeypatch.setattr("bot.sources.news.NewsSource", unexpected)

    def polling(**kwargs):
        assert "выключен" in kwargs["service"].handle_message("/news", 424242)
        return 0

    monkeypatch.setattr("bot.telegram.app.run_bot", polling)
    assert bot_main.main() == 0


@pytest.mark.parametrize("failure", [False, True])
def test_enabled_news_wired_and_cleanup_once(startup_env, monkeypatch, failure):
    monkeypatch.setenv("NEWS_ENABLED", "1")
    closed = []

    class Source:
        def set_stop_event(self, event):
            self.event = event

        def close(self):
            closed.append(1)

    monkeypatch.setattr("bot.sources.news.NewsSource", Source)

    def polling(**kwargs):
        news = kwargs["service"]._news
        assert news is kwargs["notifications"]._news
        assert news._source.event is kwargs["notifications"].stop_event
        if failure:
            raise RuntimeError("polling failed")
        kwargs["close_service"]()
        return 0

    monkeypatch.setattr("bot.telegram.app.run_bot", polling)
    if failure:
        with pytest.raises(RuntimeError):
            bot_main.main()
    else:
        assert bot_main.main() == 0
    assert closed == [1]


@pytest.mark.parametrize("bad_config", ["owner", "interval"])
def test_news_without_auto_cycle_never_allocates_reader(startup_env, monkeypatch, capsys, bad_config):
    monkeypatch.setenv("NEWS_ENABLED", "1")
    monkeypatch.setenv("OWNER_ID" if bad_config == "owner" else "CHECK_INTERVAL_SECONDS", "bad")

    def unexpected(*args, **kwargs):
        pytest.fail("news with no worker must not allocate HTTP reader")

    monkeypatch.setattr("bot.sources.news.NewsSource", unexpected)
    monkeypatch.setattr("bot.telegram.app.run_bot", lambda **kwargs: 0)
    assert bot_main.main() == 0
    assert "NEWS_ENABLED=1" in capsys.readouterr().out


@pytest.fixture
def startup_env(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOT_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("OWNER_ID", "424242")
    monkeypatch.setenv("X_AUTH_KEY", "")
    calls = {"close": 0}
    real_close = FilterStorage.close

    def spy_close(self: FilterStorage) -> None:
        calls["close"] += 1
        real_close(self)

    monkeypatch.setattr(FilterStorage, "close", spy_close)
    return calls


class TestMainStartup:
    def test_duplicate_start_does_not_open_database_or_poll(
        self, startup_env, monkeypatch, capsys, tmp_path,
    ):
        from bot.process_lock import ProcessLock

        def unexpected(*args, **kwargs):
            pytest.fail("second process must stop before database/network/polling")

        monkeypatch.setattr("bot.storage.database.FilterStorage", unexpected)
        monkeypatch.setattr("bot.telegram.app.run_bot", unexpected)
        with ProcessLock(tmp_path / "data" / "bot.db.lock"):
            assert bot_main.main() == 1
        assert "уже запущен" in capsys.readouterr().out
        assert not (tmp_path / "data" / "bot.db").exists()

    def test_startup_error_releases_process_guard(self, startup_env, monkeypatch):
        def broken(**kwargs):
            raise RuntimeError("polling failed")

        monkeypatch.setattr("bot.telegram.app.run_bot", broken)
        with pytest.raises(RuntimeError, match="polling failed"):
            bot_main.main()
        monkeypatch.setattr("bot.telegram.app.run_bot", lambda **kwargs: 0)
        assert bot_main.main() == 0

    def test_reaches_run_bot_creates_db_and_closes_storage(
        self, startup_env, monkeypatch, tmp_path: Path
    ) -> None:
        seen: dict[str, object] = {}

        def fake_run_bot(*, token, service, close_service=None, notifications=None):
            seen.update(token=token, service=service, notifications=notifications)
            return 0

        monkeypatch.setattr("bot.telegram.app.run_bot", fake_run_bot)
        assert bot_main.main() == 0
        assert seen["token"] == FAKE_TOKEN
        assert seen["service"]._filters is not None  # noqa: SLF001
        # notifications передаётся в run_bot явно, а не угадывается в _run().
        assert seen["notifications"] is seen["service"]._notifications  # noqa: SLF001
        assert seen["notifications"] is not None
        assert (tmp_path / "data" / "bot.db").is_file()
        assert startup_env["close"] == 1

    def test_storage_closed_even_when_run_bot_raises(
        self, startup_env, monkeypatch, tmp_path: Path
    ) -> None:
        def boom_run_bot(*, token, service, close_service=None, notifications=None):
            raise RuntimeError("поломка polling для теста")

        monkeypatch.setattr("bot.telegram.app.run_bot", boom_run_bot)
        with pytest.raises(RuntimeError):
            bot_main.main()
        assert startup_env["close"] == 1
        assert (tmp_path / "data" / "bot.db").is_file()


@pytest.mark.parametrize("setting", [None, "", "0", "true", "garbage"])
def test_disabled_or_invalid_sales_never_creates_http_client(startup_env, monkeypatch, setting):
    if setting is None:
        monkeypatch.delenv("TONCENTER_ENABLED", raising=False)
    else:
        monkeypatch.setenv("TONCENTER_ENABLED", setting)

    def unexpected(*args, **kwargs):
        pytest.fail("disabled history must not allocate a TON Center client")

    monkeypatch.setattr("bot.sources.toncenter.ToncenterSource", unexpected)

    def polling(**kwargs):
        text = kwargs["service"].handle_message("/sales 0:" + "ab"*32, 424242)
        assert "выключен" in text
        return 0

    monkeypatch.setattr("bot.telegram.app.run_bot", polling)
    assert bot_main.main() == 0


@pytest.mark.parametrize("failure", [False, True])
def test_enabled_sales_is_wired_and_closed_once_even_on_startup_failure(
    startup_env, monkeypatch, failure,
):
    monkeypatch.setenv("TONCENTER_ENABLED", "1")
    closed = []

    class Source:
        def set_stop_event(self, event):
            self.event = event

        def close(self):
            closed.append(True)

    monkeypatch.setattr("bot.sources.toncenter.ToncenterSource", Source)

    def polling(**kwargs):
        notifications = kwargs["notifications"]
        assert notifications._sales_collector is kwargs["service"]._sales._collector
        assert notifications._sales_collector._source.event is notifications.stop_event
        if failure:
            raise RuntimeError("polling failed")
        kwargs["close_service"]()
        return 0

    monkeypatch.setattr("bot.telegram.app.run_bot", polling)
    if failure:
        with pytest.raises(RuntimeError, match="polling failed"):
            bot_main.main()
    else:
        assert bot_main.main() == 0
    assert closed == [True]


def test_enabled_sales_without_background_cycle_is_not_created(startup_env, monkeypatch, capsys):
    monkeypatch.setenv("TONCENTER_ENABLED", "1")
    monkeypatch.setenv("CHECK_INTERVAL_SECONDS", "invalid")

    def unexpected(*args, **kwargs):
        pytest.fail("history requires the existing background worker")

    monkeypatch.setattr("bot.sources.toncenter.ToncenterSource", unexpected)
    monkeypatch.setattr("bot.telegram.app.run_bot", lambda **kwargs: 0)
    assert bot_main.main() == 0
    assert "TONCENTER" in capsys.readouterr().out


def test_invalid_notification_settings_do_not_crash(
    startup_env, monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("CHECK_INTERVAL_SECONDS", "не число")
    seen = {}

    def fake_run_bot(*, token, service, close_service=None, notifications=None):
        seen.update(service=service, notifications=notifications)
        return 0

    monkeypatch.setattr("bot.telegram.app.run_bot", fake_run_bot)
    assert bot_main.main() == 0
    captured = capsys.readouterr()
    assert "не удалось прочитать" in captured.out
    assert "Traceback" not in captured.err
    assert seen["service"]._notifications is None
    assert seen["notifications"] is None


class TestMainStartupErrors:
    """С-12/С-13: понятный код 1 без traceback при сбое .env и базы."""

    def test_bad_env_encoding_is_reported(self, monkeypatch, capsys, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("BOT_TOKEN", FAKE_TOKEN)

        def bad_load_dotenv():
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

        monkeypatch.setattr(bot_main, "load_dotenv", bad_load_dotenv)
        assert bot_main.main() == 1
        captured = capsys.readouterr()
        assert ".env" in captured.out
        assert "UTF-8" in captured.out
        assert "Traceback" not in captured.out
        assert "Traceback" not in captured.err

    def test_unreadable_env_is_reported(self, monkeypatch, capsys, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("BOT_TOKEN", FAKE_TOKEN)

        def raising_load_dotenv():
            raise OSError("доступ запрещён")

        monkeypatch.setattr(bot_main, "load_dotenv", raising_load_dotenv)
        assert bot_main.main() == 1
        captured = capsys.readouterr()
        assert ".env" in captured.out
        assert "Traceback" not in captured.err

    def test_db_open_failure_is_reported(self, monkeypatch, capsys, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("BOT_TOKEN", FAKE_TOKEN)
        monkeypatch.setenv("OWNER_ID", "424242")
        monkeypatch.setenv("X_AUTH_KEY", "")
        # Путь data/bot.db занят папкой: SQLite не может открыть файл.
        (tmp_path / "data" / "bot.db").mkdir(parents=True)
        assert bot_main.main() == 1
        captured = capsys.readouterr()
        assert "bot.db" in captured.out
        assert "Traceback" not in captured.out
        assert "Traceback" not in captured.err


# -- настоящий run_bot с двойниками Bot и Dispatcher (К-01) --------------------


class FakeSession:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakeBot:
    def __init__(self, token: str) -> None:
        self.token = token
        self.session = FakeSession()
        self.webhook_dropped = False

    async def delete_webhook(self, drop_pending_updates: bool = False) -> None:
        self.webhook_dropped = drop_pending_updates


class FakeDispatcher:
    def __init__(self, stubs: dict) -> None:
        self.stubs = stubs
        self.routers = []
        self.polling_started = False

    def include_router(self, router) -> None:
        self.routers.append(router)

    async def start_polling(self, bot, handle_signals: bool = False) -> None:
        self.polling_started = True
        # Даем фоновому циклу уведомлений возможность отработать до остановки polling.
        notifications = self.stubs.get("notifications")
        if notifications is not None:
            await asyncio.to_thread(notifications.cycle_started.wait, 2)


class StubRouterService:
    def __init__(self, notifications=None) -> None:
        self._notifications = notifications

    def handle_message_reply(self, text, user_id) -> Reply:
        return Reply(text="ок")


class FakeNotifications:
    def __init__(self) -> None:
        self.owner_id = 424242
        self.interval_seconds = 0.01
        self.attached_sender = None
        self.cycles = 0
        self.cycle_started = threading.Event()

    def attach_sender(self, sender) -> None:
        self.attached_sender = sender

    def run_cycle(self) -> int:
        self.cycles += 1
        self.cycle_started.set()
        return 0


@pytest.fixture
def telegram_stubs(monkeypatch):
    stubs: dict = {"bots": [], "dispatchers": [], "notifications": None}

    class Bot(FakeBot):
        def __init__(self, token: str) -> None:
            super().__init__(token)
            stubs["bots"].append(self)

    class Dispatcher(FakeDispatcher):
        def __init__(self) -> None:
            super().__init__(stubs)
            stubs["dispatchers"].append(self)

    monkeypatch.setattr("bot.telegram.app.Bot", Bot)
    monkeypatch.setattr("bot.telegram.app.Dispatcher", Dispatcher)
    return stubs


class TestRealRunBot:
    def test_setup_mode_without_owner_id(self, telegram_stubs) -> None:
        closed: list[int] = []
        code = run_bot(
            token=FAKE_TOKEN,
            service=StubRouterService(),
            close_service=lambda: closed.append(1),
        )
        assert code == 0
        bot = telegram_stubs["bots"][0]
        assert bot.webhook_dropped is True
        assert bot.session.closed is True
        dispatcher = telegram_stubs["dispatchers"][0]
        assert dispatcher.polling_started is True
        assert len(dispatcher.routers) == 1
        assert closed == [1]

    def test_with_owner_id_and_explicit_notifications(self, telegram_stubs) -> None:
        notifications = FakeNotifications()
        telegram_stubs["notifications"] = notifications
        closed: list[int] = []
        code = run_bot(
            token=FAKE_TOKEN,
            service=StubRouterService(),
            close_service=lambda: closed.append(1),
            notifications=notifications,
        )
        assert code == 0
        assert notifications.attached_sender is not None
        assert notifications.cycles >= 1
        assert closed == [1]
        assert telegram_stubs["bots"][0].session.closed is True

    def test_shutdown_cancels_active_notification_send_before_session_close(
        self, telegram_stubs, monkeypatch
    ) -> None:
        import time

        send_started = threading.Event()

        async def blocked_send(self, chat_id, text, **kwargs):
            send_started.set()
            await asyncio.Event().wait()
            return True

        monkeypatch.setattr(FakeBot, "send_message", blocked_send, raising=False)

        class BlockingNotifications(FakeNotifications):
            def run_cycle(self) -> int:
                self.cycles += 1
                self.cycle_started.set()
                if self.attached_sender is not None:
                    self.attached_sender.send("уведомление", ())
                return 0

        notifications = BlockingNotifications()
        telegram_stubs["notifications"] = notifications
        before = time.monotonic()
        code = run_bot(
            token=FAKE_TOKEN,
            service=StubRouterService(),
            notifications=notifications,
        )
        assert code == 0
        assert send_started.is_set()
        assert time.monotonic() - before < 2
        assert telegram_stubs["bots"][0].session.closed is True

    def test_close_service_releases_blocking_cycle_before_wait(self, telegram_stubs) -> None:
        release_cycle = threading.Event()

        class BlockingCycle(FakeNotifications):
            def run_cycle(self) -> int:
                self.cycles += 1
                self.cycle_started.set()
                release_cycle.wait(2)
                return 0

        notifications = BlockingCycle()
        telegram_stubs["notifications"] = notifications
        closed: list[int] = []

        def close_and_release() -> None:
            closed.append(1)
            release_cycle.set()

        code = run_bot(
            token=FAKE_TOKEN,
            service=StubRouterService(),
            close_service=close_and_release,
            notifications=notifications,
        )
        assert code == 0
        assert closed == [1]
        assert release_cycle.is_set()
        assert telegram_stubs["bots"][0].session.closed is True

    def test_shutdown_does_not_wait_for_uninterruptible_cycle(
        self, telegram_stubs, monkeypatch
    ) -> None:
        import time

        release_cycle = threading.Event()

        class BlockingCycle(FakeNotifications):
            def run_cycle(self) -> int:
                self.cycles += 1
                self.cycle_started.set()
                release_cycle.wait(5)
                return 0

        notifications = BlockingCycle()
        telegram_stubs["notifications"] = notifications
        monkeypatch.setattr("bot.telegram.app.NOTIFICATION_SHUTDOWN_TIMEOUT_SECONDS", 0.05)
        before = time.monotonic()
        try:
            code = run_bot(
                token=FAKE_TOKEN,
                service=StubRouterService(),
                notifications=notifications,
            )
            assert code == 0
            assert time.monotonic() - before < 1
        finally:
            release_cycle.set()

    def test_close_service_called_when_bot_fails(self, monkeypatch) -> None:
        def broken_bot(token):
            raise RuntimeError("плохой токен")

        monkeypatch.setattr("bot.telegram.app.Bot", broken_bot)
        closed: list[int] = []
        with pytest.raises(RuntimeError):
            run_bot(
                token=FAKE_TOKEN,
                service=StubRouterService(),
                close_service=lambda: closed.append(1),
            )
        assert closed == [1]

    def test_close_service_called_when_polling_fails(
        self, telegram_stubs, monkeypatch
    ) -> None:
        class FailingDispatcher(FakeDispatcher):
            def __init__(self) -> None:
                super().__init__(telegram_stubs)

            async def start_polling(self, bot, handle_signals: bool = False):
                raise RuntimeError("polling упал")

        monkeypatch.setattr("bot.telegram.app.Dispatcher", FailingDispatcher)
        closed: list[int] = []
        with pytest.raises(RuntimeError):
            run_bot(
                token=FAKE_TOKEN,
                service=StubRouterService(),
                close_service=lambda: closed.append(1),
            )
        assert closed == [1]
        assert telegram_stubs["bots"][0].session.closed is True
