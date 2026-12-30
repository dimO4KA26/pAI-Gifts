"""Мелкая полировка задачи 9: скрипты запуска, заглушка токена, конец файла.

Статические проверки без сети и без настоящего Telegram:
- start.sh и start.bat обязаны проверять код возврата установки
  зависимостей и НЕ запускать бота при ошибке pip install;
- в bot/main.py не должно быть примера токена в стиле документации
  Telegram (иначе автоматические сканеры секретов срабатывают ложно);
- в bot/telegram/sender.py не должно быть лишней пустой строки в конце.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Пример токена из документации Telegram собран из частей нарочно:
# целиком в тест его писать нельзя — тот же ложный сигнал сканера.
FORBIDDEN_EXAMPLE = "123456789" + ":" + "AAH" + "dq"


class TestStartScriptsPipGuard:
    def test_start_sh_checks_pip_exit_code_before_bot(self):
        text = (ROOT / "start.sh").read_text(encoding="utf-8")
        pip_at = text.index("pip install")
        guard_at = text.index("exit 1", pip_at)
        # Сама строка запуска — последняя, с exec (в шапке файла запуск
        # упомянут в комментарии раньше).
        bot_at = text.index("exec python -m bot.main")
        # Проверка стоит между установкой зависимостей и запуском бота.
        assert pip_at < guard_at < bot_at
        assert "Не удалось установить зависимости" in text

    def test_start_bat_checks_pip_errorlevel_before_bot(self):
        # start.bat — CRLF; читаем как есть и сравниваем подстроки без \r.
        text = (ROOT / "start.bat").read_bytes().decode("utf-8").replace("\r\n", "\n")
        pip_at = text.index("pip install")
        guard_at = text.index("if errorlevel 1", pip_at)
        # Сама строка запуска — отдельной строкой (в комментариях в шапке
        # запуск упомянут раньше).
        bot_at = text.index("\npython -m bot.main\n")
        # Проверка стоит между установкой зависимостей и запуском бота.
        assert pip_at < guard_at < bot_at
        assert "Не удалось установить зависимости" in text
        # При ошибке установки бот не запускается: выход до запуска.
        assert text.index("exit /b 1", guard_at) < bot_at

    def test_start_bat_checks_venv_activation_and_preserves_bot_exit_code(self):
        text = (ROOT / "start.bat").read_bytes().decode("utf-8").replace("\r\n", "\n")
        venv_at = text.index("%PYTHON% -m venv .venv")
        venv_guard = text.index("if errorlevel 1", venv_at)
        activate_at = text.index("call .venv\\Scripts\\activate.bat")
        activate_guard = text.index("if errorlevel 1", activate_at)
        bot_at = text.index("\npython -m bot.main\n")
        assert venv_at < venv_guard < activate_at
        assert activate_at < activate_guard < bot_at
        exit_code_at = text.index('set "BOT_EXIT_CODE=%errorlevel%"', bot_at)
        pause_at = text.index("pause", exit_code_at)
        exit_at = text.index("exit /b %BOT_EXIT_CODE%", pause_at)
        assert bot_at < exit_code_at < pause_at < exit_at

    def test_start_bat_keeps_crlf(self):
        data = (ROOT / "start.bat").read_bytes()
        assert b"\r\n" in data
        # Голых LF без CR быть не должно — файл целиком в CRLF.
        assert data.replace(b"\r\n", b"").find(b"\n") == -1


class TestNoTelegramDocsExampleToken:
    def test_main_py_has_no_docs_example_token(self):
        text = (ROOT / "bot" / "main.py").read_text(encoding="utf-8")
        assert FORBIDDEN_EXAMPLE not in text
        assert ("123456789" + ":") not in text

    def test_main_instructions_still_explain_token_format(self):
        # Заглушка словами вместо примера: новичку по-прежнему понятно,
        # что токен — это цифры, двоеточие и длинный секретный код.
        text = (ROOT / "bot" / "main.py").read_text(encoding="utf-8")
        assert "BotFather" in text
        assert "BOT_TOKEN=ваш_токен_из_BotFather" in text


class TestSenderFileEnding:
    def test_no_extra_blank_line_at_eof(self):
        data = (ROOT / "bot" / "telegram" / "sender.py").read_bytes()
        assert data.endswith(b"\n")
        assert not data.endswith(b"\n\n")
