"""Статические запреты сканера: фронт без опасных приёмов, слои без лишних импортов."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_webapp_js_has_no_dangerous_dom_or_eval():
    text = (ROOT / "webapp" / "app.js").read_text(encoding="utf-8")
    for forbidden in ("inner" + "HTML", "outer" + "HTML", "document" + ".write"):
        assert forbidden not in text, f"webapp/app.js содержит {forbidden}"
    assert not re.search(r"\beval\s*\(", text)
    assert not re.search(r"new\s+Function\s*\(", text)


def test_services_sources_storage_do_not_import_aiohttp_or_aiogram():
    for rel in ("bot/services", "bot/sources", "bot/storage"):
        for path in sorted((ROOT / rel).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            roots = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    roots.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    roots.add(node.module.split(".")[0])
            assert "aiohttp" not in roots, f"{path} импортирует aiohttp"
            assert "aiogram" not in roots, f"{path} импортирует aiogram"


def test_gem_scoring_is_pure_no_network_libs():
    path = ROOT / "bot" / "services" / "gem_scoring.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    for forbidden in ("aiohttp", "aiogram", "httpx", "urllib", "socket", "requests"):
        assert forbidden not in roots, f"gem_scoring импортирует {forbidden}"
