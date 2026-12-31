"""Сравнение цен: /deal — самый дешёвый лот против следующего похожего.

Логика без Telegram и без импорта конкретного источника: работает только через
общий интерфейс ``GiftSource``. Цены — целые нанотоны (int), разница считается
через Decimal (без float).

Правила сравнения (задача 5):

— «похожий» лот = та же коллекция и та же модель, что у самого дешёвого лота;
  если пользователь задал фон или символ — то и они;
— лоты запрашиваются по ВСЕМ маркетам и без ограничения по цене: «до=...»
  применяется только к выбору самого дешёвого лота, чтобы ограничение по цене
  не скрыло следующий лот;
— загрузка по страницам по 20 лотов (живой API Thermos ограничивает
  per_page <= 20: на 21/25/50/100 отдаёт HTTP 400), не больше
  DEAL_MAX_PAGES страниц (в сумме не больше 100 лотов); при достижении лимита
  честно говорится, что дальше не проверялось;
— один и тот же подарок (collection + number) на двух маркетах сам с собой
  не сравнивается: дубли убираются до выбора «следующего похожего»;
— разница % = (цена следующего − цена лота) / цена следующего × 100;
  если похожего лота нет — «сравнить не с чем», если цены равны — 0%;
— лучшая заявка на покупку берётся через get_best_buy_order; если у заявки
  не указаны модель/фон/символ — это заявка на всю коллекцию, и мы честно
  об этом пишем (не выдаём её за заявку на конкретную модель);
— в КАЖДЫЙ ответ /deal добавляется обязательная оговорка про комиссии
  (см. formatting.DEAL_DISCLAIMER).

Кнопки под ответом (задача 6): ``deal_reply`` возвращает ``Reply`` — текст
плюс Inline-кнопки для самого дешёвого и следующего лота (простые данные из
bot/services/links.py). Прежний метод ``deal`` возвращает только текст.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from bot.services.common import (
    INTERNAL_ERROR_TEXT,
    NowProvider,
    source_error_text,
    utc_now,
)
from bot.services.errors import SearchCommandError
from bot.services.formatting import (
    EMPTY_RESULT_TEXT,
    format_deal_result,
    format_ton,
    with_deal_disclaimer,
)
from bot.services.links import Reply, buttons_for_lots
from bot.services.lot_selection import (
    attr_name as _attr_name,
    dedupe_lots as _dedupe_lots,
    gift_key as _gift_key,
    load_lots,
    normalize_name as _normalize_name,
    same_name as _same_name,
    sample_note,
)
from bot.services.references import resolve_attribute, resolve_collection
from bot.services.search_parsing import ParsedSearchCommand, parse_search_command
from bot.sources.base import GiftSource, Ordering, SearchFilters
from bot.sources.exceptions import SourceError
from bot.sources.models import BuyOrderResult, BuyOrderTop, Lot

logger = logging.getLogger(__name__)

# Сколько лотов запрашивать на странице. Живой API Thermos ограничивает
# per_page <= 20 (на 21/25/50/100 отдаёт HTTP 400 Bad Request, хотя в
# спецификации указано 1000 — см. docs/API_THERMOS.md).
DEAL_SEARCH_PER_PAGE = 20

# Максимум страниц выдачи для сравнения (5 страниц по 20 лотов = 100 лотов).
DEAL_MAX_PAGES = 5

# Глубина выборки заявок: нужна только самая верхняя (лучшая) заявка.
DEAL_BUY_ORDER_DEPTH = 1


def _is_similar(
    lot: Lot,
    subject: Lot,
    *,
    requested_model: Optional[str],
    requested_backdrop: Optional[str],
    requested_symbol: Optional[str],
) -> bool:
    """Похож ли лот на самый дешёвый: та же коллекция и модель (+ фон/символ, если заданы)."""
    if _normalize_name(lot.collection) != _normalize_name(subject.collection):
        return False
    if not _same_name(_attr_name(lot.model), _attr_name(subject.model)):
        return False
    if requested_model is not None and not _same_name(_attr_name(lot.model), requested_model):
        return False
    if requested_backdrop is not None and not _same_name(
        _attr_name(lot.backdrop), requested_backdrop
    ):
        return False
    if requested_symbol is not None and not _same_name(
        _attr_name(lot.symbol), requested_symbol
    ):
        return False
    return True


def _find_next_similar(
    lots: list[Lot],
    subject: Lot,
    *,
    requested_model: Optional[str],
    requested_backdrop: Optional[str],
    requested_symbol: Optional[str],
) -> Optional[Lot]:
    """Самый дешёвый похожий лот, отличный от самого дешёвого (по подарку).

    ``lots`` отсортированы по цене по возрастанию, поэтому первый же подходящий
    лот — и есть следующий по цене. Лоты дешевле самого дешёвого пропускаем
    (они могли остаться ниже границы «от=...»).
    """
    subject_key = _gift_key(subject)
    for lot in lots:
        if _gift_key(lot) == subject_key:
            continue
        if lot.price_nano < subject.price_nano:
            continue
        if _is_similar(
            lot,
            subject,
            requested_model=requested_model,
            requested_backdrop=requested_backdrop,
            requested_symbol=requested_symbol,
        ):
            return lot
    return None


def format_percent(numerator: int, denominator: int) -> str:
    """Разница в процентах = numerator / denominator × 100 без float (Decimal).

    Точность — 2 знака, округление половинное вверх (ROUND_HALF_UP). Готовые
    значения: 0 → «0», 6.015… → «6.02», 66.666… → «66.67».
    """
    if denominator <= 0:
        return "0"
    raw_value = Decimal(numerator) * 100 / Decimal(denominator)
    value = raw_value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if numerator != 0 and value == 0:
        # Один нанотон — не равные цены: не скрываем крошечную разницу за «0%».
        return "<0.01" if numerator > 0 else ">-0.01"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _describe_order_attrs(top: BuyOrderTop) -> Optional[str]:
    """Что указано у заявки: «модель Snow · фон Red». None, если ничего не указано."""
    parts: list[str] = []
    if top.model:
        parts.append(f"модель {top.model}")
    if top.backdrop:
        parts.append(f"фон {top.backdrop}")
    if top.symbol:
        parts.append(f"символ {top.symbol}")
    return " · ".join(parts) if parts else None


def order_match_label(top: BuyOrderTop, subject: Lot) -> str:
    """Честно описать, можно ли подтвердить заявку именно для этого лота.

    «На этот подарок» допустимо только при полностью указанной заявке и
    полностью известных атрибутах лота. Частично неизвестные атрибуты либо
    не ограниченные поля заявки не дают такого подтверждения.
    """
    pairs = (
        ("модель", top.model, _attr_name(subject.model)),
        ("фон", top.backdrop, _attr_name(subject.backdrop)),
        ("символ", top.symbol, _attr_name(subject.symbol)),
    )
    specified = [pair for pair in pairs if pair[1] is not None]
    if not specified:
        return "по коллекции (без фильтра по модели/фону/символу)"

    if all(order_value is not None for _name, order_value, _gift in pairs) and all(
        gift_value is not None for _name, _order, gift_value in pairs
    ) and all(
        _normalize_name(order_value) == _normalize_name(gift_value)
        for _name, order_value, gift_value in pairs
        if order_value is not None and gift_value is not None
    ):
        return "на этот подарок"

    mismatches = [
        name
        for name, order_value, gift_value in pairs
        if order_value is not None
        and gift_value is not None
        and _normalize_name(order_value) != _normalize_name(gift_value)
    ]
    unknown_lot = [name for name, _order, gift_value in pairs if gift_value is None]
    unrestricted = [
        name
        for name, order_value, gift_value in pairs
        if order_value is None and gift_value is not None
    ]
    details: list[str] = []
    if mismatches:
        details.append("НЕ совпадает с лотом: " + "/".join(mismatches))
    if unknown_lot:
        details.append(
            "не подтверждено: у лота неизвестны " + "/".join(unknown_lot)
        )
    if unrestricted:
        details.append(
            "не подтверждено: заявка не ограничена " + "/".join(unrestricted)
        )
    if not details:
        details.append("не подтверждено: атрибуты заявки и лота не совпадают полностью")
    return "по коллекции (" + "; ".join(details) + ")"


# Старое приватное имя оставлено для совместимости с ранее написанными тестами.
_order_match_label = order_match_label


@dataclass
class DealOutcome:
    """Результат сравнения /deal в структурном виде (для Mini App).

    Заполняется тем же проходом, что и текст ответа, поэтому данные и текст
    не расходятся. ``text`` — готовый текст для Telegram (без оговорки).
    ``name_error`` — коллекция или атрибут не найдены в справочнике.
    """

    text: str = ""
    subject: Optional[Lot] = None
    next_lot: Optional[Lot] = None
    difference: Optional[str] = None
    notes: tuple[str, ...] = ()
    collection: str = ""
    buy_order: Optional[BuyOrderResult] = None
    buy_order_error: bool = False
    viewed: int = 0
    unique: int = 0
    page_cap_hit: bool = False
    name_error: bool = False


class DealService:
    """Сравнение цен /deal. Синхронный: источник синхронный."""

    def __init__(self, source: GiftSource, *, now_provider: NowProvider = utc_now) -> None:
        self._source = source
        self._now_provider = now_provider

    def deal(self, args: str) -> str:
        """Полная обработка /deal: разбор, поиск, сравнение, заявка, оговорка.

        Возвращает только текст (обратная совместимость); кнопки — в
        ``deal_reply``.
        """
        return self.deal_reply(args).text

    def deal_reply(self, args: str) -> Reply:
        """Как ``deal``, но с кнопками под ответом (задача 6).

        Кнопки строятся для самого дешёвого лота и следующего похожего —
        для них есть конкретные данные (collection + number).
        """
        try:
            text, subject, next_lot = self._deal(args)
        except SearchCommandError as error:
            text, subject, next_lot = f"⚠️ {error}", None, None
        except SourceError as error:
            text, subject, next_lot = source_error_text(error), None, None
        except Exception:
            logger.exception("внутренняя ошибка при обработке /deal")
            text, subject, next_lot = INTERNAL_ERROR_TEXT, None, None
        # Оговорка — в КАЖДОМ ответе /deal, включая ошибки разбора и пустой ответ.
        text = with_deal_disclaimer(text)
        lots = [lot for lot in (subject, next_lot) if lot is not None]
        return Reply(text=text, buttons=tuple(buttons_for_lots(lots)))

    def compare(self, args: str) -> DealOutcome:
        """Структурное сравнение /deal для Mini App (те же правила, что у текста).

        Ошибки формата — SearchCommandError, источник — SourceError; их
        переводит веб-слой. Ошибки заявки на покупку не роняют сравнение.
        """
        outcome = DealOutcome()
        text, subject, next_lot = self._deal(args, outcome)
        outcome.text = text
        outcome.subject = subject
        outcome.next_lot = next_lot
        return outcome

    @staticmethod
    def _name_failure(outcome: Optional[DealOutcome], text: str) -> str:
        if outcome is not None:
            outcome.name_error = True
        return text

    def _deal(
        self, args: str, outcome: Optional[DealOutcome] = None
    ) -> tuple[str, Optional[Lot], Optional[Lot]]:
        """Разбор и сравнение /deal: (текст, самый дешёвый лот, следующий похожий)."""
        parsed = parse_search_command(args)

        collection_name, error_text = resolve_collection(
            self._source, parsed.collection, command_hint="/deal"
        )
        if error_text is not None or collection_name is None:
            return self._name_failure(outcome, error_text or INTERNAL_ERROR_TEXT), None, None

        if outcome is not None:
            outcome.collection = collection_name

        model: Optional[str] = parsed.model
        if model is not None:
            model, error_text = resolve_attribute(
                self._source, collection_name, "модель", "не найдена", "models", model
            )
            if error_text is not None or model is None:
                return self._name_failure(outcome, error_text or INTERNAL_ERROR_TEXT), None, None

        backdrop: Optional[str] = parsed.backdrop
        if backdrop is not None:
            backdrop, error_text = resolve_attribute(
                self._source, collection_name, "фон", "не найден", "backdrops", backdrop
            )
            if error_text is not None or backdrop is None:
                return self._name_failure(outcome, error_text or INTERNAL_ERROR_TEXT), None, None

        symbol: Optional[str] = parsed.symbol
        if symbol is not None:
            symbol, error_text = resolve_attribute(
                self._source, collection_name, "символ", "не найден", "symbols", symbol
            )
            if error_text is not None or symbol is None:
                return self._name_failure(outcome, error_text or INTERNAL_ERROR_TEXT), None, None

        notes = list(parsed.notes)
        if parsed.markets:
            notes.append(
                "ℹ️ «маркет=...» применён к выбору основного лота; "
                "следующий похожий ищется отдельно по всем площадкам."
            )
        if parsed.price_max_nano is not None:
            notes.append(
                "ℹ️ «до=...» применяется только к выбору самого дешёвого лота: "
                "следующий похожий лот может быть дороже."
            )

        requested_markets = (
            {_normalize_name(market) for market in parsed.markets}
            if parsed.markets
            else None
        )

        # Одна широкая выборка: price и маркет не уходят в запрос, чтобы не
        # скрыть следующий похожий лот. Маркет применяется локально только к
        # выбору основного лота, а следующий ищется во всём полученном списке.
        filters = SearchFilters(
            collection=collection_name,
            model=model,
            backdrop=backdrop,
            symbol=symbol,
            number=parsed.number,
            ordering=Ordering.PRICE_ASC,
            page=1,
            per_page=DEAL_SEARCH_PER_PAGE,
        )
        loaded = load_lots(
            self._source,
            filters,
            max_pages=DEAL_MAX_PAGES,
            per_page=DEAL_SEARCH_PER_PAGE,
        )

        def matches_request(lot: Lot, *, for_subject: bool = False) -> bool:
            # Локальная проверка обязательна: источник/кэш может вернуть
            # чужую коллекцию или лишние атрибуты. Проверка выполняется до дедупликации.
            if _normalize_name(lot.collection) != _normalize_name(collection_name):
                return False
            if parsed.number is not None and lot.number != parsed.number:
                return False
            if for_subject and requested_markets is not None:
                if _normalize_name(lot.marketplace) not in requested_markets:
                    return False
            if model is not None and not _same_name(_attr_name(lot.model), model):
                return False
            if backdrop is not None and not _same_name(_attr_name(lot.backdrop), backdrop):
                return False
            if symbol is not None and not _same_name(_attr_name(lot.symbol), symbol):
                return False
            return True

        subject_matching = [
            lot for lot in loaded.items if matches_request(lot, for_subject=True)
        ]
        subject_deduped = _dedupe_lots(subject_matching)
        # Следующий похожий иском без ограничения маркетом.
        next_deduped = _dedupe_lots(
            [lot for lot in loaded.items if matches_request(lot)]
        )
        notes.append(
            sample_note(
                viewed=len(loaded.items),
                unique=len(next_deduped),
                page_cap_hit=loaded.page_cap_hit,
                max_pages=DEAL_MAX_PAGES,
                per_page=DEAL_SEARCH_PER_PAGE,
            )
        )

        if outcome is not None:
            outcome.notes = tuple(notes)
            outcome.viewed = len(loaded.items)
            outcome.unique = len(next_deduped)
            outcome.page_cap_hit = loaded.page_cap_hit

        def with_notes(text: str) -> str:
            return "\n\n".join([*notes, text]) if notes else text

        if not subject_deduped:
            return with_notes(EMPTY_RESULT_TEXT), None, None

        candidates = [lot for lot in subject_deduped if _within_price(lot, parsed)]
        if not candidates:
            return with_notes(
                "Найдены лоты, но ни один не попадает в заданный диапазон цен "
                "(от=... / до=...). Попробуйте поднять границу «до» или убрать "
                "фильтр цены."
            ), None, None

        subject = candidates[0]
        next_lot = _find_next_similar(
            next_deduped,
            subject,
            requested_model=model,
            requested_backdrop=backdrop,
            requested_symbol=symbol,
        )

        difference: Optional[str] = None
        if next_lot is not None:
            difference = format_percent(
                next_lot.price_nano - subject.price_nano, next_lot.price_nano
            )

        if outcome is not None:
            outcome.difference = difference
        buy_order_text = self._buy_order_text(
            collection_name, model, backdrop, symbol, subject, outcome
        )
        return (
            format_deal_result(
                subject=subject,
                next_lot=next_lot,
                difference_percent=difference,
                buy_order_text=buy_order_text,
                notes=tuple(notes),
            ),
            subject,
            next_lot,
        )

    def _buy_order_text(
        self,
        collection: str,
        model: Optional[str],
        backdrop: Optional[str],
        symbol: Optional[str],
        subject: Lot,
        outcome: Optional[DealOutcome] = None,
    ) -> str:
        """Строка лучшей заявки на покупку. Ошибка заявки не роняет /deal.

        Если модель не задана в команде, заявка запрашивается на модель
        найденного самого дешёвого лота — иначе заявка из запроса без модели
        могла бы описать любую модель коллекции.
        """
        order_model = model or _attr_name(subject.model)
        try:
            result = self._source.get_best_buy_order(
                collection=collection,
                model=order_model,
                backdrop=backdrop,
                symbol=symbol,
                markets=None,
                depth=DEAL_BUY_ORDER_DEPTH,
            )
        except SourceError:
            if outcome is not None:
                outcome.buy_order_error = True
            return (
                "⚠️ заявка на покупку: не удалось получить (источник данных "
                "недоступен или прислал неожиданный ответ)."
            )

        if outcome is not None:
            outcome.buy_order = result
        top = result.top
        if top is None:
            if result.levels:
                return (
                    f"Заявка на покупку: есть уровни заявок ({len(result.levels)}), "
                    "но лучшая заявка (top) не пришла; точную лучшую заявку не определяем."
                )
            return "Заявка на покупку: нет (заявок на покупку не найдено)."

        price = format_ton(top.price_nano)
        where = f" ({top.marketplace})" if top.marketplace else ""
        attrs = _describe_order_attrs(top)
        if attrs is None:
            # У заявки нет модели/фона/символа — это заявка на ВСЮ коллекцию.
            return (
                f"Лучшая заявка на покупку: {price} TON{where} — "
                "лучшая заявка на всю коллекцию (без фильтра по модели/фону/символу)."
            )
        label = _order_match_label(top, subject)
        return f"Лучшая заявка на покупку: {price} TON{where} — {label} ({attrs})."


def _within_price(lot: Lot, parsed: ParsedSearchCommand) -> bool:
    """Попадает ли лот в границы цены, заданные человеком («от»/«до»)."""
    if parsed.price_min_nano is not None and lot.price_nano < parsed.price_min_nano:
        return False
    if parsed.price_max_nano is not None and lot.price_nano > parsed.price_max_nano:
        return False
    return True
