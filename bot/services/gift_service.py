"""Сервис подарков: поиск лотов (/search), справочники (/models), сравнение (/deal).

Логика без Telegram: получает готовый текст аргументов команды, отдаёт
готовый текст ответа. Ходит к источнику только через общий интерфейс
``GiftSource`` и не знает, какая площадка внутри. Ошибки источников
(SourceError и наследники) превращаются в понятные человеку сообщения —
traceback до пользователя не доходит.

Для /search и /deal есть также варианты с кнопками (``search_reply`` и
``deal_reply``, задача 6): они возвращают ``Reply`` — текст плюс Inline-кнопки
(простые данные из bot/services/links.py), а прежние методы возвращают только
текст.
"""

from __future__ import annotations

import logging
from typing import Optional

from bot.services.common import (
    INTERNAL_ERROR_TEXT,
    NowProvider,
    source_error_text,
    utc_now,
)
from bot.services.deal_service import DealService
from bot.services.errors import SearchCommandError
from bot.services.formatting import SEARCH_LIMIT, format_models, format_search_result
from bot.services.links import Reply, buttons_for_lots
from bot.services.references import resolve_attribute, resolve_collection
from bot.services.search_parsing import parse_search_command
from bot.sources.base import GiftSource, Ordering, SearchFilters
from bot.sources.exceptions import SourceError
from bot.sources.models import CollectionAttributes, Lot

logger = logging.getLogger(__name__)

_SUGGEST_LIMIT = 3


class GiftService:
    """Поиск лотов, справочники коллекций и сравнение цен. Синхронный."""

    def __init__(self, source: GiftSource, *, now_provider: NowProvider = utc_now) -> None:
        self._source = source
        self._now_provider = now_provider
        self._deal_service = DealService(source, now_provider=now_provider)

    # -- /search --------------------------------------------------------------------

    def search(self, args: str) -> str:
        """Полная обработка /search: разбор, подсказки, поиск, форматирование.

        Возвращает только текст (обратная совместимость); кнопки — в
        ``search_reply``.
        """
        return self.search_reply(args).text

    def search_reply(self, args: str) -> Reply:
        """Как ``search``, но с кнопками под ответом (задача 6)."""
        try:
            text, items = self._search(args)
        except SearchCommandError as error:
            return Reply(text=f"⚠️ {error}")
        except SourceError as error:
            return Reply(text=source_error_text(error))
        except Exception:
            logger.exception("внутренняя ошибка при обработке /search")
            return Reply(text=INTERNAL_ERROR_TEXT)
        return Reply(text=text, buttons=tuple(buttons_for_lots(items)))

    def _search(self, args: str) -> tuple[str, list[Lot]]:
        """Разбор и поиск /search: возвращает (текст ответа, показанные лоты)."""
        parsed = parse_search_command(args)

        collection_name, error_text = resolve_collection(
            self._source, parsed.collection, limit=_SUGGEST_LIMIT
        )
        if error_text is not None or collection_name is None:
            return (error_text or INTERNAL_ERROR_TEXT), []

        model: Optional[str] = parsed.model
        if model is not None:
            model, error_text = resolve_attribute(
                self._source,
                collection_name,
                "модель",
                "не найдена",
                "models",
                model,
                limit=_SUGGEST_LIMIT,
            )
            if error_text is not None or model is None:
                return (error_text or INTERNAL_ERROR_TEXT), []

        backdrop: Optional[str] = parsed.backdrop
        if backdrop is not None:
            backdrop, error_text = resolve_attribute(
                self._source,
                collection_name,
                "фон",
                "не найден",
                "backdrops",
                backdrop,
                limit=_SUGGEST_LIMIT,
            )
            if error_text is not None or backdrop is None:
                return (error_text or INTERNAL_ERROR_TEXT), []

        symbol: Optional[str] = parsed.symbol
        if symbol is not None:
            symbol, error_text = resolve_attribute(
                self._source,
                collection_name,
                "символ",
                "не найден",
                "symbols",
                symbol,
                limit=_SUGGEST_LIMIT,
            )
            if error_text is not None or symbol is None:
                return (error_text or INTERNAL_ERROR_TEXT), []

        filters = SearchFilters(
            collection=collection_name,
            model=model,
            backdrop=backdrop,
            symbol=symbol,
            number=parsed.number,
            markets=list(parsed.markets) if parsed.markets else None,
            price_min=parsed.price_min_nano,
            price_max=parsed.price_max_nano,
            ordering=Ordering.PRICE_ASC,
            page=1,
            per_page=SEARCH_LIMIT,
        )
        result = self._source.search_lots(filters)
        formatted = format_search_result(result, now=self._now_provider())
        # Лоты, которые реально показаны в ответе (первые SEARCH_LIMIT) —
        # именно для них строим кнопки (задача 6).
        items = list(result.items)[:SEARCH_LIMIT]
        if parsed.notes:
            return "\n".join([*parsed.notes, formatted]), items
        return formatted, items

    # -- /models --------------------------------------------------------------------

    def models(self, args: str) -> str:
        """Полная обработка /models: разбор, подсказки, список моделей."""
        try:
            return self._models(args)
        except SearchCommandError as error:
            return f"⚠️ {error}"
        except SourceError as error:
            return source_error_text(error)
        except Exception:
            logger.exception("внутренняя ошибка при обработке /models")
            return INTERNAL_ERROR_TEXT

    def _models(self, args: str) -> str:
        name = (args or "").strip()
        if not name:
            return (
                "Укажите коллекцию после /models. Пример: /models Xmas Stocking\n"
                "Название коллекции можно взять из своего же /search или из /help."
            )
        collection_name, error_text = resolve_collection(
            self._source, name, limit=_SUGGEST_LIMIT
        )
        if error_text is not None or collection_name is None:
            return error_text or INTERNAL_ERROR_TEXT
        attributes: CollectionAttributes = self._source.get_collection_attributes(
            collection_name
        )
        return format_models(attributes)

    # -- /deal ----------------------------------------------------------------------

    def deal(self, args: str) -> str:
        """Полная обработка /deal: сравнение самого дешёвого лота со следующим похожим.

        Возвращает только текст (обратная совместимость); кнопки — в
        ``deal_reply``.
        """
        return self.deal_reply(args).text

    def deal_reply(self, args: str) -> Reply:
        """Как ``deal``, но с кнопками под ответом (задача 6)."""
        return self._deal_service.deal_reply(args)
