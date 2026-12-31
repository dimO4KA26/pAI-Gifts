"""Границы слоёв для Mini App: aiohttp только в bot/web, без обратных зависимостей."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def imports_of(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def _files(rel: str):
    return sorted((ROOT / rel).rglob("*.py"))


def _root_of(name: str) -> str:
    return name.split(".")[0]


def test_services_sources_storage_do_not_import_aiohttp_or_aiogram():
    for rel in ("bot/services", "bot/sources", "bot/storage"):
        for path in _files(rel):
            for name in imports_of(path):
                assert _root_of(name) not in ("aiohttp", "aiogram"), f"{path} импортирует {name}"


def test_services_do_not_import_web_layer():
    for path in _files("bot/services") + _files("bot/sources") + _files("bot/storage"):
        for name in imports_of(path):
            assert not name.startswith("bot.web"), f"{path} зависит от веб-слоя"


def test_web_layer_does_not_import_telegram_layer():
    for path in _files("bot/web"):
        for name in imports_of(path):
            assert not name.startswith("bot.telegram"), f"{path} зависит от bot.telegram"
            assert _root_of(name) != "aiogram", f"{path} импортирует aiogram"


def test_web_layer_does_not_import_concrete_source():
    for path in _files("bot/web"):
        for name in imports_of(path):
            assert name != "bot.sources.thermos", f"{path} знает конкретную площадку"


def test_aiohttp_only_in_web_and_main_wiring():
    allowed = {ROOT / "bot" / "web"}
    for path in (ROOT / "bot").rglob("*.py"):
        if any(parent in allowed for parent in path.parents):
            continue
        assert "aiohttp" not in {_root_of(n) for n in imports_of(path)}, (
            f"{path} импортирует aiohttp вне bot/web"
        )


def test_requirements_not_changed_for_mini_app():
    text = (ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    assert "aiohttp" not in text
