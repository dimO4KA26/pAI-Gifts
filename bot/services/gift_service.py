"""Сервис подарков: поиск лотов (/search) и справочники (/models).

Логика без Telegram: получает готовый текст аргументов команды, отдаёт
готовый текст ответа. Ходит к источнику только через общий интерфейс
``GiftSource`` и не знает, какая площадка внутри. Ошибки источников
(SourceError и наследники) превращаются в понятные человеку сообщения —
traceback до пользователя не доходит.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Callable, Optional

from bot.services.errors import SearchCommandError
from bot.services.formatting import SEARCH_LIMIT, format_models, format_search_result
from bot.services.search_parsing import ParsedSearchCommand, parse_search_command
from bot.services.suggest import suggest_similar
from bot.sources.base import GiftSource, Ordering, SearchFilters
from bot.sources.exceptions import (
    SourceError,
    SourceHTTPError,
    SourceNetworkError,
    SourceParseError,
)
from bot.sources.models import CollectionAttributes

logger = logging.getLogger(__name__)

NowProvider = Callable[[], datetime]

_INTERNAL_ERROR_TEXT = (
    "⚠️ Внутренняя ошибка при выполнении команды. Подробности в журнале бота. "
    "Попробуйте позже."
)

_SUGGEST_LIMIT = 3


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _source_error_text(error: SourceError) -> str:
    """Понятный текст для каждой ошибки источника (без traceback)."""
    if isinstance(error, SourceNetworkError):
        return (
            "🌐 Не удалось связаться с Thermos (сбой сети или таймаут после "
            "повторов). Попробуйте позже."
        )
    if isinstance(error, SourceHTTPError):
        return (
            f"🌐 Thermos вернул ошибку HTTP {error.status}. Попробуйте позже; "
            "если повторится, сообщите владельцу бота."
        )
    if isinstance(error, SourceParseError):
        return (
            "🌐 Thermos прислал ответ в неожиданном формате. Попробуйте позже; "
            "если повторится, сообщите владельцу бота."
        )
    return "🌐 Источник данных Thermos сейчас недоступен. Попробуйте позже."


class GiftService:
    """Поиск лотов и справочники коллекций. Синхронный: источник синхронный."""

    def __init__(self, source: GiftSource, *, now_provider: NowProvider = _utc_now) -> None:
        self._source = source
        self._now_provider = now_provider

    # -- /search --------------------------------------------------------------------

    def search(self, args: str) -> str:
        """Полная обработка /search: разбор, подсказки, поиск, форматирование."""
        try:
            return self._search(args)
        except SearchCommandError as error:
            return f"⚠️ {error}"
        except SourceError as error:
            return _source_error_text(error)
        except Exception:
            logger.exception("внутренняя ошибка при обработке /search")
            return _INTERNAL_ERROR_TEXT

    def _search(self, args: str) -> str:
        parsed = parse_search_command(args)

        collection_name, error_text = self._resolve_collection(parsed.collection)
        if error_text is not None or collection_name is None:
            return error_text or _INTERNAL_ERROR_TEXT

        model: Optional[str] = parsed.model
        if model is not None:
            model, error_text = self._resolve_attribute(
                collection_name, "модель", "не найдена", "models", model
            )
            if error_text is not None or model is None:
                return error_text or _INTERNAL_ERROR_TEXT

        backdrop: Optional[str] = parsed.backdrop
        if backdrop is not None:
            backdrop, error_text = self._resolve_attribute(
                collection_name, "фон", "не найден", "backdrops", backdrop
            )
            if error_text is not None or backdrop is None:
                return error_text or _INTERNAL_ERROR_TEXT

        symbol: Optional[str] = parsed.symbol
        if symbol is not None:
            symbol, error_text = self._resolve_attribute(
                collection_name, "символ", "не найден", "symbols", symbol
            )
            if error_text is not None or symbol is None:
                return error_text or _INTERNAL_ERROR_TEXT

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
        if parsed.notes:
            return "\n".join([*parsed.notes, formatted])
        return formatted

    # -- /models --------------------------------------------------------------------

    def models(self, args: str) -> str:
        """Полная обработка /models: разбор, подсказки, список моделей."""
        try:
            return self._models(args)
        except SearchCommandError as error:
            return f"⚠️ {error}"
        except SourceError as error:
            return _source_error_text(error)
        except Exception:
            logger.exception("внутренняя ошибка при обработке /models")
            return _INTERNAL_ERROR_TEXT

    def _models(self, args: str) -> str:
        name = (args or "").strip()
        if not name:
            return (
                "Укажите коллекцию после /models. Пример: /models Xmas Stocking\n"
                "Название коллекции можно взять из своего же /search или из /help."
            )
        collection_name, error_text = self._resolve_collection(name)
        if error_text is not None or collection_name is None:
            return error_text or _INTERNAL_ERROR_TEXT
        attributes: CollectionAttributes = self._source.get_collection_attributes(
            collection_name
        )
        return format_models(attributes)

    # -- разрешение названий по справочникам источника ------------------------------

    def _resolve_collection(self, raw_name: str) -> tuple[Optional[str], Optional[str]]:
        """Сопоставить имя коллекции со справочником list_collections (кэш источника).

        Совпадение без учёта регистра; при опечатке — похожие названия (difflib).
        Возвращает (каноничное имя, None) либо (None, готовый текст ошибки).
        """
        collections = self._source.list_collections()
        names = [item.name for item in collections]
        folded = {name.casefold(): name for name in names}
        canonical = folded.get(raw_name.casefold())
        if canonical is not None:
            return canonical, None

        suggestions = suggest_similar(raw_name, names, limit=_SUGGEST_LIMIT)
        if suggestions:
            listed = "\n".join(f"• {name}" for name in suggestions)
            return None, (
                f"⚠️ Коллекция «{raw_name}» не найдена.\n"
                f"Возможно, вы имели в виду:\n{listed}\n"
                "\n"
                "Проверьте название и попробуйте ещё раз. "
                "Пример: /search Xmas Stocking"
            )
        examples = ", ".join(names[:5]) if names else "список коллекций пуст"
        return None, (
            f"⚠️ Коллекция «{raw_name}» не найдена, похожих названий тоже нет.\n"
            f"Примеры коллекций: {examples}.\n"
            "Проверьте название и попробуйте ещё раз."
        )

    def _resolve_attribute(
        self,
        collection: str,
        kind_label: str,
        kind_verb: str,
        list_name: str,
        raw_value: str,
    ) -> tuple[Optional[str], Optional[str]]:
        """Сопоставить модель/фон/символ со справочником get_collection_attributes.

        list_name — имя списка в справочнике (models/backdrops/symbols).
        Возвращает (каноничное имя, None) либо (None, готовый текст ошибки).
        """
        attributes = self._source.get_collection_attributes(collection)
        names: list[str] = [attr.name for attr in getattr(attributes, list_name)]
        folded = {name.casefold(): name for name in names}
        canonical = folded.get(raw_value.casefold())
        if canonical is not None:
            return canonical, None

        suggestions = suggest_similar(raw_value, names, limit=_SUGGEST_LIMIT)
        if suggestions:
            listed = "\n".join(f"• {name}" for name in suggestions)
            return None, (
                f"⚠️ {kind_label.capitalize()} «{raw_value}» {kind_verb} "
                f"в коллекции «{collection}».\n"
                f"Возможно, вы имели в виду:\n{listed}\n"
                "\n"
                "Проверьте название и попробуйте ещё раз."
            )
        if not names:
            return None, (
                f"⚠️ {kind_label.capitalize()} «{raw_value}» {kind_verb}: справочник "
                f"коллекции «{collection}» не содержит ни одного названия "
                "(список пуст). Проверьте название."
            )
        examples = ", ".join(names[:5])
        return None, (
            f"⚠️ {kind_label.capitalize()} «{raw_value}» {kind_verb} в коллекции "
            f"«{collection}», похожих названий тоже нет.\n"
            f"Примеры: {examples}."
        )
