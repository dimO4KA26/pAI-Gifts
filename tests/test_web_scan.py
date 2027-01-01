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
    scanner = ScannerService(
        source, storage, image_fetcher=lambda url: None, monochrome_catalog=storage
    )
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


# -- несколько коллекций в одном скане -------------------------------------------


class MultiCollectionSource(FakeGiftSource):
    """Фейк с отдельными результатами поиска по каждой коллекции."""

    def __init__(self, results_by_collection):
        super().__init__(
            collections=[Collection(name=name) for name in results_by_collection],
            attributes={
                name: CollectionAttributes(
                    name=name,
                    models=[Attribute(name="RareRed", rarity_per_mille=5, floor_nano=10 * TON)],
                    backdrops=[],
                    symbols=[],
                )
                for name in results_by_collection
            },
        )
        self._results_by_collection = results_by_collection

    def search_lots(self, filters):
        self.search_calls.append(filters)
        items = self._results_by_collection.get(filters.collection or "", [])
        return SearchResult(items=list(items), count=len(items), page=filters.page, pages=1)


def multi_source() -> MultiCollectionSource:
    return MultiCollectionSource(
        {
            "Xmas Stocking": [
                make_lot(
                    marketplace="PORTALS", external_id="xmas-rare", price_nano=5 * TON,
                    collection="Xmas Stocking", model="RareRed", number=777,
                )
            ],
            "Second Gifts": [
                make_lot(
                    marketplace="PORTALS", external_id="second-rare", price_nano=6 * TON,
                    collection="Second Gifts", model="RareRed", number=778,
                )
            ],
        }
    )


def test_scan_multiple_collections_success(tmp_path):
    async def scenario(client, _storage):
        response = await client.post(
            "/api/scan",
            json={"collections": ["Xmas Stocking", "Second Gifts"]},
            headers=fresh_headers(),
        )
        assert response.status == 200
        data = await response.json()
        assert data["collections"] == ["Xmas Stocking", "Second Gifts"]
        assert data["requested_collections"] == ["Xmas Stocking", "Second Gifts"]
        assert data["partial"] is False
        assert data["failed_collections"] == []
        assert data["notes"] == []
        assert data["count"] == 2
        assert {lot["external_id"] for lot in data["lots"]} == {"xmas-rare", "second-rare"}
        assert data["viewed"] == 2
        return True

    assert with_client(tmp_path, multi_source(), scenario)


def test_scan_collections_single_item_and_duplicates(tmp_path):
    async def scenario(client, _storage):
        one = await client.post(
            "/api/scan", json={"collections": ["Xmas Stocking"]}, headers=fresh_headers()
        )
        assert one.status == 200
        assert (await one.json())["collection"] == "Xmas Stocking"

        dupes = await client.post(
            "/api/scan",
            json={"collections": ["Xmas Stocking", " xmas  stocking "]},
            headers=fresh_headers(),
        )
        assert dupes.status == 200
        data = await dupes.json()
        assert data["collections"] == ["Xmas Stocking"]  # дубли схлопнуты
        return True

    assert with_client(tmp_path, multi_source(), scenario)


def test_scan_multiple_collections_validation(tmp_path):
    source = multi_source()

    async def scenario(client, _storage):
        cases = [
            {"collections": []},
            {"collections": ["Xmas Stocking"] * 11},
            {"collections": ["Xmas Stocking", 5]},
            {"collections": ["Xmas Stocking", True]},
            {"collections": ["Xmas Stocking; монохром"]},
            {"collections": ["Bad\nName"]},
            {"collections": ["   "]},
            {"collections": "Xmas Stocking"},
            {"collections": [None]},
        ]
        for body in cases:
            response = await client.post("/api/scan", json=body, headers=fresh_headers())
            assert response.status == 400, body
        return True

    assert with_client(tmp_path, source, scenario)
    assert source.search_calls == []


def test_scan_multiple_collections_partial_failure(tmp_path):
    async def scenario(client, _storage):
        response = await client.post(
            "/api/scan",
            json={"collections": ["Xmas Stocking", "No Such Collection"]},
            headers=fresh_headers(),
        )
        assert response.status == 200
        data = await response.json()
        assert data["partial"] is True
        assert data["failed_collections"] == ["No Such Collection"]
        assert data["collections"] == ["Xmas Stocking"]
        assert data["count"] == 1
        assert data["lots"][0]["external_id"] == "xmas-rare"
        joined_notes = " ".join(data["notes"])
        assert "Не удалось просканировать коллекцию" in joined_notes
        assert "Показаны результаты по остальным" in joined_notes
        assert "«limitations»" not in joined_notes  # сырой traceback не утекает
        return True

    assert with_client(tmp_path, multi_source(), scenario)


def test_scan_multiple_collections_all_fail_is_error(tmp_path):
    async def scenario(client, _storage):
        response = await client.post(
            "/api/scan",
            json={"collections": ["Nope One", "Nope Two"]},
            headers=fresh_headers(),
        )
        assert response.status == 404
        return True

    assert with_client(tmp_path, multi_source(), scenario)


def test_scan_curated_monochrome_fields(tmp_path):
    async def scenario(client, storage):
        storage.upsert_monochrome_combo("Xmas Stocking", "RareRed", None, post_id=10)
        storage.upsert_monochrome_combo("Xmas Stocking", "RareRed", None, post_id=11)
        response = await client.post(
            "/api/scan",
            json={"collection": "Xmas Stocking", "require_monochrome": True},
            headers=fresh_headers(),
        )
        assert response.status == 200
        data = await response.json()
        hit = data["lots"][0]
        assert hit["curated_monochrome"] is True
        assert hit["monochrome_source"] == "curated_monochrome"
        assert hit["curated_seen_count"] == 2
        assert hit["monochrome_combo"]["source_channel"] == "@gifts_monochrome"
        assert hit["monochrome_combo"]["seen_count"] == 2
        assert any("@gifts_monochrome" in reason for reason in hit["reasons"])
        assert any("GRAM" in line for line in data["limitations"])
        return True

    assert with_client(tmp_path, scan_source(), scenario)


def test_api_keeps_comparison_priority_for_single_and_multiple_collections(tmp_path):
    lots = [make_lot(marketplace="PORTALS", external_id=id, collection=collection,
                     price_nano=price*TON, model=model, backdrop="Red", symbol="Moon", number=number)
            for id, collection, price, model, number in [
                ("a-no-pair", "Xmas Stocking", 1, "Other", 124567),
                ("z-gap", "Xmas Stocking", 8, "Snow", 124568),
                ("reference", "Xmas Stocking", 10, "Snow", 124569),
                ("toy", "Toy Bear", 2, "Other", 124570)]]
    source = FakeGiftSource(collections=[Collection("Xmas Stocking"), Collection("Toy Bear")])
    def search(filters):
        source.search_calls.append(filters)
        sample = [s for s in lots if s.collection == filters.collection]
        return SearchResult(sample, len(sample), 1, 1)
    source.search_lots = search

    async def scenario(client, _storage):
        for collections in [["Xmas Stocking"], ["Xmas Stocking", "Toy Bear"]]:
            response = await client.post("/api/scan", json={"collections": collections, "max_price_ton": "9"},
                                         headers=fresh_headers())
            assert response.status == 200
            data = await response.json()
            assert data["lots"][0]["external_id"] == "z-gap"
            assert "comparison" not in data["lots"][0]  # Existing schema, no UI redesign.
        return True
    assert with_client(tmp_path, source, scenario)
