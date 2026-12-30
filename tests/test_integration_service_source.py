"""Интеграция слоя логики с настоящим ThermosSource (задача 4, без сети).

Ответы Thermos подменяются образцами из tests/samples/ через httpx.MockTransport:
проверяется, что GiftService правильно стыкуется с реальным разбором ответов
источника (правильные тела запросов, каноничные имена, понятные тексты).
"""

import json

import httpx

from bot.services.gift_service import GiftService
from bot.sources.exceptions import SourceNetworkError
from conftest import make_source as make_thermos_source
from fakes import NOW

SAMPLES = "tests/samples"


def sample(name: str):
    from pathlib import Path

    return json.loads((Path(SAMPLES) / name).read_text(encoding="utf-8"))


def make_service(responses):
    source, transport, clock = make_thermos_source(responses)
    service = GiftService(source, now_provider=lambda: NOW)
    return service, transport


class TestSearchThroughRealSource:
    def test_search_end_to_end_on_samples(self):
        # 1) GET /collections (справочник), 2) GET /collections/Tama%20Gadget,
        # 3) POST /gifts (поиск) — ровно как делает GiftService на /search.
        service, transport = make_service(
            [
                httpx.Response(200, json=sample("collections.json")),
                httpx.Response(200, json=sample("collection_attributes.json")),
                httpx.Response(200, json=sample("search_tama_gadget.json")),
            ]
        )
        reply = service.search("tama gadget; модель=vivid sky; до=10")

        assert "Найдено лотов: 4" in reply
        assert "7.65 TON" in reply  # цена из нанотонов целочисленным форматом
        assert "ВЫСТАВЛЕНИЯ" in reply
        assert "Tama Gadget" in reply
        assert "Desk Calendar" not in reply
        assert "Lol Pop" not in reply

        # Тело поиска собрано из каноничных имён и границ цены без float.
        search_request = transport.requests[2]
        body = json.loads(search_request.read())
        assert body["collections"] == ["Tama Gadget"]
        assert body["models"] == ["Vivid Sky"]
        assert body["price_range"] == {"min": "0", "max": "10000000000"}
        assert body["ordering"] == "PRICE_ASC"
        assert body["per_page"] == 10

    def test_models_end_to_end_on_samples(self):
        service, transport = make_service(
            [
                httpx.Response(200, json=sample("collections.json")),
                httpx.Response(200, json=sample("collection_attributes.json")),
            ]
        )
        reply = service.models("Tama Gadget")
        assert "Vivid Sky — редкость 15/1000" in reply
        assert "Icy Zebra — редкость 11/1000" in reply

    def test_collection_typo_suggestions_from_real_reference(self):
        service, _ = make_service(
            [httpx.Response(200, json=sample("collections.json"))]
        )
        reply = service.search("Tama Gadgett")
        assert "Tama Gadget" in reply  # подсказка из кэша list_collections

    def test_source_network_error_becomes_readable_text(self):
        def broken(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("соединение оборвано", request=request)

        service, _ = make_service([broken])
        reply = service.search("Lol Pop")
        assert "сеть" in reply or "таймаут" in reply
        assert "Traceback" not in reply
