"""Запуск бота без токена (задача 4): понятная инструкция, код выхода 1,
никакого traceback. Настоящий Telegram и сеть не используются: без BOT_TOKEN
главная функция завершается ДО импорта aiogram и походов в сеть.
"""

import os
import subprocess
import sys
from pathlib import Path

from bot import main as bot_main

REPO_ROOT = Path(__file__).resolve().parents[1]


def clear_env(monkeypatch) -> None:
    # Пустые переменные имеют приоритет над .env (load_dotenv по умолчанию
    # НЕ переопределяет уже существующие) — тест детерминирован даже на
    # машине разработчика с заполненным .env.
    monkeypatch.setenv("BOT_TOKEN", "")
    monkeypatch.setenv("OWNER_ID", "")
    monkeypatch.setenv("X_AUTH_KEY", "")


class TestMainWithoutToken:
    def test_returns_1_and_prints_instruction(self, monkeypatch, capsys):
        clear_env(monkeypatch)
        code = bot_main.main()
        captured = capsys.readouterr()
        assert code == 1
        assert "BOT_TOKEN" in captured.out
        assert "BotFather" in captured.out
        assert ".env" in captured.out

    def test_no_traceback(self, monkeypatch, capsys):
        clear_env(monkeypatch)
        bot_main.main()
        captured = capsys.readouterr()
        assert "Traceback" not in captured.out
        assert "Traceback" not in captured.err

    def test_blank_spaces_token_treated_as_missing(self, monkeypatch, capsys):
        monkeypatch.setenv("BOT_TOKEN", "   ")
        monkeypatch.setenv("OWNER_ID", "")
        assert bot_main.main() == 1

    def test_bad_format_token(self, monkeypatch, capsys):
        clear_env(monkeypatch)
        monkeypatch.setenv("BOT_TOKEN", "просто-строка")
        code = bot_main.main()
        captured = capsys.readouterr()
        assert code == 1
        assert "не похож на токен" in captured.out
        assert "Traceback" not in captured.out

    def test_invalid_owner_id_warns_but_no_token_fails_first(self, monkeypatch, capsys):
        # Без токена инструкция про токен важнее: до OWNER_ID дело не доходит,
        # и в подсказке про токен OWNER_ID не упоминается вовсе.
        clear_env(monkeypatch)
        monkeypatch.setenv("OWNER_ID", "не число")
        assert bot_main.main() == 1
        captured = capsys.readouterr()
        assert "BOT_TOKEN" in captured.out
        assert "OWNER_ID" not in captured.out


class TestSubprocessLaunch:
    def test_python_m_bot_main_without_token(self, monkeypatch):
        """Полный запуск «python -m bot.main» без токена: код 1, инструкция,
        без traceback — как это увидит новичок на своём компьютере."""
        env = dict(os.environ)
        env["BOT_TOKEN"] = ""
        env["OWNER_ID"] = ""
        env["X_AUTH_KEY"] = ""
        env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.run(
            [sys.executable, "-m", "bot.main"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 1
        assert "Traceback" not in proc.stderr
        assert "BOT_TOKEN" in proc.stdout
        assert "BotFather" in proc.stdout
