"""POST /api/scan: авторизация владельца, строгая валидация, выдача находок."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from bot.services.scanner_service import ScannerService
from bot.sources.models import Attribute, Collection, CollectionAttributes, SearchResult
from bot.web.server import WebConfig, WebServices, create_app
from tests.fakes import FakeGiftSource, make_lot
from tests.web_helpers import BOT_TOKEN, OWNER_ID, build_services, owner_init_data

ROOT = Path(__file__).resolve().parents[1]
TON = 1_000_000_000


def run(coro):
    return asyncio.run(coro)


def fresh_headers():
    return {"X-Telegram-Init-Data": owner_init_data(auth_date=int(time.time()))}


def scan_source():
    lots = [
        make_lot(
            marketplace="PORTALS", external_id="rare", price_nano=5 * TON,
            model="RareRed", number=777,
        ),
        make_lot(
            marketplace="PORTALS", external_id="plain", price_nano=9 * TON,
            model="Common", number=124568,
        ),
        make_lot(
            marketplace="MRKT", external_id="foreign", price_nano=1 * TON,
            model="RareRed", number=777,
        ),
    ]
    return FakeGiftSource(
        collections=[Collection(name="Xmas Stocking")],
        attributes={
            "Xmas Stocking": CollectionAttributes(
                name="Xmas Stocking",
                models=[
                    Attribute(name="RareRed", rarity_per_mille=5, floor_nano=10 * TON),
                    Attribute(name="Common", rarity_per_mille=500, floor_nano=6 * TON),
                ],
                backdrops=[],
                symbols=[],
            )
        },
        search_result=SearchResult(items=lots, count=len(lots), page=1, pages=1),
    )


def make_app(tmp_path: Path, source):
    storage, gift, filters, notifications = build_services(tmp_path, source)
    scanner = ScannerService(source, storage, image_fetcher=lambda url: None)
    config = WebConfig(
        host="127.0.0.1", port=0, bot_token=BOT_TOKEN, owner_id=OWNER_ID,
        webapp_dir=ROOT / "webapp",
    )
    services = WebServices(
        source=source, gift=gift, filters=filters, storage=storage,
        notifications=notifications, scanner=scanner,
    )
    return create_app(config, services), storage, scanner


def with_client(tmp_path, source, scenario):
    async def main():
        app, storage, _scanner = make_app(tmp_path, source)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            return await scenario(client, storage)
        finally:
            await client.close()
            storage.close()

    return run(main())


def test_scan_without_init_data_is_401(tmp_path):
    async def scenario(client, _storage):
        response = await client.post("/api/scan", json={"collection": "Xmas Stocking"})
        assert response.status == 401
        assert "Traceback" not in (await response.json())["error"]
        return True

    assert with_client(tmp_path, scan_source(), scenario)


def test_scan_with_foreign_init_data_is_403(tmp_path):
    foreign = {
        "X-Telegram-Init-Data": owner_init_data(
            auth_date=int(time.time()), user_id=OWNER_ID + 5
        )
    }

    async def scenario(client, _storage):
        response = await client.post(
            "/api/scan", json={"collection": "Xmas Stocking"}, headers=foreign
        )
        assert response.status == 403
        return True

    assert with_client(tmp_path, scan_source(), scenario)


def test_scan_owner_200_default_portals_and_reasons(tmp_path):
    source = scan_source()

    async def scenario(client, _storage):
        response = await client.post(
            "/api/scan", json={"collection": "Xmas Stocking"}, headers=fresh_headers()
        )
        assert response.status == 200
        data = await response.json()
        assert data["collection"] == "Xmas Stocking"
        assert data["markets"] == ["PORTALS"]
        assert data["count"] == 1
        hit = data["lots"][0]
        assert hit["external_id"] == "rare"
        assert hit["price_ton"] == "5"
        assert hit["price_nano"] == str(5 * TON)
        assert hit["model_floor_ton"] == "10"
        assert hit["model_floor_discount_percent"] == "50"
        assert hit["rare_model"] is True
        assert hit["nice_number"] is True
        assert any("редкая модель" in r for r in hit["reasons"])
        assert "bid-orders" in " ".join(data["limitations"])
        assert "Потенциально интересный лот на PORTALS" in data["disclaimer"]
        assert hit["url"] == "https://t.me/nft/XmasStocking-777"
        return True

    assert with_client(tmp_path, source, scenario)
    assert source.search_calls[-1].markets == ["PORTALS"]


def test_scan_validation_is_strict(tmp_path):
    source = scan_source()

    async def scenario(client, _storage):
        cases = [
            {"collection": "Xmas Stocking", "max_price_ton": 7.5},  # float запрещён
            {"collection": "Xmas Stocking", "max_price_ton": True},
            {"collection": "Xmas Stocking", "marketplace": "NOPE"},
            {"collection": "Xmas Stocking", "require_monochrome": "yes"},
            {"collection": "Xmas Stocking", "min_discount_model_pct": "150"},
            {"collection": "Xmas Stocking", "max_pages": 99},
            {"collection": "Xmas Stocking; монохром"},  # разделители в имени запрещены
            {},  # нет коллекции
        ]
        for body in cases:
            response = await client.post("/api/scan", json=body, headers=fresh_headers())
            assert response.status == 400, body
        return True

    assert with_client(tmp_path, source, scenario)
    assert source.search_calls == []  # ни один битый запрос не дошёл до источника


def test_scan_save_rule_persists(tmp_path):
    source = scan_source()

    async def scenario(client, storage):
        response = await client.post(
            "/api/scan",
            json={"collection": "Xmas Stocking", "require_rare_model": True, "save_rule": True},
            headers=fresh_headers(),
        )
        assert response.status == 200
        data = await response.json()
        assert data["saved_rule_id"] is not None
        rules = storage.list_scan_rules()
        assert len(rules) == 1
        assert rules[0].collection == "Xmas Stocking"
        assert rules[0].require_rare_model is True
        assert rules[0].enabled is True
        return True

    assert with_client(tmp_path, source, scenario)


def test_scan_unknown_collection_is_404(tmp_path):
    async def scenario(client, _storage):
        response = await client.post(
            "/api/scan", json={"collection": "No Such Collection"}, headers=fresh_headers()
        )
        assert response.status == 404
        return True

    assert with_client(tmp_path, scan_source(), scenario)
