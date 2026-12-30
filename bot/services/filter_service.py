"""Сохранённые фильтры и отбор выгодных лотов (задача 7): /add, /filters, /delete.

Чистая логика без aiogram и без импорта конкретного источника: работает
только через общий интерфейс ``GiftSource`` и хранилище ``FilterStorage``.
Цены — целые нанотоны (int), разница в процентах — точный Decimal (без float).

Отбор выгодных лотов по фильтру (``find_new_deals``):

— загрузка лотов страницами по 20, не больше FILTER_MAX_PAGES страниц
  (живой API Thermos принимает per_page не больше 20: на 21/25/50/100
  отвечает HTTP 400 — проверено в задаче 5), БЕЗ фильтра цены в запросе
  и по ВСЕМ маркетам; страницы сливаются, пересортировываются по
  price_nano (int) и дедуплицируются по подарку (collection + number);
— лоты группируются по моделям: если модель задана в фильтре, берутся
  только лоты этой модели (фильтр уходит и в запрос, и проверяется локально);
  сравниваются самый дешёвый лот группы и следующий уникальный лот той же
  модели (и того же фона — если фон задан в фильтре);
— максимальная цена фильтра применяется ПОСЛЕ сравнения, а не в запросе:
  иначе граница цены могла бы скрыть следующий похожий лот;
— проходят отбор только пары с разницей >= min_diff_percent фильтра;
  сам выгодный (самый дешёвый) лот при этом проверяется на новизну:
  повтор с той же или более высокой ценой не проходит снова, а снижение
  цены того же лота проходит как новое событие.

Поиск кандидатов и фиксация seen_lots разделены: ``find_new_deals`` только
находит кандидатов, а ``commit_deals`` отмечает их после фактической доставки
ответа. Так обрезанные или недоставленные лоты не теряются.

Расписания и автоматической рассылки здесь нет (это задача 8): проверка
выполняется вручную командой /check.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Optional

from bot.services.common import (
    INTERNAL_ERROR_TEXT,
    NowProvider,
    source_error_text,
    utc_now,
)
from bot.services.deal_service import format_percent
from bot.services.errors import SearchCommandError
from bot.services.filter_parsing import parse_add_command
from bot.services.formatting import with_deal_disclaimer
from bot.services.references import resolve_attribute, resolve_collection
from bot.services.ton_units import format_ton
from bot.sources.base import GiftSource, Ordering, SearchFilters
from bot.sources.exceptions import SourceError
from bot.sources.models import Lot
from bot.storage.database import (
    MAX_FILTERS,
    FilterStorage,
    PriceTooLargeError,
    SavedFilter,
    TooManyFiltersError,
)

logger = logging.getLogger(__name__)

# Сколько лотов запрашивать на странице. Живой API Thermos ограничивает
# per_page <= 20 (на 21/25/50/100 отдаёт HTTP 400) — см. задачу 5.
FILTER_SEARCH_PER_PAGE = 20

# Максимум страниц при отборе (5 страниц по 20 лотов = до 100 лотов).
FILTER_MAX_PAGES = 5

# ID фильтра в /delete и /check: только цифры без знака.
_ID_PATTERN = re.compile(r"^\d+$")

_ADD_EXAMPLE = "/add Xmas Stocking; модель=Snow; до=10; разница=15"


@dataclass(frozen=True)
class FilterDeal:
    """Один отобранный выгодный лот: самый дешёвый против следующего похожего."""

    saved_filter: SavedFilter
    subject: Lot
    next_lot: Lot
    difference_percent: Decimal

    @property
    def difference_text(self) -> str:
        """Разница для показа человеку (та же логика, что в /deal)."""
        return format_percent(
            self.next_lot.price_nano - self.subject.price_nano,
            self.next_lot.price_nano,
        )


class CheckResult(str):
    """Текст /check вместе с кандидатами, из которых нужно отметить доставленные.

    Это ``str``-подкласс для обратной совместимости с вызовами, которые
    ожидают обычный текст. ``deals`` и ``deal_lines`` хранят пары «сделка —
    её полная строка в ответе». После обрезки Telegram ``included_deals``
    возвращает только сделки, строки которых целиком остались в ответе.
    Сами по себе кандидаты в базу не записываются.
    """

    deals: tuple[FilterDeal, ...]
    deal_lines: tuple[str, ...]

    def __new__(
        cls,
        text: str,
        *,
        deals: Iterable[FilterDeal] = (),
        deal_lines: Iterable[str] = (),
    ) -> "CheckResult":
        instance = super().__new__(cls, text)
        instance.deals = tuple(deals)
        instance.deal_lines = tuple(deal_lines)
        if len(instance.deals) != len(instance.deal_lines):
            raise ValueError("для каждой сделки /check нужна своя строка")
        return instance

    @property
    def text(self) -> str:
        """Обычный ``str`` для маршрутизатора и старых вызовов."""
        return str(self)

    def included_deals(self, text: str) -> tuple[FilterDeal, ...]:
        """Выбрать сделки, полные строки которых есть в фактическом ответе.

        Поиск идёт по порядку ответа, поэтому одинаковые строки не путают
        разные лоты. Если строка обрезана или отсутствует, она и все следующие
        сделки не помечаются: повторный /check покажет их заново.
        """
        included: list[FilterDeal] = []
        cursor = 0
        for deal, line in zip(self.deals, self.deal_lines):
            # Ищем именно целую строку, а не подстроку внутри другого лота
            # или служебного текста с таким же названием.
            position = text.find(line, cursor)
            while position >= 0:
                end = position + len(line)
                starts_line = position == 0 or text[position - 1] == "\n"
                ends_line = end == len(text) or text[end] == "\n"
                if starts_line and ends_line:
                    break
                position = text.find(line, position + 1)
            if position < 0:
                break
            included.append(deal)
            cursor = position + len(line)
        return tuple(included)


def _diff_percent_decimal(subject_price_nano: int, next_price_nano: int) -> Decimal:
    """Точная разница в процентах через Decimal: (next-subject)/next*100.

    Без float и без округления для сравнения с порогом: округление до
    2 знаков — только в показе (format_percent из deal_service).
    """
    if next_price_nano <= 0:
        return Decimal("0")
    return Decimal(next_price_nano - subject_price_nano) * Decimal(100) / Decimal(
        next_price_nano
    )


def _gift_key(lot: Lot) -> Optional[tuple[str, int]]:
    """Ключ подарка для дедупликации: коллекция + номер (если номер есть)."""
    if lot.number is None:
        return None
    return (lot.collection.casefold(), lot.number)


def _dedupe_lots(lots: list[Lot]) -> list[Lot]:
    """Убрать дубли одного подарка на разных маркетах.

    Лоты приходят отсортированными по цене по возрастанию, поэтому в дубле
    остаётся самая дешёвая копия. Лот без номера уникален — не дедуплицируем.
    (Та же логика, что в deal_service: подарок не сравнивается сам с собой.)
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


def _same_name(left: Optional[str], right: Optional[str]) -> bool:
    """Одинаковые ли названия (без учёта регистра). None == None."""
    if left is None or right is None:
        return left is None and right is None
    return left.casefold() == right.casefold()


def _attr_name(lot: Lot, which: str) -> Optional[str]:
    attr = getattr(lot, which)
    return attr.name if attr is not None else None


def _matches_filter(lot: Lot, saved: SavedFilter) -> bool:
    """Подходит ли лот под заданные в фильтре модель и фон (локальная проверка).

    Модель и фон в фильтре уходят и в запрос к источнику, но проверяются
    ещё и здесь: источник/кэш может прислать лишнее, а отбор должен быть
    точным. Цена НЕ проверяется здесь — max_price применяется после сравнения.
    """
    if saved.model is not None and not _same_name(_attr_name(lot, "model"), saved.model):
        return False
    if saved.backdrop is not None and not _same_name(
        _attr_name(lot, "backdrop"), saved.backdrop
    ):
        return False
    return True


def _group_key(lot: Lot, *, group_by_backdrop: bool) -> tuple[Optional[str], Optional[str]]:
    """Ключ группы сравнения: модель (+ фон, если фон задан в фильтре)."""
    model_key = _attr_name(lot, "model")
    model_key = model_key.casefold() if model_key is not None else None
    backdrop_key: Optional[str] = None
    if group_by_backdrop:
        backdrop_name = _attr_name(lot, "backdrop")
        backdrop_key = backdrop_name.casefold() if backdrop_name is not None else None
    return (model_key, backdrop_key)


def _describe_filter(saved: SavedFilter) -> str:
    """Условия фильтра одной строкой: «Коллекция; модель=...; до=... TON; разница>=15%»."""
    parts = [saved.collection]
    if saved.model is not None:
        parts.append(f"модель={saved.model}")
    if saved.backdrop is not None:
        parts.append(f"фон={saved.backdrop}")
    if saved.max_price_nano is not None:
        parts.append(f"до={format_ton(saved.max_price_nano)} TON")
    parts.append(f"разница>={saved.min_diff_percent_text}%")
    return "; ".join(parts)


def _lot_title(lot: Lot) -> str:
    """Короткий заголовок лота: коллекция и, если есть, номер."""
    title = lot.collection
    if lot.number is not None:
        title += f" #{lot.number}"
    return title


def _parse_filter_id(args: Optional[str], *, command: str) -> int:
    """Разобрать ID фильтра из аргументов /delete или /check [ID]."""
    cleaned = (args or "").strip()
    if not cleaned:
        raise SearchCommandError(
            f"не указан ID фильтра. Пример: {command} 1. Список: /filters"
        )
    if not _ID_PATTERN.fullmatch(cleaned):
        raise SearchCommandError(
            f"ID фильтра должен быть целым числом без знака, получено «{cleaned}». "
            f"Пример: {command} 1. Список: /filters"
        )
    value = int(cleaned)
    if value <= 0:
        raise SearchCommandError(
            f"ID фильтра должен быть положительным числом, получено «{cleaned}». "
            f"Пример: {command} 1. Список: /filters"
        )
    return value


class FilterService:
    """Фильтры выгодных лотов: /add, /filters, /delete, проверка /check.

    Синхронный: источник и хранилище синхронные. Ошибки формата и источников
    превращаются в понятные тексты; traceback до пользователя не доходит.
    """

    def __init__(
        self,
        source: GiftSource,
        storage: FilterStorage,
        *,
        now_provider: NowProvider = utc_now,
    ) -> None:
        self._source = source
        self._storage = storage
        # Сейчас нужен только для единообразия с остальными сервисами;
        # время сохранения хранит само хранилище.
        self._now_provider = now_provider

    # -- /add -------------------------------------------------------------------

    def add_filter(self, args: str) -> str:
        """Полная обработка /add: разбор, подсказки при опечатках, сохранение."""
        try:
            return self._add_filter(args)
        except SearchCommandError as error:
            return f"⚠️ {error}"
        except TooManyFiltersError as error:
            return f"⚠️ {error}"
        except PriceTooLargeError as error:
            return f"⚠️ {error}"
        except SourceError as error:
            return source_error_text(error)
        except Exception:
            logger.exception("внутренняя ошибка при обработке /add")
            return INTERNAL_ERROR_TEXT

    def _add_filter(self, args: str) -> str:
        parsed = parse_add_command(args)

        # Лимит проверяем до похода в справочники: быстро и без лишних запросов.
        if self._storage.count_filters() >= MAX_FILTERS:
            return (
                f"⚠️ Достигнут лимит фильтров: уже сохранено {MAX_FILTERS} "
                f"(максимум {MAX_FILTERS}). Сначала удалите один (/filters, "
                "затем /delete ID), потом добавляйте новый."
            )

        collection_name, error_text = resolve_collection(
            self._source, parsed.collection, command_hint="/add"
        )
        if error_text is not None or collection_name is None:
            return error_text or INTERNAL_ERROR_TEXT

        model = parsed.model
        if model is not None:
            model, error_text = resolve_attribute(
                self._source, collection_name, "модель", "не найдена", "models", model
            )
            if error_text is not None or model is None:
                return error_text or INTERNAL_ERROR_TEXT

        backdrop = parsed.backdrop
        if backdrop is not None:
            backdrop, error_text = resolve_attribute(
                self._source, collection_name, "фон", "не найден", "backdrops", backdrop
            )
            if error_text is not None or backdrop is None:
                return error_text or INTERNAL_ERROR_TEXT

        saved = self._storage.add_filter(
            collection_name,
            model=model,
            backdrop=backdrop,
            max_price_nano=parsed.max_price_nano,
            min_diff_percent=parsed.min_diff_percent,
        )
        total = self._storage.count_filters()
        return (
            f"✅ Фильтр сохранён (ID={saved.id}): {_describe_filter(saved)}\n"
            f"Всего фильтров: {total} из {MAX_FILTERS}. "
            "Список: /filters, удаление: /delete ID, проверка: /check"
        )

    # -- /filters ---------------------------------------------------------------

    def list_filters(self) -> str:
        """Полная обработка /filters: список фильтров с id и условиями."""
        try:
            filters = self._storage.list_filters()
        except Exception:
            logger.exception("внутренняя ошибка при обработке /filters")
            return INTERNAL_ERROR_TEXT
        if not filters:
            return (
                "Сохранённых фильтров пока нет.\n"
                f"Добавить фильтр: {_ADD_EXAMPLE}"
            )
        lines = [f"Сохранённые фильтры ({len(filters)} из {MAX_FILTERS}):"]
        for saved in filters:
            lines.append(f"{saved.id}. ID={saved.id}: {_describe_filter(saved)}")
        lines.append("Удаление фильтра: /delete ID")
        return "\n".join(lines)

    # -- /delete ----------------------------------------------------------------

    def delete_filter(self, args: str) -> str:
        """Полная обработка /delete ID: удалить фильтр по его ID."""
        try:
            filter_id = _parse_filter_id(args, command="/delete")
        except SearchCommandError as error:
            return f"⚠️ {error}"
        try:
            saved = self._storage.get_filter(filter_id)
            if saved is None:
                return (
                    f"⚠️ Фильтра с ID={filter_id} нет. Сейчас сохранено "
                    f"фильтров: {self._storage.count_filters()}. Список: /filters"
                )
            self._storage.delete_filter(filter_id)
        except Exception:
            logger.exception("внутренняя ошибка при обработке /delete")
            return INTERNAL_ERROR_TEXT
        return (
            f"Фильтр ID={filter_id} удалён ({_describe_filter(saved)}). "
            f"Всего фильтров теперь: {self._storage.count_filters()} из {MAX_FILTERS}."
        )

    # -- отбор выгодных лотов -----------------------------------------------------

    def find_new_deals(self, saved_filter: SavedFilter) -> list[FilterDeal]:
        """Найти новые выгодные лоты, не записывая их в хранилище.

        Возвращает список FilterDeal (самый дешёвый лот группы + следующий
        похожий + точная разница). Фиксация seen_lots выполняется отдельным
        методом ``commit_deals`` после доставки ответа. Правило новизны то же,
        что у автоматических уведомлений: цена ниже минимальной уже замеченной
        цены лота либо лот ещё не замечался.
        Ошибки источника (SourceError) передаются вызывающему.
        """
        deduped = self._load_lots(saved_filter)
        group_by_backdrop = saved_filter.backdrop is not None

        groups: dict[tuple[Optional[str], Optional[str]], list[Lot]] = {}
        for lot in deduped:
            if not _matches_filter(lot, saved_filter):
                continue
            key = _group_key(lot, group_by_backdrop=group_by_backdrop)
            groups.setdefault(key, []).append(lot)

        deals: list[FilterDeal] = []
        for group_lots in groups.values():
            if len(group_lots) < 2:
                continue
            # Группа уже по возрастанию цены: первый — самый дешёвый,
            # второй — следующий уникальный похожий.
            subject, next_lot = group_lots[0], group_lots[1]
            difference = _diff_percent_decimal(
                subject.price_nano, next_lot.price_nano
            )
            if difference < saved_filter.min_diff_percent:
                continue
            # max_price — ПОСЛЕ сравнения: сам дешёвый лот должен попасть
            # в границу, а следующий похожий может быть дороже.
            if (
                saved_filter.max_price_nano is not None
                and subject.price_nano > saved_filter.max_price_nano
            ):
                continue
            # Только проверка новизны (без записи): запись — в commit_deals.
            if not self._storage.is_new_lot(
                subject.marketplace, subject.external_id, subject.price_nano
            ):
                continue
            deals.append(
                FilterDeal(
                    saved_filter=saved_filter,
                    subject=subject,
                    next_lot=next_lot,
                    difference_percent=difference,
                )
            )
        return deals

    def commit_deals(self, deals: Iterable[FilterDeal]) -> None:
        """Отметить только реально доставленные сделки в seen_lots.

        Метод вызывается после успешной отправки ответа в Telegram. При ошибке
        отправки он не вызывается, поэтому лоты остаются новыми и появятся при
        следующей проверке.
        """
        for deal in deals:
            self._storage.check_and_mark_seen(
                filter_id=deal.saved_filter.id,
                marketplace=deal.subject.marketplace,
                external_id=deal.subject.external_id,
                price_nano=deal.subject.price_nano,
            )

    def _load_lots(self, saved_filter: SavedFilter) -> list[Lot]:
        """Загрузить лоты фильтра страницами по 20 (не больше FILTER_MAX_PAGES).

        Без фильтра цены и по всем маркетам — иначе граница «до» могла бы
        скрыть следующий похожий лот. Остановка: пустая страница или
        достигнута последняя страница выдачи (result.pages).
        Страницы сливаются, пересортировываются по price_nano и
        дедуплицируются по подарку (collection + number).
        """
        all_lots: list[Lot] = []
        for page in range(1, FILTER_MAX_PAGES + 1):
            filters = SearchFilters(
                collection=saved_filter.collection,
                model=saved_filter.model,
                backdrop=saved_filter.backdrop,
                ordering=Ordering.PRICE_ASC,
                page=page,
                per_page=FILTER_SEARCH_PER_PAGE,
            )
            result = self._source.search_lots(filters)
            all_lots.extend(result.items)
            if not result.items:
                break
            if result.pages is not None and page >= result.pages:
                break
        lots = sorted(all_lots, key=lambda lot: lot.price_nano)
        return _dedupe_lots(lots)

    # -- /check (ручная проверка, без расписания) --------------------------------

    def check_filters(self, args: str) -> CheckResult:
        """Ручная проверка фильтров: /check (все) или /check ID (один).

        Показывает только НОВЫЕ выгодные лоты. Кандидаты не отмечаются
        замеченными здесь: маршрутизатор получит ``CheckResult`` с их полными
        строками, а фиксация произойдёт после доставки ответа в Telegram.
        """
        return self._check_filters(args)

    @staticmethod
    def _deal_line(deal: FilterDeal) -> str:
        """Полная строка одной сделки в ответе /check."""
        return (
            f"• {_lot_title(deal.subject)} — "
            f"{format_ton(deal.subject.price_nano)} TON "
            f"({deal.subject.marketplace}); следующий похожий: "
            f"{format_ton(deal.next_lot.price_nano)} TON "
            f"({deal.next_lot.marketplace}), разница "
            f"{deal.difference_text}%"
        )

    @staticmethod
    def _check_result(
        text: str,
        *,
        deals: Iterable[FilterDeal] = (),
        deal_lines: Iterable[str] = (),
    ) -> CheckResult:
        """Сформировать результат с обязательной оговоркой /deal."""
        return CheckResult(
            with_deal_disclaimer(text), deals=deals, deal_lines=deal_lines
        )

    def _check_filters(self, args: str) -> CheckResult:
        try:
            cleaned = (args or "").strip()
            if cleaned:
                filter_id = _parse_filter_id(cleaned, command="/check")
                saved = self._storage.get_filter(filter_id)
                if saved is None:
                    return self._check_result(
                        f"⚠️ Фильтра с ID={filter_id} нет. Список: /filters"
                    )
                targets = [saved]
            else:
                targets = self._storage.list_filters()
        except SearchCommandError as error:
            return self._check_result(f"⚠️ {error}")
        except Exception:
            logger.exception("внутренняя ошибка при подготовке /check")
            return self._check_result(INTERNAL_ERROR_TEXT)

        if not targets:
            return self._check_result(
                "Сохранённых фильтров пока нет — проверять нечего.\n"
                f"Добавить фильтр: {_ADD_EXAMPLE}"
            )

        try:
            sections: list[str] = []
            candidates: list[FilterDeal] = []
            candidate_lines: list[str] = []
            total_new = 0
            for saved in targets:
                header = f"Фильтр ID={saved.id} ({_describe_filter(saved)}):"
                try:
                    deals = self.find_new_deals(saved)
                except SourceError as error:
                    # Ошибка одного фильтра не должна выбрасывать из ответа
                    # уже найденные лоты предыдущих: иначе они потеряются.
                    sections.append(
                        f"{header} не удалось проверить: {source_error_text(error)}"
                    )
                    continue
                except PriceTooLargeError as error:
                    sections.append(f"{header} {error}")
                    continue
                total_new += len(deals)
                if not deals:
                    sections.append(f"{header} новых выгодных лотов нет.")
                    continue
                lines = [f"{header} найдено новых: {len(deals)}."]
                for deal in deals:
                    line = self._deal_line(deal)
                    lines.append(line)
                    candidates.append(deal)
                    candidate_lines.append(line)
                sections.append("\n".join(lines))
        except SourceError as error:
            return self._check_result(source_error_text(error))
        except Exception:
            logger.exception("внутренняя ошибка при обработке /check")
            return self._check_result(INTERNAL_ERROR_TEXT)

        if total_new == 0:
            headline = "🔎 Проверка фильтров: новых выгодных лотов не найдено."
        else:
            headline = (
                f"🔎 Проверка фильтров: найдено новых выгодных лотов: {total_new}."
            )
        return self._check_result(
            "\n".join([headline, *sections]),
            deals=candidates,
            deal_lines=candidate_lines,
        )
