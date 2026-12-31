"""Маршруты aiohttp: JSON API под /api/ и раздача статики из webapp/.

Статика: только файлы внутри каталога webapp/. Путь нормализуется и
проверяется на выход за пределы каталога (path traversal), скрытые файлы
(имя с точки) и служебные символы отклоняются. Раздача не требует initData:
сама страница без данных; данные отдаёт только /api/* с проверкой.
"""

from __future__ import annotations

from pathlib import Path

from aiohttp import web

from bot.web import api

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".webmanifest": "application/manifest+json",
}


def _safe_static_path(webapp_dir: Path, tail: str) -> Path:
    """Вернуть путь к файлу внутри webapp_dir или поднять 404."""
    relative = tail or "index.html"
    if "\\" in relative or "\x00" in relative:
        raise web.HTTPNotFound()
    parts = relative.split("/")
    if any(part in ("", ".", "..") or part.startswith(".") for part in parts):
        raise web.HTTPNotFound()
    root = webapp_dir.resolve()
    target = (root / relative).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise web.HTTPNotFound()
    if target.suffix.lower() not in CONTENT_TYPES:
        raise web.HTTPNotFound()
    return target


def register_routes(app: web.Application, webapp_dir: Path) -> None:
    """Подключить API и статику. Порядок важен: /api/* регистрируются первыми."""
    app.router.add_get("/api/collections", api.get_collections)
    app.router.add_get("/api/collections/{name}/attributes", api.get_collection_attributes)
    app.router.add_post("/api/search", api.post_search)
    app.router.add_post("/api/deal", api.post_deal)
    app.router.add_get("/api/filters", api.get_filters)
    app.router.add_post("/api/filters", api.post_filter)
    app.router.add_delete("/api/filters/{filter_id}", api.delete_filter)
    app.router.add_post("/api/filters/check", api.post_filters_check)
    app.router.add_post("/api/scan", api.post_scan)
    app.router.add_get("/api/status", api.get_status)
    app.router.add_post("/api/notifications/pause", api.post_pause)
    app.router.add_post("/api/notifications/resume", api.post_resume)

    async def static_handler(request: web.Request) -> web.StreamResponse:
        tail = request.match_info.get("tail", "")
        target = _safe_static_path(webapp_dir, tail)
        return web.FileResponse(
            target, headers={"Content-Type": CONTENT_TYPES[target.suffix.lower()]}
        )

    app.router.add_get("/{tail:.*}", static_handler)
