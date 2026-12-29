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
from bot.services.references import resolve_attribute, resolve_collection
from bot.services.search_parsing import ParsedSearchCommand, parse_search_command
from bot.sources.base import GiftSource, Ordering, SearchFilters
from bot.sources.exceptions import SourceError
from bot.sources.models import Attribute, BuyOrderTop, Lot

logger = logging.getLogger(__name__)

# Сколько лотов запрашивать на странице. Живой API Thermos ограничивает
# per_page <= 20 (на 21/25/50/100 отдаёт HTTP 400 Bad Request, хотя в
# спецификации указано 1000 — см. docs/API_THERMOS.md).
DEAL_SEARCH_PER_PAGE = 20

# Максимум страниц выдачи для сравнения (5 страниц по 20 лотов = 100 лотов).
DEAL_MAX_PAGES = 5

# Глубина выборки заявок: нужна только самая верхняя (лучшая) заявка.
DEAL_BUY_ORDER_DEPTH = 1


def _attr_name(attr: Optional[Attribute]) -> Optional[str]:
    return attr.name if attr is not None else None


def _same_name(left: Optional[str], right: Optional[str]) -> bool:
    """Одинаковые ли названия (без учёта регистра). None == None."""
    if left is None or right is None:
        return left is None and right is None
    return left.casefold() == right.casefold()


def _gift_key(lot: Lot) -> Optional[tuple[str, int]]:
    """Ключ подарка для дедупликации: коллекция + номер (если номер есть)."""
    if lot.number is None:
        return None
    return (lot.collection.casefold(), lot.number)


def _dedupe_lots(lots: list[Lot]) -> list[Lot]:
    """Убрать дубли одного и того же подарка на разных маркетах.

    Лоты приходят отсортированными по цене по возрастанию, поэтому в дубле
    остаётся самая дешёвая копия. Лот без номера уникален — его не дедуплицируем.
    """
    seen: set[tuple[str, int]] = set()
    result: list[Lot] = []
    for lot in lots:
        key = _gift_key(lot)
        if key is None:
            result.append(lot)
            continue
        if key in seen:
            continue
        seen.add(key)
        result.append(lot)
    return result


def _is_similar(
    lot: Lot,
    subject: Lot,
    *,
    requested_model: Optional[str],
    requested_backdrop: Optional[str],
    requested_symbol: Optional[str],
) -> bool:
    """Похож ли лот на самый дешёвый: та же коллекция и модель (+ фон/символ, если заданы)."""
    if lot.collection.casefold() != subject.collection.casefold():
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
    for lot in lots:
        if lot is subject:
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
    value = (Decimal(numerator) * 100 / Decimal(denominator)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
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


def _order_match_label(top: BuyOrderTop, subject: Lot) -> str:
    """Честная подпись: заявка про этот подарок или про другой атрибут коллекции."""
    pairs = (
        (top.model, _attr_name(subject.model)),
        (top.backdrop, _attr_name(subject.backdrop)),
        (top.symbol, _attr_name(subject.symbol)),
    )
    comparable = [
        (order_value, gift_value)
        for order_value, gift_value in pairs
        if order_value is not None and gift_value is not None
    ]
    if not comparable:
        return "по коллекции (не подтверждено, что это тот же подарок)"
    if all(
        order_value.casefold() == gift_value.casefold()
        for order_value, gift_value in comparable
    ):
        return "на этот подарок"
    return "по коллекции (другой модели/фону/символу)"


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

    def _deal(self, args: str) -> tuple[str, Optional[Lot], Optional[Lot]]:
        """Разбор и сравнение /deal: (текст, самый дешёвый лот, следующий похожий)."""
        parsed = parse_search_command(args)

        collection_name, error_text = resolve_collection(
            self._source, parsed.collection, command_hint="/deal"
        )
        if error_text is not None or collection_name is None:
            return (error_text or INTERNAL_ERROR_TEXT), None, None

        model: Optional[str] = parsed.model
        if model is not None:
            model, error_text = resolve_attribute(
                self._source, collection_name, "модель", "не найдена", "models", model
            )
            if error_text is not None or model is None:
                return (error_text or INTERNAL_ERROR_TEXT), None, None

        backdrop: Optional[str] = parsed.backdrop
        if backdrop is not None:
            backdrop, error_text = resolve_attribute(
                self._source, collection_name, "фон", "не найден", "backdrops", backdrop
            )
            if error_text is not None or backdrop is None:
                return (error_text or INTERNAL_ERROR_TEXT), None, None

        symbol: Optional[str] = parsed.symbol
        if symbol is not None:
            symbol, error_text = resolve_attribute(
                self._source, collection_name, "символ", "не найден", "symbols", symbol
            )
            if error_text is not None or symbol is None:
                return (error_text or INTERNAL_ERROR_TEXT), None, None

        notes = list(parsed.notes)
        if parsed.markets:
            notes.append(
                "ℹ️ Сравнение идёт по всем площадкам: фильтр «маркет=...» "
                "не сужает поиск следующего похожего лота."
            )
        if parsed.price_max_nano is not None:
            notes.append(
                "ℹ️ «до=...» применяется только к выбору самого дешёвого лота: "
                "следующий похожий лот может быть дороже."
            )

        # Важно: без фильтра цены и без сужения до одного маркета — иначе
        # «до=...» и «маркет=...» могли бы скрыть следующий похожий лот.
        # Живой API принимает не больше 20 лотов на страницу (больше → HTTP 400),
        # поэтому страницами по 20, не больше DEAL_MAX_PAGES (в сумме 100 лотов).
        all_lots: list[Lot] = []
        hit_page_cap = True
        for page in range(1, DEAL_MAX_PAGES + 1):
            filters = SearchFilters(
                collection=collection_name,
                model=model,
                backdrop=backdrop,
                symbol=symbol,
                number=parsed.number,
                ordering=Ordering.PRICE_ASC,
                page=page,
                per_page=DEAL_SEARCH_PER_PAGE,
            )
            result = self._source.search_lots(filters)
            all_lots.extend(result.items)
            if not result.items:
                # Пустая страница — конца выдачи достигнуто.
                hit_page_cap = False
                break
            if result.pages is not None and page >= result.pages:
                # Загрузилась вся выдача по страницам.
                hit_page_cap = False
                break

        # Сливаем страницы, пересортировываем по цене (int) — API не гарантирует
        # строгий порядок PRICE_ASC между маркетами, и источник пересортировывает
        # только внутри страницы.
        lots = sorted(all_lots, key=lambda lot: lot.price_nano)
        deduped = _dedupe_lots(lots)
        if not deduped:
            return EMPTY_RESULT_TEXT, None, None

        candidates = [lot for lot in deduped if _within_price(lot, parsed)]
        if not candidates:
            return (
                "Найдены лоты, но ни один не попадает в заданный диапазон цен "
                "(от=... / до=...). Попробуйте поднять границу «до» или убрать "
                "фильтр цены.",
                None,
                None,
            )

        subject = candidates[0]
        next_lot = _find_next_similar(
            deduped,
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

        if hit_page_cap and next_lot is None:
            # Не утверждаем, что похожие лоты отсутствуют во всей коллекции:
            # проверить до конца мы не можем (лимит страниц и лимит per_page).
            notes.append(
                f"ℹ️ Проверено первые {len(all_lots)} лотов "
                f"(до {DEAL_MAX_PAGES} страниц по {DEAL_SEARCH_PER_PAGE}). "
                "Дальнейшая проверка не выполнялась — похожие лоты могут быть глубже."
            )

        buy_order_text = self._buy_order_text(
            collection_name, model, backdrop, symbol, subject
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
            return (
                "⚠️ заявка на покупку: не удалось получить (источник данных "
                "недоступен или прислал неожиданный ответ)."
            )

        top = result.top
        if top is None:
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
