"""Проверка границ слоёв (правило docs/ARCHITECTURE.md, задача 4).

— в bot/services нет импортов aiogram и httpx и нет конкретного источника
  ThermosSource (только общий интерфейс);
— в bot/telegram нет импортов источников и сети;
— сборку конкретного источника делает только bot/main.py (composition root).

Проверка по AST: смотрим именно импорты, а не слова в комментариях.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def python_files(rel_dir: str) -> list[Path]:
    return sorted((ROOT / rel_dir).glob("*.py"))


class TestServicesBoundaries:
    def test_no_aiogram_in_services(self):
        for path in python_files("bot/services"):
            imports = imported_modules(path)
            assert not any(name.split(".")[0] == "aiogram" for name in imports), (
                f"{path} импортирует aiogram — логика не должна зависеть от Telegram"
            )

    def test_no_httpx_in_services(self):
        for path in python_files("bot/services"):
            imports = imported_modules(path)
            assert not any(name.split(".")[0] == "httpx" for name in imports), (
                f"{path} импортирует httpx — сеть живёт в bot/sources"
            )

    def test_no_concrete_thermos_in_services(self):
        for path in python_files("bot/services"):
            imports = imported_modules(path)
            assert "bot.sources.thermos" not in imports, (
                f"{path} импортирует ThermosSource — конкретная площадка "
                "подключается только в bot/main.py"
            )

    def test_services_may_use_general_interface(self):
        # Общий интерфейс источников разрешён: без него логика не работает.
        imports = imported_modules(ROOT / "bot" / "services" / "gift_service.py")
        assert "bot.sources.base" in imports
        assert "bot.sources.exceptions" in imports


class TestTelegramBoundaries:
    def test_no_sources_in_telegram(self):
        for path in python_files("bot/telegram"):
            imports = imported_modules(path)
            assert not any(name.startswith("bot.sources") for name in imports), (
                f"{path} импортирует bot.sources — Telegram-слой ходит только в services"
            )

    def test_no_httpx_in_telegram(self):
        for path in python_files("bot/telegram"):
            imports = imported_modules(path)
            assert not any(name.split(".")[0] == "httpx" for name in imports), (
                f"{path} импортирует httpx — сеть живёт в bot/sources"
            )


class TestCompositionRoot:
    def test_main_wires_concrete_source(self):
        imports = imported_modules(ROOT / "bot" / "main.py")
        assert "bot.sources.thermos" in imports
        assert "bot.telegram.app" in imports
        assert "bot.services.message_router" in imports

    def test_main_does_not_hardcode_token(self):
        import re

        text = (ROOT / "bot" / "main.py").read_text(encoding="utf-8")
        # Токен не хардкодится: BOT_TOKEN только читается из .env (os.getenv),
        # а в инструкциях используется лишь пример вида «ваш_токен_из_BotFather».
        assert not re.search(r"BOT_TOKEN\s*=\s*['\"][^'\"]+['\"]", text)
