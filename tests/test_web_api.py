"""JSON API Mini App через aiohttp TestClient: статусы, лимиты, форматы, заголовки.

Сеть не используется: источник — FakeGiftSource, SQLite — во временной папке.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.services.notification_service import CheckBusyError
from bot.sources.exceptions import SourceNetworkError
from bot.sources.models import (
    Attribute,
    BuyOrderLevel,
    BuyOrderResult,
    BuyOrderTop,
    Collection,
    CollectionAttributes,
    Lot,
    SearchResult,
)
from bot.web import api
from bot.web.server import WebConfig, WebServices, create_app
from tests.fakes import FakeGiftSource, make_lot
from tests.web_helpers import BOT_TOKEN, OWNER_ID, build_services, owner_init_data

ROOT = Path(__file__).resolve().parents[1]


def run(coro):
    return asyncio.run(coro)


def make_app(tmp_path: Path, source, *, with_notifications: bool = True, notifications=None):
    storage, gift, filters, default_notifications = build_services(
        tmp_path, source, with_notifications=with_notifications
    )
    config = WebConfig(
        host="127.0.0.1",
        port=0,
        bot_token=BOT_TOKEN,
        owner_id=OWNER_ID,
        webapp_dir=ROOT / "webapp",
    )
    services = WebServices(
        source=source,
        gift=gift,
        filters=filters,
        storage=storage,
        notifications=notifications if notifications is not None else default_notifications,
    )
    return create_app(config, services), storage


def with_client(tmp_path, source, scenario, **kwargs):
    """Запустить сценарий с клиентом; время владельца фиксируем через auth_date=now."""

    async def main():
        app, storage = make_app(tmp_path, source, **kwargs)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            return await scenario(client)
        finally:
            await client.close()
            storage.close()

    return run(main())


def fresh_headers():
    return {"X-Telegram-Init-Data": owner_init_data(auth_date=int(time.time()))}


def collections_source(extra_lots=()):
    collections = [
        Collection(
            name="Xmas Stocking",
            thumbnail_url="https://cdn.example.com/xmas.png",
            gifts_count=100,
            floor_nano=5_000_000_000,
        ),
    ]
    lots = [
        make_lot(
            external_id=f"id-{i}",
            price_nano=(i + 1) * 1_000_000_000,
            model="Snow",
            number=i + 1,
        )
        for i in range(12)
    ]
    lots.extend(extra_lots)
    return FakeGiftSource(
        collections=collections,
        attributes={
            "Xmas Stocking": CollectionAttributes(
                name="Xmas Stocking",
                models=[Attribute(name="Snow", rarity_per_mille=30)],
                backdrops=[Attribute(name="Red", rarity_per_mille=50)],
                symbols=[],
            )
        },
        search_result=SearchResult(items=lots, count=40, page=1, pages=2),
    )


# -- авторизация и заголовки ---------------------------------------------------


def test_missing_header_is_401_json_without_traceback(tmp_path):
    async def scenario(client):
        response = await client.get("/api/collections")
        assert response.status == 401
        body = await response.json()
        assert set(body) == {"error"}
        assert "Traceback" not in body["error"]
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_foreign_user_is_403(tmp_path):
    foreign = {"X-Telegram-Init-Data": owner_init_data(auth_date=int(time.time()), user_id=OWNER_ID + 5)}

    async def scenario(client):
        response = await client.get("/api/status", headers=foreign)
        assert response.status == 403
        return (await response.json())["error"]

    assert "владельца" in with_client(tmp_path, collections_source(), scenario)


def test_user_id_in_query_is_not_trusted(tmp_path):
    # user_id из query не должен подменять initData.
    async def scenario(client):
        response = await client.get(f"/api/collections?user_id={OWNER_ID}")
        assert response.status == 401
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_security_headers_on_api(tmp_path):
    async def scenario(client):
        response = await client.get("/api/collections", headers=fresh_headers())
        assert response.status == 200
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["Referrer-Policy"] == "no-referrer"
        assert response.headers["Cache-Control"] == "no-store"
        csp = response.headers["Content-Security-Policy"]
        assert "default-src 'self'" in csp
        assert "script-src 'self'" in csp
        assert "img-src 'self' https:" in csp
        assert "unsafe-inline" not in csp
        assert "Access-Control-Allow-Origin" not in response.headers
        return True

    assert with_client(tmp_path, collections_source(), scenario)


# -- коллекции и поиск --------------------------------------------------------------


def test_collections_return_price_as_strings(tmp_path):
    async def scenario(client):
        response = await client.get("/api/collections", headers=fresh_headers())
        data = await response.json()
        item = data["collections"][0]
        assert item["name"] == "Xmas Stocking"
        assert item["floor_ton"] == "5"
        assert item["floor_nano"] == "5000000000"
        assert isinstance(item["floor_nano"], str)
        assert item["image_url"] == "https://cdn.example.com/xmas.png"
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_attributes_unknown_collection_is_404(tmp_path):
    async def scenario(client):
        response = await client.get("/api/collections/Nope%20Nope/attributes", headers=fresh_headers())
        assert response.status == 404
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_search_returns_at_most_ten_lots_and_string_prices(tmp_path):
    async def scenario(client):
        response = await client.post(
            "/api/search", json={"collection": "Xmas Stocking"}, headers=fresh_headers()
        )
        assert response.status == 200
        data = await response.json()
        assert data["limit"] == 10
        assert len(data["lots"]) == 10
        assert data["count"] == 40
        first = data["lots"][0]
        assert first["price_ton"] == "1"
        assert first["price_nano"] == "1000000000"
        assert first["url"] == "https://t.me/nft/XmasStocking-1"
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_search_rejects_float_price(tmp_path):
    async def scenario(client):
        response = await client.post(
            "/api/search",
            json={"collection": "Xmas Stocking", "price_min_ton": 5.5, "price_max_ton": 7},
            headers=fresh_headers(),
        )
        assert response.status == 400
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_search_rejects_bool_price(tmp_path):
    async def scenario(client):
        response = await client.post(
            "/api/search",
            json={"collection": "Xmas Stocking", "price_min_ton": True, "price_max_ton": "7"},
            headers=fresh_headers(),
        )
        assert response.status == 400
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_search_only_max_price_is_200_and_sends_do_with_min_zero(tmp_path):
    # Как в /search бота: одна верхняя граница допустима; нижняя — 0 (добавляет парсер).
    source = collections_source()

    async def scenario(client):
        response = await client.post(
            "/api/search",
            json={"collection": "Xmas Stocking", "price_max_ton": "7.5"},
            headers=fresh_headers(),
        )
        assert response.status == 200
        data = await response.json()
        assert data["lots"]
        return True

    # FakeGiftSource не фильтрует по цене; проверяем, что уходит в источник.
    assert with_client(tmp_path, source, scenario)
    sent = source.search_calls[-1]
    assert sent.price_min == 0
    assert sent.price_max == 7_500_000_000


def test_search_only_min_price_is_400_like_bot(tmp_path):
    # Бот отклоняет «от» без «до» (Thermos требует верхнюю границу) — API то же самое.
    source = collections_source()

    async def scenario(client):
        response = await client.post(
            "/api/search",
            json={"collection": "Xmas Stocking", "price_min_ton": "5"},
            headers=fresh_headers(),
        )
        assert response.status == 400
        assert "price_max_ton" in (await response.json())["error"]
        return True

    assert with_client(tmp_path, source, scenario)
    assert source.search_calls == []


def test_search_both_bounds_send_from_and_to(tmp_path):
    source = collections_source()

    async def scenario(client):
        response = await client.post(
            "/api/search",
            json={"collection": "Xmas Stocking", "price_min_ton": "2", "price_max_ton": "4"},
            headers=fresh_headers(),
        )
        assert response.status == 200
        return True

    assert with_client(tmp_path, source, scenario)
    sent = source.search_calls[-1]
    assert (sent.price_min, sent.price_max) == (2_000_000_000, 4_000_000_000)


def test_deal_only_max_price_is_200(tmp_path):
    subject = make_lot(external_id="s", price_nano=5_000_000_000, model="Snow", number=1)
    next_lot = make_lot(external_id="n", price_nano=9_000_000_000, model="Snow", number=2)
    source = collections_source()
    source.search_result = SearchResult(items=[subject, next_lot], count=2, page=1, pages=1)

    async def scenario(client):
        response = await client.post(
            "/api/deal",
            json={"collection": "Xmas Stocking", "price_max_ton": "10"},
            headers=fresh_headers(),
        )
        assert response.status == 200
        data = await response.json()
        assert data["found"] is True
        assert data["subject"]["price_ton"] == "5"
        # Как в боте: «до» для /deal применяется к выбору основного лота.
        assert any("до=" in note for note in data["notes"])
        return True

    assert with_client(tmp_path, source, scenario)


def test_deal_only_min_price_is_400(tmp_path):
    async def scenario(client):
        response = await client.post(
            "/api/deal",
            json={"collection": "Xmas Stocking", "price_min_ton": "5"},
            headers=fresh_headers(),
        )
        assert response.status == 400
        return True

    assert with_client(tmp_path, collections_source(), scenario)


@pytest.mark.parametrize(
    "bad_value",
    ["Snow\nзначит", "Snow\rX", "Snow\tX", "Snow\x00X"],
)
def test_name_with_line_break_or_control_char_is_400_with_clear_message(tmp_path, bad_value):
    # Раньше переводы строк сворачивались в пробелы и проходили молча.
    async def scenario(client):
        response = await client.post(
            "/api/search",
            json={"collection": "Xmas Stocking", "model": bad_value},
            headers=fresh_headers(),
        )
        assert response.status == 400
        message = (await response.json())["error"]
        assert "недопустимые символы" in message
        assert "«model»" in message
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_collection_with_newline_is_rejected_before_lookup(tmp_path):
    source = collections_source()

    async def scenario(client):
        response = await client.post(
            "/api/search",
            json={"collection": "Xmas\nStocking"},
            headers=fresh_headers(),
        )
        assert response.status == 400
        return True

    assert with_client(tmp_path, source, scenario)
    assert source.search_calls == []


def test_search_rejects_separator_characters(tmp_path):
    async def scenario(client):
        response = await client.post(
            "/api/search",
            json={"collection": "Xmas Stocking", "model": "Snow; до=0"},
            headers=fresh_headers(),
        )
        assert response.status == 400
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_search_unknown_marketplace_is_400(tmp_path):
    async def scenario(client):
        response = await client.post(
            "/api/search",
            json={"collection": "Xmas Stocking", "marketplace": "EVIL"},
            headers=fresh_headers(),
        )
        assert response.status == 400
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_search_unknown_collection_is_404(tmp_path):
    async def scenario(client):
        response = await client.post(
            "/api/search", json={"collection": "Не существует"}, headers=fresh_headers()
        )
        assert response.status == 404
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_search_source_error_is_502_without_details(tmp_path):
    source = collections_source()
    source.search_error = SourceNetworkError("секретный адрес https://internal.example")

    async def scenario(client):
        response = await client.post(
            "/api/search", json={"collection": "Xmas Stocking"}, headers=fresh_headers()
        )
        assert response.status == 502
        text = (await response.json())["error"]
        assert "internal.example" not in text
        return True

    assert with_client(tmp_path, source, scenario)


def test_body_too_large_is_rejected(tmp_path):
    async def scenario(client):
        response = await client.post(
            "/api/search",
            data=b"{" + b"x" * (api.MAX_BODY_BYTES + 10) + b"}",
            headers={**fresh_headers(), "Content-Type": "application/json"},
        )
        assert response.status in (400, 413)
        return (await response.json())["error"]

    assert with_client(tmp_path, collections_source(), scenario)


def test_unknown_api_path_returns_json_404(tmp_path):
    async def scenario(client):
        response = await client.get("/api/nothing-here", headers=fresh_headers())
        assert response.status == 404
        assert "error" in await response.json()
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_wrong_method_is_405_json(tmp_path):
    async def scenario(client):
        response = await client.delete("/api/search", headers=fresh_headers())
        assert response.status == 405
        assert "error" in await response.json()
        return True

    assert with_client(tmp_path, collections_source(), scenario)


# -- сделка -----------------------------------------------------------------------


def test_deal_returns_difference_floor_and_scale(tmp_path):
    subject = make_lot(external_id="s", price_nano=5_000_000_000, model="Snow")
    next_lot = make_lot(external_id="n", price_nano=10_000_000_000, model="Snow")
    source = collections_source(extra_lots=[])
    source.search_result = SearchResult(items=[subject, next_lot], count=2, page=1, pages=1)
    source.buy_order_result = BuyOrderResult(
        levels=[BuyOrderLevel(price_nano=4_000_000_000)],
        top=BuyOrderTop(price_nano=4_000_000_000, marketplace="MRKT", model="Snow"),
    )

    async def scenario(client):
        response = await client.post(
            "/api/deal", json={"collection": "Xmas Stocking"}, headers=fresh_headers()
        )
        assert response.status == 200
        data = await response.json()
        assert data["found"] is True
        assert data["subject"]["price_ton"] == "5"
        assert data["next_lot"]["price_ton"] == "10"
        assert data["difference_percent"] == "50"
        assert data["floor"]["floor_ton"] == "5"
        assert data["buy_order"]["status"] == "top"
        assert data["buy_order"]["price_ton"] == "4"
        labels = {point["label"] for point in data["scale"]}
        assert {"Наш лот", "Следующий похожий", "Floor коллекции", "Лучшая заявка"} <= labels
        assert all(isinstance(point["nano"], str) for point in data["scale"])
        assert "История продаж не учтена" in data["scope"]
        assert "до вычета комиссий" in data["disclaimer"]
        return True

    assert with_client(tmp_path, source, scenario)


# -- фильтры ----------------------------------------------------------------------


def test_filters_limit_is_five(tmp_path):
    async def scenario(client):
        statuses = []
        for index in range(6):
            response = await client.post(
                "/api/filters",
                json={"collection": "Xmas Stocking", "model": "Snow", "min_diff_percent": str(10 + index)},
                headers=fresh_headers(),
            )
            statuses.append(response.status)
        assert statuses == [200, 200, 200, 200, 200, 400]
        listing = await (await client.get("/api/filters", headers=fresh_headers())).json()
        assert listing["count"] == 5
        assert listing["limit"] == 5
        return True

    assert with_client(tmp_path, collections_source(), scenario)


@pytest.mark.parametrize("percent", [0, "0", "100", "99.5x", -5, 12.5, True])
def test_filter_percent_out_of_contract_is_400(tmp_path, percent):
    async def scenario(client):
        response = await client.post(
            "/api/filters",
            json={"collection": "Xmas Stocking", "min_diff_percent": percent},
            headers=fresh_headers(),
        )
        assert response.status == 400
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_filter_percent_99_is_accepted(tmp_path):
    async def scenario(client):
        response = await client.post(
            "/api/filters",
            json={"collection": "Xmas Stocking", "min_diff_percent": "99"},
            headers=fresh_headers(),
        )
        assert response.status == 200
        data = await response.json()
        assert data["filter"]["min_diff_percent"] == "99"
        return True

    assert with_client(tmp_path, collections_source(), scenario)


@pytest.mark.parametrize("price", ["9999999999", "99999999999999"])
def test_filter_price_beyond_sqlite_or_format_is_400(tmp_path, price):
    async def scenario(client):
        response = await client.post(
            "/api/filters",
            json={"collection": "Xmas Stocking", "max_price_ton": price, "min_diff_percent": "10"},
            headers=fresh_headers(),
        )
        assert response.status == 400
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_filter_price_float_is_400(tmp_path):
    async def scenario(client):
        response = await client.post(
            "/api/filters",
            json={"collection": "Xmas Stocking", "max_price_ton": 8.5},
            headers=fresh_headers(),
        )
        assert response.status == 400
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_delete_filter_validates_id(tmp_path):
    async def scenario(client):
        assert (await client.delete("/api/filters/0", headers=fresh_headers())).status == 400
        assert (await client.delete("/api/filters/abc", headers=fresh_headers())).status == 400
        huge = str(2**63)
        assert (await client.delete(f"/api/filters/{huge}", headers=fresh_headers())).status == 400
        assert (await client.delete("/api/filters/77", headers=fresh_headers())).status == 404
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_add_then_delete_filter(tmp_path):
    async def scenario(client):
        created = await client.post(
            "/api/filters", json={"collection": "Xmas Stocking"}, headers=fresh_headers()
        )
        filter_id = (await created.json())["filter"]["id"]
        deleted = await client.delete(f"/api/filters/{filter_id}", headers=fresh_headers())
        assert deleted.status == 200
        return True

    assert with_client(tmp_path, collections_source(), scenario)


# -- статус, пауза, проверка --------------------------------------------------------


def test_status_without_notifications_is_502(tmp_path):
    async def scenario(client):
        response = await client.get("/api/status", headers=fresh_headers())
        assert response.status == 502
        return True

    assert with_client(tmp_path, collections_source(), scenario, with_notifications=False)


def test_status_and_pause_resume(tmp_path):
    async def scenario(client):
        status = await (await client.get("/api/status", headers=fresh_headers())).json()
        assert status["paused"] is False
        assert status["max_per_hour"] > 0
        paused = await client.post("/api/notifications/pause", headers=fresh_headers())
        assert paused.status == 200
        status = await (await client.get("/api/status", headers=fresh_headers())).json()
        assert status["paused"] is True
        resumed = await client.post("/api/notifications/resume", headers=fresh_headers())
        assert resumed.status == 200
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_manual_check_empty_and_cooldown(tmp_path):
    async def scenario(client):
        first = await client.post("/api/filters/check", headers=fresh_headers())
        assert first.status == 200
        data = await first.json()
        assert data["deals"] == []
        assert data["disclaimer"]
        second = await client.post("/api/filters/check", headers=fresh_headers())
        assert second.status == 429
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_manual_check_busy_is_429(tmp_path):
    class BusyNotifications:
        def manual_check(self):
            raise CheckBusyError("автоматическая проверка занята")

    async def scenario(client):
        response = await client.post("/api/filters/check", headers=fresh_headers())
        assert response.status == 429
        return True

    assert with_client(
        tmp_path, collections_source(), scenario, notifications=BusyNotifications()
    )


# -- безопасность выдачи ссылок и картинок ----------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    ["javascript:alert(1)", "http://insecure.example/x.png", "data:image/png;base64,AAAA", "https://a b.example/x"],
)
def test_lot_image_only_https(bad_url):
    lot = make_lot()
    lot = Lot(**{**lot.__dict__, "image_url": bad_url})
    assert api.lot_json(lot)["image_url"] is None


def test_lot_image_https_is_kept():
    lot = make_lot()
    lot = Lot(**{**lot.__dict__, "image_url": "https://cdn.example.com/a.png"})
    assert api.lot_json(lot)["image_url"] == "https://cdn.example.com/a.png"


def test_lot_button_url_is_t_me_nft_only():
    lot = make_lot(collection="Xmas Stocking", number=7)
    payload = api.lot_json(lot)
    assert payload["url"] == "https://t.me/nft/XmasStocking-7"
    no_number = api.lot_json(make_lot(number=None))
    assert no_number["url"] is None


# -- статика ----------------------------------------------------------------------


def test_static_index_and_js_are_served_with_safe_types(tmp_path):
    async def scenario(client):
        index = await client.get("/")
        assert index.status == 200
        assert index.headers["Content-Type"].startswith("text/html")
        assert index.headers["X-Content-Type-Options"] == "nosniff"
        js = await client.get("/app.js")
        assert js.status == 200
        assert "javascript" in js.headers["Content-Type"]
        return True

    assert with_client(tmp_path, collections_source(), scenario)


@pytest.mark.parametrize(
    "path",
    [
        "/../bot/main.py",
        "/%2e%2e/bot/main.py",
        "/%2e%2e%2fbot%2fmain.py",
        "/..%5cbot%5cmain.py",
        "/.env",
        "/%2eenv",
        "/app.js%00.txt",
        "/../.env",
        "/nonexistent.html",
        "/data/bot.db",
    ],
)
def test_path_traversal_and_hidden_files_are_not_served(tmp_path, path):
    async def scenario(client):
        response = await client.get(path)
        body = await response.read()
        assert response.status == 404
        assert b"BOT_TOKEN" not in body
        assert b"import " not in body
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_static_routes_do_not_require_init_data(tmp_path):
    async def scenario(client):
        response = await client.get("/style.css")
        assert response.status == 200
        return True

    assert with_client(tmp_path, collections_source(), scenario)


def test_token_and_auth_key_are_not_in_frontend():
    for path in (ROOT / "webapp").iterdir():
        text = path.read_text(encoding="utf-8")
        assert "BOT_TOKEN" not in text
        assert "X_AUTH_KEY" not in text


def test_security_headers_also_on_errors_and_static_404(tmp_path):
    async def scenario(client):
        unauthorized = await client.get("/api/collections")
        assert unauthorized.status == 401
        assert unauthorized.headers.get("X-Content-Type-Options") == "nosniff"
        assert unauthorized.headers.get("Referrer-Policy") == "no-referrer"
        assert "script-src 'self'" in unauthorized.headers.get("Content-Security-Policy", "")
        missing = await client.get("/no-such-file.html")
        assert missing.status == 404
        assert missing.headers.get("X-Content-Type-Options") == "nosniff"
        assert "script-src 'self'" in missing.headers.get("Content-Security-Policy", "")
        return True

    assert with_client(tmp_path, collections_source(), scenario)
