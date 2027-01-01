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
from bot.services.errors import NameNotFoundError, SearchCommandError
from bot.services.filter_parsing import parse_add_command
from bot.services.formatting import with_deal_disclaimer
from bot.services.lot_selection import (
    attr_name as _attr_name_from_lot,
    dedupe_lots as _dedupe_lots,
    gift_key as _gift_key,
    group_key as _group_key,
    normalize_name as _normalize_name,
    same_name as _same_name,
    sample_note,
)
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

_ADD_EXAMPLE = "/add Xmas Stocking; разница=15"


class FilterLimitError(ValueError):
    """Уже сохранено MAX_FILTERS фильтров: текст готов для показа человеку."""


@dataclass(frozen=True)
class FilterDeal:
    """Один отобранный выгодный лот: самый дешёвый против следующего похожего."""

    saved_filter: SavedFilter
    subject: Lot
    next_lot: Lot
    difference_percent: Decimal
    generation: Optional[int] = None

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
    claimed_keys: tuple[tuple[str, str, int], ...]
    claim_owner: Optional[object]
    storage: Optional[FilterStorage]
    _claims_released: bool

    def __new__(
        cls,
        text: str,
        *,
        deals: Iterable[FilterDeal] = (),
        deal_lines: Iterable[str] = (),
        claimed_keys: Iterable[tuple[str, str, int]] = (),
        claim_owner: Optional[object] = None,
        storage: Optional[FilterStorage] = None,
    ) -> "CheckResult":
        instance = super().__new__(cls, text)
        instance.deals = tuple(deals)
        instance.deal_lines = tuple(deal_lines)
        instance.claimed_keys = tuple(claimed_keys)
        instance.claim_owner = claim_owner
        instance.storage = storage
        instance._claims_released = False
        if len(instance.deals) != len(instance.deal_lines):
            raise ValueError("для каждой сделки /check нужна своя строка")
        return instance

    def release_claims(self) -> None:
        """Освободить временные владения после попытки доставки ответа."""
        if self._claims_released:
            return
        self._claims_released = True
        if self.storage is not None and self.claim_owner is not None:
            self.storage.release_deals(self.claimed_keys, owner=self.claim_owner)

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


def _attr_name(lot: Lot, which: str) -> Optional[str]:
    return _attr_name_from_lot(getattr(lot, which))


def _matches_filter(lot: Lot, saved: SavedFilter) -> bool:
    """Локальная проверка коллекции и атрибутов до дедупликации/группировки.

    Модель и фон в фильтре уходят и в запрос к источнику, но проверяются
    ещё и здесь: источник/кэш может прислать лишнее, а отбор должен быть
    точным. Цена НЕ проверяется здесь — max_price применяется после сравнения.
    """
    if _normalize_name(lot.collection) != _normalize_name(saved.collection):
        return False
    if saved.model is not None and not _same_name(_attr_name(lot, "model"), saved.model):
        return False
    if saved.backdrop is not None and not _same_name(
        _attr_name(lot, "backdrop"), saved.backdrop
    ):
        return False
    return True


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
        except (NameNotFoundError, FilterLimitError) as error:
            return str(error)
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
        saved, total = self.add_filter_data(args)
        return (
            f"✅ Фильтр сохранён (ID={saved.id}): {_describe_filter(saved)}\n"
            f"Всего фильтров: {total} из {MAX_FILTERS}. "
            "Список: /filters, удаление: /delete ID, проверка: /check"
        )


    def add_filter_data(self, args: str) -> tuple[SavedFilter, int]:
        """Разобрать и сохранить фильтр: (сохранённый фильтр, всего фильтров).

        Общая логика для /add и Mini App. Ошибки: SearchCommandError (формат),
        NameNotFoundError (нет в справочнике), FilterLimitError (лимит до
        проверки справочников), TooManyFiltersError/PriceTooLargeError (хранилище).
        """
        parsed = parse_add_command(args)

        # Лимит проверяем до похода в справочники: быстро и без лишних запросов.
        if self._storage.count_filters() >= MAX_FILTERS:
            raise FilterLimitError(
                f"⚠️ Достигнут лимит фильтров: уже сохранено {MAX_FILTERS} "
                f"(максимум {MAX_FILTERS}). Сначала удалите один (/filters, "
                "затем /delete ID), потом добавляйте новый."
            )

        collection_name, error_text = resolve_collection(
            self._source, parsed.collection, command_hint="/add"
        )
        if error_text is not None or collection_name is None:
            raise NameNotFoundError(error_text or INTERNAL_ERROR_TEXT)

        model = parsed.model
        if model is not None:
            model, error_text = resolve_attribute(
                self._source, collection_name, "модель", "не найдена", "models", model
            )
            if error_text is not None or model is None:
                raise NameNotFoundError(error_text or INTERNAL_ERROR_TEXT)

        backdrop = parsed.backdrop
        if backdrop is not None:
            backdrop, error_text = resolve_attribute(
                self._source, collection_name, "фон", "не найден", "backdrops", backdrop
            )
            if error_text is not None or backdrop is None:
                raise NameNotFoundError(error_text or INTERNAL_ERROR_TEXT)

        saved = self._storage.add_filter(
            collection_name,
            model=model,
            backdrop=backdrop,
            max_price_nano=parsed.max_price_nano,
            min_diff_percent=parsed.min_diff_percent,
        )
        return saved, self._storage.count_filters()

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
        deals, _sample = self.find_new_deals_with_sample(saved_filter)
        return deals

    def find_new_deals_with_sample(
        self, saved_filter: SavedFilter
    ) -> tuple[list[FilterDeal], str]:
        """Найти сделки и честно описать ограниченную постраничную выборку."""
        loaded = self._load_lot_sample(saved_filter)
        matched = self._matched_lots(saved_filter, loaded.items)
        for lot in matched:
            self._storage.observe_lot(
                lot.marketplace, lot.external_id, lot.price_nano,
                observed_at_epoch=int(self._now_provider().timestamp()),
            )
        deals = self._deals_from_matched(saved_filter, matched)
        note = sample_note(
            viewed=len(loaded.items),
            unique=len(matched),
            page_cap_hit=loaded.page_cap_hit,
            max_pages=FILTER_MAX_PAGES,
            per_page=FILTER_SEARCH_PER_PAGE,
        )
        return deals, note

    @staticmethod
    def _matched_lots(saved_filter: SavedFilter, lots: Iterable[Lot]) -> list[Lot]:
        """Сначала отфильтровать локально, затем дедуплицировать."""
        return _dedupe_lots(
            [lot for lot in lots if _matches_filter(lot, saved_filter)]
        )

    def _deals_from_matched(
        self, saved_filter: SavedFilter, matched: list[Lot]
    ) -> list[FilterDeal]:
        """Локально отфильтровать, дедуплицировать и сгруппировать лоты.

        Защита нужна и для прямых внутренних вызовов: чужая коллекция или
        неизвестная модель не должны попасть в пару даже без предварительной
        обработки вызывающим кодом.
        """
        matched = _dedupe_lots(
            [lot for lot in matched if _matches_filter(lot, saved_filter)]
        )
        group_by_backdrop = saved_filter.backdrop is not None
        groups: dict[tuple[object, ...], list[Lot]] = {}
        for lot in matched:
            key = _group_key(lot, group_by_backdrop=group_by_backdrop)
            # Две неизвестные модели не образуют подтверждённую пару.
            if len(key) < 2 or key[1] is None:
                continue
            groups.setdefault(key, []).append(lot)

        deals: list[FilterDeal] = []
        for group_lots in groups.values():
            if len(group_lots) < 2:
                continue
            subject, next_lot = group_lots[0], group_lots[1]
            if next_lot.price_nano <= subject.price_nano:
                continue
            difference = _diff_percent_decimal(
                subject.price_nano, next_lot.price_nano
            )
            if difference < saved_filter.min_diff_percent:
                continue
            if (
                saved_filter.max_price_nano is not None
                and subject.price_nano > saved_filter.max_price_nano
            ):
                continue
            if not self._storage.is_new_lot(
                subject.marketplace, subject.external_id, subject.price_nano
            ):
                continue
            if self._storage.is_deal_claimed(
                subject.marketplace, subject.external_id, subject.price_nano
            ):
                continue
            deals.append(
                FilterDeal(
                    saved_filter=saved_filter,
                    subject=subject,
                    next_lot=next_lot,
                    difference_percent=difference,
                    generation=self._storage.observation_generation(
                        subject.marketplace, subject.external_id, subject.price_nano,
                    ),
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
                generation=deal.generation,
            )

    def _load_lot_sample(self, saved_filter: SavedFilter):
        """Загрузить сырые лоты и метаданные неполной выборки."""
        filters = SearchFilters(
            collection=saved_filter.collection,
            model=saved_filter.model,
            backdrop=saved_filter.backdrop,
            ordering=Ordering.PRICE_ASC,
            page=1,
            per_page=FILTER_SEARCH_PER_PAGE,
        )
        from bot.services.lot_selection import load_lots

        return load_lots(
            self._source,
            filters,
            max_pages=FILTER_MAX_PAGES,
            per_page=FILTER_SEARCH_PER_PAGE,
        )

    def _load_lots(self, saved_filter: SavedFilter) -> list[Lot]:
        """Загрузить лоты фильтра страницами по 20 (не больше FILTER_MAX_PAGES).

        Без фильтра цены и по всем маркетам — иначе граница «до» могла бы
        скрыть следующий похожий лот. Остановка: пустая страница или
        достигнута последняя страница выдачи (result.pages).
        """
        return self._load_lot_sample(saved_filter).items

    # -- /check (ручная проверка, без расписания) --------------------------------

    def check_filters(self, args: str) -> CheckResult:
        """Ручная проверка фильтров без резервирования доставки."""
        return self._check_filters(args)

    def check_filters_for_delivery(self, args: str) -> CheckResult:
        """Подготовить /check к реальной отправке в Telegram.

        Кандидаты получают временные владения до возврата ответа. Автоцикл
        видит их и не отправит тот же лот параллельно; callback завершения
        снимет владения даже при ошибке Telegram.
        """
        return self._check_filters(args, reserve=True)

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
        claimed_keys: Iterable[tuple[str, str, int]] = (),
        claim_owner: Optional[object] = None,
        storage: Optional[FilterStorage] = None,
    ) -> CheckResult:
        """Сформировать результат с обязательной оговоркой /deal."""
        return CheckResult(
            with_deal_disclaimer(text),
            deals=deals,
            deal_lines=deal_lines,
            claimed_keys=claimed_keys,
            claim_owner=claim_owner,
            storage=storage,
        )

    def _reserve_deals(
        self, deals: Iterable[FilterDeal], owner: object
    ) -> tuple[list[FilterDeal], list[tuple[str, str, int]], int]:
        accepted: list[FilterDeal] = []
        keys: list[tuple[str, str, int]] = []
        skipped = 0
        for deal in deals:
            subject = deal.subject
            key = (subject.marketplace, subject.external_id, subject.price_nano)
            if not self._storage.claim_deal(*key, owner=owner):
                skipped += 1
                continue
            accepted.append(deal)
            keys.append(key)
        return accepted, keys, skipped

    def _check_filters(self, args: str, *, reserve: bool = False) -> CheckResult:
        claim_owner = object() if reserve else None
        claimed_keys: list[tuple[str, str, int]] = []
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
            candidate_keys: set[tuple[str, str, int]] = set()
            total_new = 0
            failed_filters = 0
            skipped_claimed = 0
            for saved in targets:
                header = f"Фильтр ID={saved.id} ({_describe_filter(saved)}):"
                try:
                    deals, sample = self.find_new_deals_with_sample(saved)
                except SourceError as error:
                    # Ошибка одного фильтра не должна выбрасывать из ответа
                    # уже найденные лоты предыдущих: иначе они потеряются.
                    failed_filters += 1
                    sections.append(
                        f"{header} не удалось проверить: {source_error_text(error)}"
                    )
                    continue
                except PriceTooLargeError as error:
                    failed_filters += 1
                    sections.append(f"{header} {error}")
                    continue
                # Один лот может подойти нескольким фильтрам. В одном ответе
                # он показывается только один раз, независимо от резервирования.
                unique_deals: list[FilterDeal] = []
                for deal in deals:
                    subject = deal.subject
                    key = (
                        subject.marketplace,
                        subject.external_id,
                        subject.price_nano,
                    )
                    if key in candidate_keys:
                        continue
                    candidate_keys.add(key)
                    unique_deals.append(deal)
                deals = unique_deals
                if reserve:
                    deals, keys, skipped = self._reserve_deals(deals, claim_owner)
                    claimed_keys.extend(keys)
                    skipped_claimed += skipped
                total_new += len(deals)
                if not deals:
                    sections.append(f"{header} новых выгодных лотов нет.\n{sample}")
                    continue
                # Metadata стоит до списка: при обрезке Telegram warning о
                # неполной выборке не будет потерян за длинными строками лотов.
                lines = [f"{header} найдено новых: {len(deals)}.", sample]
                for deal in deals:
                    line = self._deal_line(deal)
                    lines.append(line)
                    candidates.append(deal)
                    candidate_lines.append(line)
                sections.append("\n".join(lines))
        except SourceError as error:
            if claim_owner is not None:
                self._storage.release_deals(claimed_keys, owner=claim_owner)
            return self._check_result(source_error_text(error))
        except Exception:
            if claim_owner is not None:
                self._storage.release_deals(claimed_keys, owner=claim_owner)
            logger.exception("внутренняя ошибка при обработке /check")
            return self._check_result(INTERNAL_ERROR_TEXT)

        if skipped_claimed:
            sections.append(
                f"⚠️ {skipped_claimed} лотов уже обрабатываются другой проверкой; "
                "они не показаны повторно."
            )
        if failed_filters == len(targets):
            headline = (
                "⚠️ Не удалось проверить ни один фильтр: "
                "новых лотов не определяем."
            )
        elif total_new == 0 and skipped_claimed and not failed_filters:
            headline = (
                "🔎 Проверка фильтров: подходящие лоты уже обрабатываются "
                "другой проверкой."
            )
        elif total_new == 0:
            headline = "🔎 Проверка фильтров: новых выгодных лотов не найдено."
            if failed_filters:
                headline += f" Не удалось проверить фильтров: {failed_filters}."
        else:
            headline = (
                f"🔎 Проверка фильтров: найдено новых выгодных лотов: {total_new}."
            )
        return self._check_result(
            "\n".join([headline, *sections]),
            deals=candidates,
            deal_lines=candidate_lines,
            claimed_keys=claimed_keys if reserve else (),
            claim_owner=claim_owner if reserve else None,
            storage=self._storage if reserve else None,
        )
