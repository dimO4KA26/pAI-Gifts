"""Проверки GiftService (задача 4): /search и /models целиком, без сети.

Источник подменён FakeGiftSource: проверяются разбор, подсказки при опечатках,
правильные фильтры поиска и понятные сообщения при ошибках SourceError.
"""

from bot.services.access import AccessPolicy
from bot.services.gift_service import GiftService
from bot.services.message_router import MessageRouter
from bot.sources.exceptions import (
    SourceHTTPError,
    SourceNetworkError,
    SourceParseError,
)
from bot.sources.models import Attribute, Collection, CollectionAttributes, SearchResult
from fakes import FakeGiftSource, NOW, make_lot

COLLECTIONS = [
    Collection(name="Xmas Stocking"),
    Collection(name="Lol Pop"),
    Collection(name="Plush Pepe"),
]
ATTRIBUTES = {
    "Xmas Stocking": CollectionAttributes(
        name="Xmas Stocking",
        models=[Attribute("Snow", 30), Attribute("Rain", 12)],
        backdrops=[Attribute("Red", 20), Attribute("Blue", 10)],
        symbols=[Attribute("Star", 5)],
    )
}


def make_source(**kwargs) -> FakeGiftSource:
    params = {"collections": COLLECTIONS, "attributes": ATTRIBUTES}
    params.update(kwargs)
    return FakeGiftSource(**params)


def make_service(source: FakeGiftSource) -> GiftService:
    return GiftService(source, now_provider=lambda: NOW)


class TestSearchHappyPath:
    def test_search_resolves_and_formats(self):
        source = make_source(
            search_result=SearchResult(
                items=[
                    make_lot(number=1, price_nano=7_650_000_000),
                    make_lot(external_id="id-2", number=2, price_nano=8_000_000_000),
                ],
                count=2,
            )
        )
        text = make_service(source).search("Xmas Stocking; модель=snow; до=10.5")
        assert "Найдено лотов: 2" in text
        assert "7.65 TON" in text
        assert "8 TON" in text
        filters = source.search_calls[0]
        assert filters.collection == "Xmas Stocking"  # каноничное имя источника
        assert filters.model == "Snow"  # каноничное имя модели
        assert filters.price_min == 0  # «до» без «от» — нижняя граница 0
        assert filters.price_max == 10_500_000_000
        assert filters.ordering is not None and filters.ordering.value == "PRICE_ASC"
        assert filters.per_page == 10
        assert filters.page == 1

    def test_case_insensitive_collection(self):
        source = make_source(
            search_result=SearchResult(items=[make_lot()], count=1)
        )
        text = make_service(source).search("xmas stocking")
        assert "Найдено лотов: 1" in text
        assert source.search_calls[0].collection == "Xmas Stocking"

    def test_number_filter_passed(self):
        source = make_source(
            search_result=SearchResult(items=[make_lot(number=7)], count=1)
        )
        make_service(source).search("Xmas Stocking; номер=7")
        assert source.search_calls[0].number == 7

    def test_markets_passed(self):
        source = make_source(
            search_result=SearchResult(items=[make_lot()], count=1)
        )
        text = make_service(source).search("Xmas Stocking; маркет=MRKT")
        assert source.search_calls[0].markets == ["MRKT"]
        assert "Найдено лотов: 1" in text

    def test_unknown_market_note_shown_but_search_done(self):
        source = make_source(
            search_result=SearchResult(items=[make_lot()], count=1)
        )
        text = make_service(source).search("Xmas Stocking; маркет=MRKTT")
        assert source.search_calls  # поиск всё равно выполнен
        assert "MRKTT" in text
        assert "не входит в известный список" in text


class TestSuggestions:
    def test_collection_typo(self):
        source = make_source()
        text = make_service(source).search("Xmas Stockin")
        assert "Xmas Stocking" in text
        assert source.search_calls == []  # до исправления опечатки поиск не идёт

    def test_collection_unknown_no_similar(self):
        source = make_source()
        text = make_service(source).search("Совсем Неизвестная Вещь")
        assert "Lol Pop" in text  # примеры из кэша list_collections
        assert source.search_calls == []

    def test_model_typo(self):
        source = make_source()
        text = make_service(source).search("Xmas Stocking; модель=Sno")
        assert "Snow" in text
        assert source.attributes_calls == ["Xmas Stocking"]
        assert source.search_calls == []

    def test_model_unknown_no_similar(self):
        source = make_source()
        text = make_service(source).search("Xmas Stocking; модель=СовсемНетТакой")
        assert "Snow" in text  # примеры из кэша get_collection_attributes
        assert source.search_calls == []

    def test_backdrop_typo(self):
        source = make_source()
        text = make_service(source).search("Xmas Stocking; фон=Rad")
        assert "Red" in text
        assert source.search_calls == []

    def test_symbol_typo(self):
        source = make_source()
        text = make_service(source).search("Xmas Stocking; символ=Stat")
        assert "Star" in text
        assert source.search_calls == []

    def test_bad_command_format(self):
        source = make_source()
        text = make_service(source).search("Xmas Stocking; цвет=Red")
        assert "⚠️" in text
        assert "модель" in text
        assert source.search_calls == []

    def test_missing_collection(self):
        source = make_source()
        text = make_service(source).search("")
        assert "не указана коллекция" in text
        assert source.collections_calls == 0


class TestSourceErrors:
    def test_network_error(self):
        source = make_source(search_error=SourceNetworkError("обрыв"))
        text = make_service(source).search("Xmas Stocking")
        assert "сеть" in text or "таймаут" in text
        assert "Traceback" not in text

    def test_http_error(self):
        source = make_source(search_error=SourceHTTPError(500, "https://x", "up"))
        text = make_service(source).search("Xmas Stocking")
        assert "HTTP 500" in text

    def test_parse_error(self):
        source = make_source(search_error=SourceParseError("странный формат"))
        text = make_service(source).search("Xmas Stocking")
        assert "неожиданном формате" in text

    def test_collections_network_error(self):
        source = make_source(collections_error=SourceNetworkError("нет связи"))
        text = make_service(source).search("Xmas Stocking")
        assert "сеть" in text or "таймаут" in text

    def test_attributes_http_error(self):
        source = make_source(attributes_error=SourceHTTPError(500, "https://x"))
        text = make_service(source).search("Xmas Stocking; модель=Snow")
        assert "HTTP 500" in text
        assert source.search_calls == []

    def test_internal_error_is_caught(self):
        source = make_source(search_error=ValueError("баг в разборе"))
        text = make_service(source).search("Xmas Stocking")
        assert "Внутренняя ошибка" in text
        assert "Traceback" not in text


class TestModels:
    def test_models_list(self):
        source = make_source()
        text = make_service(source).models("Xmas Stocking")
        assert "Snow — редкость 30/1000" in text
        assert source.attributes_calls == ["Xmas Stocking"]

    def test_models_case_insensitive(self):
        source = make_source()
        text = make_service(source).models("xmas stocking")
        assert "Snow" in text

    def test_models_empty_args(self):
        source = make_source()
        text = make_service(source).models("")
        assert "/models" in text
        assert source.collections_calls == 0

    def test_models_typo(self):
        source = make_source()
        text = make_service(source).models("Xmas Stockin")
        assert "Xmas Stocking" in text

    def test_models_empty_reference(self):
        source = make_source(attributes={})  # справочник коллекции пуст
        text = make_service(source).models("Xmas Stocking")
        assert "нет моделей" in text


class TestRouterWithService:
    """Интеграционная проверка: доступ + маршрутизация + сервис."""

    def make_router(self, source):
        return MessageRouter(access=AccessPolicy("424242"), gift_service=make_service(source))  # type: ignore[arg-type]

    def test_owner_search_flow(self):
        source = make_source(
            search_result=SearchResult(items=[make_lot(number=1)], count=1)
        )
        reply = self.make_router(source).handle_message("/search xmas stocking", 424242)
        assert "Найдено лотов: 1" in reply

    def test_owner_models_flow(self):
        source = make_source()
        reply = self.make_router(source).handle_message("/models Lol Pop", 424242)
        # У Lol Pop справочника атрибутов нет — подделка вернёт пустые списки.
        assert "нет моделей" in reply

    def test_foreign_user_never_touches_source(self):
        source = make_source()
        self.make_router(source).handle_message("/search Xmas Stocking", 999)
        assert source.search_calls == []
        assert source.collections_calls == 0
