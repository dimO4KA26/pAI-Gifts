"""Запуск main() с правдоподобным токеном (задача 7, правка по проверке PR №8).

Регрессия: в bot/main.py не хватало импорта ``Path`` — строка
``FilterStorage(Path("data") / "bot.db")`` падала при реальном запуске
с NameError, хотя все тесты без токена проходили (они завершаются раньше).

Настоящий Telegram и сеть не используются: ``run_bot`` подменён фунцией-
двойником, токен фиктивный (только формат), рабочий каталог — tmp_path.
Проверяется, что main() доходит до run_bot, создаёт data/bot.db,
подключает службу фильтров и закрывает хранилище в finally — в том числе
когда run_bot бросает исключение.
"""

from pathlib import Path

import pytest

from bot import main as bot_main
from bot.storage.database import FilterStorage

# Фиктивный токен ТОЛЬКО под формат Telegram (цифры + ":" + длинный хвост).
# Собран из частей нарочно: целый «пример из документации Telegram» в коде
# не пишем, чтобы автоматические сканеры секретов не срабатывали ложно
# (та же замена сделана в bot/main.py в задаче 9).
FAKE_TOKEN = "123456:" + "A" * 24


@pytest.fixture
def startup_env(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOT_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("OWNER_ID", "424242")
    monkeypatch.setenv("X_AUTH_KEY", "")
    # Шпион на close(): считаем вызовы, но зовём настоящий close.
    calls = {"close": 0}
    real_close = FilterStorage.close

    def spy_close(self: FilterStorage) -> None:
        calls["close"] += 1
        real_close(self)

    monkeypatch.setattr(FilterStorage, "close", spy_close)
    return calls


class TestMainStartup:
    def test_reaches_run_bot_creates_db_and_closes_storage(
        self, startup_env, monkeypatch, tmp_path: Path
    ) -> None:
        seen: dict[str, object] = {}

        def fake_run_bot(*, token, service, close_service=None):
            seen["token"] = token
            seen["service"] = service
            return 0

        monkeypatch.setattr("bot.telegram.app.run_bot", fake_run_bot)

        code = bot_main.main()

        assert code == 0
        assert seen["token"] == FAKE_TOKEN
        # Служба фильтров подключена к маршрутизатору (иначе /add недоступны).
        assert seen["service"]._filters is not None  # noqa: SLF001 — тест сборки
        # База создана во временном каталоге, в data/bot.db.
        assert (tmp_path / "data" / "bot.db").is_file()
        # Хранилище закрыто в finally ровно один раз.
        assert startup_env["close"] == 1

    def test_storage_closed_even_when_run_bot_raises(
        self, startup_env, monkeypatch, tmp_path: Path
    ) -> None:
        def boom_run_bot(*, token, service, close_service=None):
            raise RuntimeError("поломка polling для теста")

        monkeypatch.setattr("bot.telegram.app.run_bot", boom_run_bot)

        with pytest.raises(RuntimeError):
            bot_main.main()

        # finally сработал и при исключении из run_bot.
        assert startup_env["close"] == 1
        assert (tmp_path / "data" / "bot.db").is_file()


def test_invalid_notification_settings_do_not_crash(startup_env, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CHECK_INTERVAL_SECONDS", "не число")
    seen = {}

    def fake_run_bot(*, token, service, close_service=None):
        seen["service"] = service
        return 0

    monkeypatch.setattr("bot.telegram.app.run_bot", fake_run_bot)
    assert bot_main.main() == 0
    captured = capsys.readouterr()
    assert "не удалось прочитать" in captured.out
    assert "Traceback" not in captured.err
    assert seen["service"]._notifications is None
