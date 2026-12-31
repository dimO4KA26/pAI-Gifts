"""Статический контроль webapp/: без innerHTML/eval, без inline-скриптов, без токенов."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEBAPP = ROOT / "webapp"

FORBIDDEN_JS = [
    r"\binnerHTML\b",
    r"\bouterHTML\b",
    r"\binsertAdjacentHTML\b",
    r"\beval\s*\(",
    r"\bnew\s+Function\b",
    r"\bdocument\.write",
    r"setTimeout\s*\(\s*[\"'`]",
    r"setInterval\s*\(\s*[\"'`]",
    r"BOT_TOKEN",
    r"X_AUTH_KEY",
]


class _Scan(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.inline_scripts = 0
        self.external_scripts: list[str] = []
        self.inline_handlers: list[str] = []
        self.style_attrs: list[str] = []
        self.ids: list[str] = []

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        if tag == "script":
            if "src" in data:
                self.external_scripts.append(data["src"] or "")
            else:
                self.inline_scripts += 1
        for name in data:
            if name.startswith("on"):
                self.inline_handlers.append(f"{tag}.{name}")
        if "style" in data:
            self.style_attrs.append(tag)
        if "id" in data and data["id"]:
            self.ids.append(data["id"])


def _scan_index() -> _Scan:
    scan = _Scan()
    scan.feed((WEBAPP / "index.html").read_text(encoding="utf-8"))
    return scan


def test_app_js_has_no_dangerous_dom_apis():
    text = (WEBAPP / "app.js").read_text(encoding="utf-8")
    for pattern in FORBIDDEN_JS:
        assert not re.search(pattern, text), f"в app.js найдено: {pattern}"


def test_index_has_no_inline_script_or_handlers():
    scan = _scan_index()
    assert scan.inline_scripts == 0
    assert scan.inline_handlers == []
    assert scan.style_attrs == []
    assert scan.external_scripts == ["app.js"] or "app.js" in scan.external_scripts


def test_index_has_no_secrets_and_no_remote_assets():
    text = (WEBAPP / "index.html").read_text(encoding="utf-8")
    assert "http://" not in text
    assert "https://" not in text
    for pattern in FORBIDDEN_JS:
        assert not re.search(pattern, text)


def test_style_has_no_remote_fonts_or_imports():
    text = (WEBAPP / "style.css").read_text(encoding="utf-8")
    assert "@import" not in text
    assert "url(http" not in text
    assert "url(https" not in text


def test_app_js_uses_textcontent_for_api_data():
    text = (WEBAPP / "app.js").read_text(encoding="utf-8")
    assert "textContent" in text
    assert "createElement" in text


def test_images_are_lazy_and_no_referrer():
    text = (WEBAPP / "app.js").read_text(encoding="utf-8")
    assert 'loading: "lazy"' in text
    assert 'referrerpolicy: "no-referrer"' in text


def test_mandatory_disclaimer_text_present():
    text = (WEBAPP / "app.js").read_text(encoding="utf-8")
    assert (
        "Цены выставления до вычета комиссий. История продаж не учтена. "
        "Данные могут быть из кэша. Ссылки только на t.me/nft."
    ) in text


def test_bottom_tabs_present():
    scan = _scan_index()
    text = (WEBAPP / "index.html").read_text(encoding="utf-8")
    for label in ("Поиск", "Сравнение", "Фильтры", "Находки", "Статус"):
        assert f"<span>{label}</span>" in text
    assert len(re.findall(r'class="tab( active)?"', text)) == 5
    assert "<svg" in text
    # Вкладка «Находки»: маркет по умолчанию PORTALS и экран скана на месте.
    assert 'value="PORTALS" selected' in text
    assert 'id="screen-scan"' in text
    assert 'id="scan-monochrome"' in text
    assert 'id="scan-run"' in text


def test_app_js_has_no_hardcoded_snow_red_hints():
    # Подсказки не должны предлагать Snow/Red для Xmas Stocking (правило задачи).
    text = (WEBAPP / "app.js").read_text(encoding="utf-8")
    assert "Xmas Stocking" in text
    assert "placeholder: \"например, Xmas Stocking\"" in text
    assert '"Snow"' not in text
    assert '"Red"' not in text


def test_session_storage_is_guarded_by_try_catch():
    # Хранилище может быть запрещено в WebView: каждое обращение — под try/catch.
    text = (WEBAPP / "app.js").read_text(encoding="utf-8")
    assert "sessionStorage" in text
    for call in ("sessionStorage.setItem", "sessionStorage.getItem"):
        index = text.index(call)
        window = text[max(0, index - 200):index]
        assert "try {" in window, f"{call} вне try/catch"


def test_scan_screen_has_multiselect_autocomplete_and_mono_button():
    text = (WEBAPP / "index.html").read_text(encoding="utf-8")
    js = (WEBAPP / "app.js").read_text(encoding="utf-8")

    # Мультивыбор: чипы, очистка, счётчик, кастомные подсказки (без datalist).
    for element_id in (
        'id="scan-selected-chips"',
        'id="scan-clear-collections"',
        'id="scan-collections-count"',
        'id="scan-suggestions"',
        'id="scan-collection"',
    ):
        assert element_id in text, element_id
    scan_input = re.search(r'id="scan-collection"[^>]*>', text)
    assert scan_input is not None
    assert "list=" not in scan_input.group(0)
    assert ">Очистить<" in text

    # Кнопка «Монохром» и переключатель показа монохрома.
    assert 'id="scan-monochrome-run"' in text
    assert ">Монохром<" in text
    assert 'id="scan-mono-filter"' in text
    assert '<option value="all" selected>Все</option>' in text
    assert '<option value="curated">Только @gifts_monochrome</option>' in text
    assert '<option value="color">Только по цвету</option>' in text

    # Логика на чистом JS: лимит 10, клавиатура, пустая выдача, collections-массив.
    for needle in (
        "SCAN_MAX_COLLECTIONS = 10",
        "collections: scanState.collections.slice()",
        "ArrowDown",
        "ArrowUp",
        "Escape",
        "Ничего не найдено",
        "require_monochrome",
        "@gifts_monochrome (ручная подборка)",
        "цвет иконки (приближённо)",
        "curated_monochrome",
        "color_match",
    ):
        assert needle in js, needle
    assert "inner" + "HTML" not in js


def test_no_third_party_telegram_script_is_loaded():
    # Строгая CSP (script-src 'self'): сторонний telegram-web-app.js не подключаем.
    text = (WEBAPP / "index.html").read_text(encoding="utf-8")
    assert "telegram-web-app.js" not in text
    assert "telegram.org" not in text
