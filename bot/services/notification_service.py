"""Планировщик уведомлений владельцу (задача 8), без aiogram и сети.

Сервис синхронный: его вызывает фоновый worker. Он сам сериализует циклы,
перепроверяет каждый новый лот через GET, соблюдает часовой лимит и отмечает
успешную отправку в SQLite. Первая проверка фильтра только индексирует лоты.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional, Protocol

from bot.services.common import NowProvider, utc_now
from bot.services.filter_service import (
    CheckResult,
    FILTER_MAX_PAGES,
    FILTER_SEARCH_PER_PAGE,
    FilterService,
)
from bot.services.links import Button, Reply
from bot.services.lot_selection import sample_note
from bot.services.scanner_service import ScannerService, format_scan_hit, options_from_rule
from bot.services.ton_units import format_ton
from bot.sources.exceptions import SourceError, SourceHTTPError
from bot.storage.database import FilterStorage, SavedFilter

logger = logging.getLogger(__name__)

MSK = timezone(timedelta(hours=3))
MAX_PAGES = FILTER_MAX_PAGES
PER_PAGE = FILTER_SEARCH_PER_PAGE
SOURCE_FAILURE_THRESHOLD = 3
DISCLAIMER = (
    "Разница между ценами выставления, до вычета комиссий. "
    "История продаж не учтена, выгода не гарантирована"
)


class NotificationSender(Protocol):
    def send(self, text: str, buttons: tuple[Button, ...]) -> bool: ...


@dataclass(frozen=True)
class NotificationSettings:
    interval_seconds: float = 60.0
    max_per_hour: int = 10


# Сколько ждать занятого автоцикла перед ручным /check из Mini App.
CYCLE_WAIT_SECONDS = 20.0


class CheckBusyError(RuntimeError):
    """Ручная проверка сейчас невозможна (цикл занят или бот останавливается)."""


@dataclass(frozen=True)
class NotificationStatus:
    """Состояние уведомлений одним снимком (данные, без текста)."""

    paused: bool
    last_success_msk: Optional[str]
    last_error: Optional[str]
    get_failures: int
    disappeared: int
    delivery_failures: int
    sent_last_hour: int
    max_per_hour: int


@dataclass
class _CycleIssues:
    """Ошибки и пропуски одного цикла, видимые затем в /status."""

    errors: list[str] = field(default_factory=list)
    source_failures: int = 0
    get_failures: int = 0
    delivery_failures: int = 0
    disappeared: int = 0


class NotificationService:
    def __init__(
        self,
        source,
        storage: FilterStorage,
        sender: Optional[NotificationSender] = None,
        *,
        settings: NotificationSettings = NotificationSettings(),
        now_provider: NowProvider = utc_now,
        owner_id: int = 0,
        stop_event: Optional[threading.Event] = None,
        scanner: Optional[ScannerService] = None,
    ) -> None:
        self._owner_id = owner_id
        if settings.interval_seconds <= 0:
            raise ValueError("CHECK_INTERVAL_SECONDS должен быть больше 0")
        if settings.max_per_hour <= 0:
            raise ValueError("MAX_NOTIFICATIONS_PER_HOUR должен быть больше 0")
        self._source = source
        self._storage = storage
        self._sender = sender
        self._settings = settings
        self._now = now_provider
        self._filters = FilterService(source, storage, now_provider=now_provider)
        # Сканер PORTALS делит с фильтрами хранилище, отправителя, дедупликацию
        # (sent_notifications/seen_lots) и часовой лимит уведомлений.
        self._scanner = scanner if scanner is not None else ScannerService(source, storage)
        self._cycle_lock = threading.Lock()
        self._paused = False
        self._last_success: Optional[datetime] = None
        self._last_error: Optional[str] = None
        self._consecutive_failures = 0
        self._failure_warning_sent = False
        self._state_lock = threading.Lock()
        self._stop_event = stop_event if stop_event is not None else threading.Event()
        self._last_get_failures = 0
        self._last_delivery_failures = 0
        self._last_disappeared = 0
        set_source_stop = getattr(self._source, "set_stop_event", None)
        if callable(set_source_stop):
            set_source_stop(self._stop_event)

    @property
    def owner_id(self) -> int:
        return self._owner_id

    def attach_sender(self, sender) -> None:
        self._sender = sender

    @property
    def interval_seconds(self) -> float:
        return self._settings.interval_seconds

    @property
    def stop_event(self) -> threading.Event:
        return self._stop_event

    def _is_paused(self) -> bool:
        with self._state_lock:
            return self._paused

    def _is_stopped(self) -> bool:
        return self._stop_event.is_set()

    def stop(self) -> None:
        """Прервать длинные паузы и активные source/shutdown-ожидания."""
        with self._state_lock:
            self._paused = True
        self._stop_event.set()
        interrupt = getattr(self._source, "interrupt", None)
        close = getattr(self._source, "close", None)
        try:
            if callable(interrupt):
                interrupt()
            elif callable(close):
                close()
        except Exception:  # noqa: BLE001 — cleanup не маскирует остановку
            logger.exception("не удалось прервать запросы источника")

    def wait_interval(self) -> bool:
        """Ждать следующего цикла, пробуждаясь сразу при остановке."""
        return self._stop_event.wait(self._settings.interval_seconds)

    def run_cycle(self) -> int:
        """Один цикл; при наложении возвращает 0. Возвращает число отправленных."""
        if not self._cycle_lock.acquire(blocking=False):
            logger.warning("цикл уведомлений уже выполняется; пропуск")
            return 0
        try:
            if self._is_paused() or self._is_stopped():
                return 0
            issues = _CycleIssues()
            try:
                filters = self._storage.list_filters()
                sent = 0
                for saved in filters:
                    # Пауза проверяется перед каждым следующим фильтром.
                    if self._is_paused() or self._is_stopped():
                        break
                    try:
                        sent += self._check_filter(saved, issues)
                    except SourceError as exc:
                        issues.errors.append(f"фильтр {saved.id}: {exc}")
                        issues.source_failures += 1
                        logger.exception("сбой проверки фильтра %s: %s", saved.id, exc)
                    except Exception as exc:
                        issues.errors.append(f"фильтр {saved.id}: {exc}")
                        issues.source_failures += 1
                        logger.exception("неожиданная ошибка проверки фильтра %s", saved.id)

                # Сохранённые правила сканера PORTALS — в том же цикле и с тем
                # же учётом отправок, что и обычные фильтры выше.
                if not self._is_paused() and not self._is_stopped():
                    sent += self._check_scan_rules(issues)

                # Пауза/остановка прервали цикл: не называем его успешным и
                # не стираем предыдущий статус. Частичные ошибки всё же видны.
                if self._is_paused() or self._is_stopped():
                    self._last_get_failures = issues.get_failures
                    self._last_delivery_failures = issues.delivery_failures
                    self._last_disappeared = issues.disappeared
                    if issues.errors:
                        self._last_error = "; ".join(issues.errors)
                    return sent
                self._last_get_failures = issues.get_failures
                self._last_delivery_failures = issues.delivery_failures
                self._last_disappeared = issues.disappeared
                self._last_error = "; ".join(issues.errors) if issues.errors else None
                if issues.source_failures:
                    self._consecutive_failures += 1
                    self._warn_on_long_failure()
                else:
                    # Сбой доставки не называем сбоем Thermos, но ошибка
                    # остаётся видимой в _last_error и в отдельной строке status.
                    self._consecutive_failures = 0
                    self._failure_warning_sent = False
                if not issues.errors:
                    self._last_success = self._now()
                return sent
            except Exception as exc:
                self._last_error = str(exc)
                self._last_get_failures = issues.get_failures
                self._last_delivery_failures = issues.delivery_failures
                self._last_disappeared = issues.disappeared
                self._consecutive_failures += 1
                logger.exception("неожиданная ошибка цикла уведомлений")
                self._warn_on_long_failure()
                return 0
        finally:
            self._cycle_lock.release()

    def _check_filter(
        self, saved: SavedFilter, issues: Optional[_CycleIssues] = None
    ) -> int:
        if issues is None:
            issues = _CycleIssues()
        if self._is_paused() or self._is_stopped():
            return 0
        loaded = self._filters._load_lot_sample(saved)  # noqa: SLF001 — общий отбор
        lots = loaded.items
        # Коллекция и атрибуты проверяются до дедупликации и группировки.
        matched = self._filters._matched_lots(saved, lots)  # noqa: SLF001
        if self._is_paused() or self._is_stopped():
            return 0
        sample = sample_note(
            viewed=len(lots),
            unique=len(matched),
            page_cap_hit=loaded.page_cap_hit,
            max_pages=MAX_PAGES,
            per_page=PER_PAGE,
        )
        if not self._storage.is_filter_initialized(saved.id):
            self._storage.initialize_filter(
                saved.id,
                [(lot.marketplace, lot.external_id, lot.price_nano) for lot in matched],
            )
            return 0

        sent = 0
        for deal in self._find_unseen_deals(saved, matched):
            if self._is_paused() or self._is_stopped():
                break
            sender = self._sender
            if sender is None:
                logger.info("отправитель уведомлений не настроен; лоты не отправляются")
                break
            subject = deal.subject
            key = (subject.marketplace, subject.external_id, subject.price_nano)
            if self._storage.is_sent(*key):
                continue
            if self._storage.count_sent_since(int(self._now().timestamp()) - 3600) >= self._settings.max_per_hour:
                logger.info("лимит уведомлений в час достигнут; лишние GET-запросы не выполняются")
                break
            # Владение берётся ДО GET: ручной /check не сможет показать тот же
            # лот, пока автоцикл перепроверяет и отправляет его.
            claim_owner = object()
            if not self._storage.claim_deal(*key, owner=claim_owner):
                continue
            try:
                if self._is_paused() or self._is_stopped():
                    break
                try:
                    fresh = self._source.get_lot(subject.marketplace, subject.external_id)
                except SourceHTTPError as exc:
                    if exc.status == 404:
                        # Нормальный случай: лот исчез. Это не сетевой сбой и
                        # не повод писать в /status «ошибок нет» без контекста.
                        issues.disappeared += 1
                        logger.info("лот %s исчез (404); уведомление не отправлено", subject.external_id)
                    else:
                        issues.get_failures += 1
                        issues.source_failures += 1
                        issues.errors.append(f"GET {subject.external_id}: {exc}")
                        logger.info("GET-перепроверка %s не удалась: %s", subject.external_id, exc)
                    continue
                except SourceError as exc:
                    issues.get_failures += 1
                    issues.source_failures += 1
                    issues.errors.append(f"GET {subject.external_id}: {exc}")
                    logger.info("GET-перепроверка %s не удалась: %s", subject.external_id, exc)
                    continue
                except Exception as exc:
                    issues.get_failures += 1
                    issues.source_failures += 1
                    issues.errors.append(f"GET {subject.external_id}: {exc}")
                    logger.exception("неожиданная ошибка GET-перепроверки %s", subject.external_id)
                    continue

                # Пауза могла наступить во время сетевого GET.
                if self._is_paused() or self._is_stopped():
                    break
                if fresh.price_nano != subject.price_nano:
                    logger.info(
                        "лот %s не отправлен: цена изменилась %s -> %s",
                        subject.external_id,
                        subject.price_nano,
                        fresh.price_nano,
                    )
                    continue
                reply = self._format(deal, self._now())
                reply = Reply(
                    text=f"{reply.text}\n\n{sample}",
                    buttons=reply.buttons,
                )
                # Непосредственно перед send(): форматирование тоже делает
                # дополнительные запросы к источнику.
                if self._is_paused() or self._is_stopped():
                    break
                try:
                    delivered = sender.send(reply.text, reply.buttons)
                except Exception as exc:
                    issues.delivery_failures += 1
                    issues.errors.append(f"доставка {subject.external_id}: {exc}")
                    logger.exception("ошибка отправки уведомления %s", subject.external_id)
                    continue
                if not delivered:
                    issues.delivery_failures += 1
                    issues.errors.append(f"доставка {subject.external_id}: sender.send returned False")
                    logger.warning("Telegram не принял уведомление; лот не отмечен отправленным")
                    continue
                # Только после успешной отправки: sent_notifications и минимум
                # замеченной цены в seen_lots обновляются одной транзакцией.
                self._storage.mark_sent(
                    marketplace=subject.marketplace,
                    external_id=subject.external_id,
                    price_nano=subject.price_nano,
                    sent_at_epoch=int(self._now().timestamp()),
                    filter_id=saved.id,
                )
                sent += 1
            finally:
                self._storage.release_deal(*key, owner=claim_owner)
        return sent

    def _find_unseen_deals(self, saved: SavedFilter, matched: list):
        """Тот же отбор, что у ручного /check, включая защиту от чужих лотов."""
        return self._filters._deals_from_matched(saved, matched)  # noqa: SLF001

    def _check_scan_rules(self, issues: _CycleIssues) -> int:
        """Проверить сохранённые правила PORTALS и отправить новые находки.

        Первое появление правила только индексирует находки (как фильтры),
        дальше отправляются только новые (дедупликация seen/sent общая с
        NotificationService) и только в пределах часового лимита.
        """
        sent = 0
        try:
            rules = self._storage.list_scan_rules(enabled_only=True)
        except Exception as exc:  # noqa: BLE001 — правила не должны ронять цикл
            issues.errors.append(f"правила сканера: {exc}")
            issues.source_failures += 1
            logger.exception("не удалось прочитать правила сканера")
            return 0
        for rule in rules:
            if self._is_paused() or self._is_stopped():
                break
            try:
                result = self._scanner.run_scan(options_from_rule(rule))
            except SourceError as exc:
                issues.errors.append(f"сканер PORTALS (правило {rule.id}): {exc}")
                issues.source_failures += 1
                logger.exception("сбой скана PORTALS по правилу %s: %s", rule.id, exc)
                continue
            except Exception as exc:  # noqa: BLE001 — одно правило не роняет цикл
                issues.errors.append(f"сканер PORTALS (правило {rule.id}): {exc}")
                issues.source_failures += 1
                logger.exception("неожиданная ошибка скана PORTALS по правилу %s", rule.id)
                continue

            if self._is_paused() or self._is_stopped():
                break
            if not self._storage.is_scan_rule_initialized(rule.id):
                self._storage.initialize_scan_rule(
                    rule.id,
                    [
                        (hit.lot.marketplace, hit.lot.external_id, hit.lot.price_nano)
                        for hit in result.hits
                    ],
                )
                continue
            if self._sender is None:
                logger.info("отправитель уведомлений не настроен; находки PORTALS не отправляются")
                break

            for hit in result.hits:
                if self._is_paused() or self._is_stopped():
                    break
                lot = hit.lot
                key = (lot.marketplace, lot.external_id, lot.price_nano)
                if self._storage.is_sent(*key):
                    continue
                if not self._storage.is_new_lot(*key):
                    continue
                if (
                    self._storage.count_sent_since(int(self._now().timestamp()) - 3600)
                    >= self._settings.max_per_hour
                ):
                    logger.info("лимит уведомлений в час достигнут; находки PORTALS ждут следующего цикла")
                    break
                claim_owner = object()
                if not self._storage.claim_deal(*key, owner=claim_owner):
                    continue
                try:
                    if self._is_paused() or self._is_stopped():
                        break
                    try:
                        fresh = self._source.get_lot(lot.marketplace, lot.external_id)
                    except SourceHTTPError as exc:
                        if exc.status == 404:
                            issues.disappeared += 1
                            logger.info("находка %s исчезла (404); уведомление не отправлено", lot.external_id)
                        else:
                            issues.get_failures += 1
                            issues.source_failures += 1
                            issues.errors.append(f"GET {lot.external_id}: {exc}")
                        continue
                    except SourceError as exc:
                        issues.get_failures += 1
                        issues.source_failures += 1
                        issues.errors.append(f"GET {lot.external_id}: {exc}")
                        continue
                    except Exception as exc:  # noqa: BLE001
                        issues.get_failures += 1
                        issues.source_failures += 1
                        issues.errors.append(f"GET {lot.external_id}: {exc}")
                        logger.exception("неожиданная ошибка GET-перепроверки находки %s", lot.external_id)
                        continue
                    if self._is_paused() or self._is_stopped():
                        break
                    if fresh.price_nano != lot.price_nano or fresh.marketplace != lot.marketplace:
                        logger.info("находка %s не отправлена: лот изменился при перепроверке", lot.external_id)
                        continue
                    reply = format_scan_hit(hit)
                    if self._is_paused() or self._is_stopped():
                        break
                    try:
                        delivered = self._sender.send(reply.text, reply.buttons)
                    except Exception as exc:  # noqa: BLE001
                        issues.delivery_failures += 1
                        issues.errors.append(f"доставка {lot.external_id}: {exc}")
                        logger.exception("ошибка отправки находки PORTALS %s", lot.external_id)
                        continue
                    if not delivered:
                        issues.delivery_failures += 1
                        issues.errors.append(f"доставка {lot.external_id}: sender.send returned False")
                        continue
                    self._storage.mark_sent(
                        marketplace=lot.marketplace,
                        external_id=lot.external_id,
                        price_nano=lot.price_nano,
                        sent_at_epoch=int(self._now().timestamp()),
                    )
                    sent += 1
                finally:
                    self._storage.release_deal(*key, owner=claim_owner)
        return sent

    def _format(self, deal, now: datetime) -> Reply:
        lot = deal.subject
        try:
            collections = self._source.list_collections()
            floor = next((c.floor_nano for c in collections if c.name.casefold() == lot.collection.casefold()), None)
        except SourceError as exc:
            logger.warning("floor недоступен: %s", exc)
            floor = None
        floor_text = f"{format_ton(floor)} TON" if floor is not None else "неизвестен"
        bid_text = "заявки недоступны"
        try:
            order = self._source.get_best_buy_order(
                lot.collection,
                lot.model.name if lot.model else None,
                lot.backdrop.name if lot.backdrop else None,
                lot.symbol.name if lot.symbol else None,
                depth=1,
            )
            top = order.top
            if top is None:
                if order.levels:
                    bid_text = (
                        f"есть уровни заявок ({len(order.levels)}), но top не пришёл; "
                        "лучшую заявку не определяем"
                    )
                else:
                    bid_text = "нет"
            else:
                if not any((top.model, top.backdrop, top.symbol)):
                    scope = "на всю коллекцию"
                    attrs = ""
                else:
                    # Один критерий с /deal: частично неизвестные атрибуты
                    # не превращаются в уверенное «на этот подарок».
                    from bot.services.deal_service import order_match_label

                    scope = order_match_label(top, lot)
                    top_attrs = {
                        "модель": top.model,
                        "фон": top.backdrop,
                        "символ": top.symbol,
                    }
                    attrs = "; " + ", ".join(
                        f"{name}={value or '—'}" for name, value in top_attrs.items()
                    )
                bid_text = f"{format_ton(top.price_nano)} TON ({scope}{attrs})"
        except SourceError as exc:
            logger.warning("заявка недоступна: %s", exc)
        msk = now.astimezone(MSK).strftime("%Y-%m-%d %H:%M:%S")
        text = (
            "🔔 Лот ниже похожего предложения\n"
            f"Подарок: {lot.collection} #{lot.number if lot.number is not None else '—'}\n"
            f"Модель: {lot.model.name if lot.model else 'неизвестна'}\n"
            f"Фон: {lot.backdrop.name if lot.backdrop else '—'}\n"
            f"Маркет: {lot.marketplace}\n"
            f"Время обнаружения (МСК): {msk}\n"
            f"Цена: {format_ton(lot.price_nano)} TON\n"
            f"Следующий похожий: {format_ton(deal.next_lot.price_nano)} TON\n"
            f"Разница: {deal.difference_text}%\n"
            f"Floor коллекции: {floor_text}\n"
            f"Лучшая заявка на покупку: {bid_text}\n"
            f"⚠️ {DISCLAIMER}"
        )
        from bot.services.links import lot_button
        button = lot_button(lot)
        return Reply(text=text, buttons=(button,) if button else ())

    def _warn_on_long_failure(self) -> None:
        if self._sender is None or self._is_paused() or self._is_stopped():
            return
        if self._consecutive_failures >= SOURCE_FAILURE_THRESHOLD and not self._failure_warning_sent:
            # Предупреждение — тоже send(): пауза должна остановить его
            # непосредственно перед вызовом, а не только в начале цикла.
            if self._is_paused() or self._is_stopped():
                return
            try:
                delivered = self._sender.send(
                    f"⚠️ Thermos не отвечает {SOURCE_FAILURE_THRESHOLD} цикла подряд. "
                    f"Последняя ошибка: {self._last_error}", ()
                )
            except Exception as exc:
                self._last_error = f"доставка предупреждения: {exc}"
                return
            if delivered:
                self._failure_warning_sent = True
            else:
                self._last_error = "доставка предупреждения: sender.send вернул False"

    def pause(self) -> str:
        with self._state_lock:
            self._paused = True
        return "Автоматическая проверка поставлена на паузу."

    def resume(self) -> str:
        with self._state_lock:
            self._paused = False
        return "Автоматическая проверка возобновлена."

    def status_snapshot(self) -> "NotificationStatus":
        """Состояние уведомлений как данные (для /status и Mini App)."""
        last = (
            self._last_success.astimezone(MSK).strftime("%Y-%m-%d %H:%M:%S МСК")
            if self._last_success
            else None
        )
        sent = self._storage.count_sent_since(int(self._now().timestamp()) - 3600)
        return NotificationStatus(
            paused=self._is_paused(),
            last_success_msk=last,
            last_error=self._last_error,
            get_failures=self._last_get_failures,
            disappeared=self._last_disappeared,
            delivery_failures=self._last_delivery_failures,
            sent_last_hour=sent,
            max_per_hour=self._settings.max_per_hour,
        )

    def manual_check(self) -> "CheckResult":
        """Ручной /check через ТОТ ЖЕ лок цикла, что и автоуведомления.

        Пока идёт автоцикл, ждём его до CYCLE_WAIT_SECONDS; если не дождались —
        CheckBusyError (веб-слой отвечает 429). Временные владения лотами
        (claims) возвращает сам CheckResult после доставки ответа, поэтому
        автоцикл не отправит тот же лот параллельно.
        """
        if not self._cycle_lock.acquire(timeout=CYCLE_WAIT_SECONDS):
            raise CheckBusyError("автоматическая проверка занята, попробуйте через минуту")
        try:
            if self._is_stopped():
                raise CheckBusyError("бот останавливается, проверка недоступна")
            return self._filters.check_filters_for_delivery("")
        finally:
            self._cycle_lock.release()

    def status(self) -> str:
        snap = self.status_snapshot()
        last = snap.last_success_msk or "ещё не было"
        return (
            "Состояние уведомлений:\n"
            f"Пауза: {'да' if snap.paused else 'нет'}\n"
            f"Последняя удачная проверка: {last}\n"
            f"Последняя ошибка: {snap.last_error or 'нет'}\n"
            f"GET-перепроверки в последнем цикле: сбоев {snap.get_failures}, "
            f"исчезнувших лотов (404) — {snap.disappeared}\n"
            f"Ошибок доставки: {snap.delivery_failures}\n"
            f"Отправлено за последний час: {snap.sent_last_hour} из {snap.max_per_hour}"
        )

    def test_reply(self) -> Reply:
        text = (
            "ТЕСТОВОЕ уведомление — данные условные\n"
            "ТЕСТ — данные условные\n"
            "Подарок: Xmas Stocking\nМодель: неизвестна\nФон: не указан\nМаркет: MRKT\n"
            f"Время обнаружения (МСК): {self._now().astimezone(MSK).strftime('%Y-%m-%d %H:%M:%S')}\n"
            "Цена: 7.65 TON\nСледующий похожий: 8.5 TON\nРазница: 10%\n"
            "Floor коллекции: 8 TON\nЛучшая заявка на покупку: 7.9 TON (на всю коллекцию)\n"
            f"⚠️ {DISCLAIMER}"
        )
        return Reply(text=text)
