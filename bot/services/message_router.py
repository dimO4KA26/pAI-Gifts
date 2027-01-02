"""Маршрутизация сообщений: что ответить на входящий текст (без Telegram).

Принимает от Telegram-слоя «сырые» простые данные — текст сообщения и ID его
автора — и возвращает ГОТОВЫЙ ответ: текст и, для /search и /deal, кнопки
под ним (``Reply``, задача 6). Здесь живёт решение о доступе
(владелец/чужой/режим настройки) и выбор команды; сама обработка /search и
/models — в GiftService, фильтров (/add, /filters, /delete, /check) —
в FilterService. Каждое исходящее сообщение проходит через
ограничение длины Telegram (4096 символов).
"""

from __future__ import annotations

from typing import Optional

from bot.services.access import AccessDecision, AccessPolicy
from bot.services.filter_service import FilterService
from bot.services.formatting import TELEGRAM_MAX_LENGTH, truncate_for_telegram
from bot.services.gift_service import GiftService
from bot.services.links import Reply, is_valid_url
from bot.services.notification_service import NotificationService
from bot.services.sales_service import SalesService
from bot.services.texts import (
    DENIAL_TEXT,
    FILTERS_UNAVAILABLE_TEXT,
    MINI_APP_DISABLED_TEXT,
    MINI_APP_OPEN_TEXT,
    MONOCHROME_UNAVAILABLE_TEXT,
    MONOCHROME_USAGE_TEXT,
    NOTIFICATIONS_UNAVAILABLE_TEXT,
    NOTIFICATIONS_STATUS_UNAVAILABLE_TEXT,
    HELP_TEXT,
    SCAN_UNAVAILABLE_TEXT,
    SETUP_HINT_TEXT,
    SETUP_START_TEXT,
    START_TEXT,
    UNKNOWN_COMMAND_TEXT,
    UNKNOWN_MESSAGE_TEXT,
)


def split_command(text: Optional[str]) -> tuple[Optional[str], str]:
    """Разделить текст на (имя команды, аргументы).

    «/search abc» -> ("search", "abc");
    «/search@MyBot abc» -> ("search", "abc") — форма с @username бота;
    не команда (обычный текст) -> (None, текст как есть).
    Регистр команды не важен.
    """
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return None, stripped
    head, _, tail = stripped.partition(" ")
    command = head[1:].split("@", 1)[0].strip().casefold()
    return (command or None), tail.strip()


class MessageRouter:
    """Решает, что ответить. Telegram-слой только передаёт и отправляет."""

    def __init__(
        self,
        access: AccessPolicy,
        gift_service: GiftService,
        filter_service: Optional[FilterService] = None,
        notification_service: Optional[NotificationService] = None,
        mini_app_url: Optional[str] = None,
        scanner_service=None,
        monochrome_syncer=None,
        sales_service: Optional[SalesService] = None,
        news_service=None,
    ) -> None:
        self._access = access
        # Адрес Mini App: принимается только https:// (проверка здесь и в main.py).
        # Кнопка показывается только владельцу — см. ветку ALLOWED ниже.
        self._mini_app_url = (
            mini_app_url
            if mini_app_url is not None and mini_app_url.startswith("https://") and is_valid_url(mini_app_url)
            else None
        )
        self._gift = gift_service
        # Необязателен ради обратной совместимости: без него команды
        # фильтров отвечают честным «недоступны», остальные работают как раньше.
        self._filters = filter_service
        self._notifications = notification_service
        # Необязателен ради обратной совместимости: без него /scan отвечает
        # честным «недоступен», остальные команды работают как раньше.
        self._scanner = scanner_service
        # Необязателен: без него /monochrome отвечает «недоступен».
        self._monochrome = monochrome_syncer
        self._sales = sales_service
        self._news = news_service

    def handle_message(self, text: Optional[str], user_id: int) -> str:
        """Готовый текст ответа на сообщение (обратная совместимость).

        Кнопки под ответом — в ``handle_message_reply``.
        """
        reply = self.handle_message_reply(text, user_id)
        # Текст-only API не доставляет сообщение в Telegram, поэтому любые
        # временные владения /check необходимо сразу освободить.
        finish = getattr(reply, "finish", None)
        if callable(finish):
            finish()
        return reply.text

    def handle_message_reply(self, text: Optional[str], user_id: int) -> Reply:
        """Готовый ответ на сообщение: текст + кнопки (задача 6).

        Никогда не бросает исключений наружу. Правила доступа (задача 4):
        чужому — краткий отказ без данных; в режиме настройки — только
        /start с числовым ID и инструкцией, остальные команды закрыты.
        """
        decision = self._access.decide(user_id)
        if decision is AccessDecision.DENIED:
            return Reply(text=DENIAL_TEXT)
        if decision is AccessDecision.SETUP_MODE:
            command, _ = split_command(text)
            if command == "start":
                return Reply(text=SETUP_START_TEXT.format(user_id=user_id))
            return Reply(text=SETUP_HINT_TEXT)

        command, args = split_command(text)
        if command is None:
            return Reply(text=UNKNOWN_MESSAGE_TEXT)
        if command == "start":
            return Reply(
                text=truncate_for_telegram(START_TEXT),
                web_app_url=self._mini_app_url,
            )
        if command == "app":
            if self._mini_app_url is None:
                return Reply(text=truncate_for_telegram(MINI_APP_DISABLED_TEXT))
            return Reply(text=MINI_APP_OPEN_TEXT, web_app_url=self._mini_app_url)
        if command == "help":
            return Reply(text=truncate_for_telegram(HELP_TEXT))
        if command == "search":
            return self._with_buttons(self._gift.search_reply(args))
        if command == "deal":
            return self._with_buttons(self._gift.deal_reply(args))
        if command == "models":
            return Reply(text=truncate_for_telegram(self._gift.models(args)))
        if command == "sales":
            text = (self._sales.history(args) if self._sales is not None
                    else "История on-chain не настроена; чистый результат неизвестен.")
            return Reply(text=truncate_for_telegram(text))
        if command == "news":
            if self._news is None:
                return Reply(text="Радар новостей недоступен: локальное хранилище не настроено.")
            paused = self._notifications._is_paused() if self._notifications is not None else False
            return self._news.reply(paused=paused)
        if command == "scan":
            if self._scanner is None:
                return Reply(text=truncate_for_telegram(SCAN_UNAVAILABLE_TEXT))
            return self._with_buttons(self._scanner.scan_reply(args))
        if command == "monochrome":
            if self._monochrome is None:
                return Reply(text=truncate_for_telegram(MONOCHROME_UNAVAILABLE_TEXT))
            return Reply(text=truncate_for_telegram(self._monochrome_reply(args)))
        if command in ("pause", "resume", "status", "test"):
            if self._notifications is None:
                unavailable = (
                    NOTIFICATIONS_STATUS_UNAVAILABLE_TEXT
                    if command == "status"
                    else NOTIFICATIONS_UNAVAILABLE_TEXT
                )
                if command == "status" and self._news is not None:
                    unavailable += "\n" + self._news.status_text()
                return Reply(text=truncate_for_telegram(unavailable))
            if command == "pause":
                return Reply(text=truncate_for_telegram(self._notifications.pause()))
            if command == "resume":
                return Reply(text=truncate_for_telegram(self._notifications.resume()))
            if command == "status":
                return Reply(text=truncate_for_telegram(self._notifications.status()))
            reply = self._notifications.test_reply()
            return Reply(text=truncate_for_telegram(reply.text), buttons=reply.buttons)
        if command in ("add", "filters", "delete", "check"):
            if self._filters is None:
                return Reply(text=truncate_for_telegram(FILTERS_UNAVAILABLE_TEXT))
            if command == "add":
                text = self._filters.add_filter(args)
            elif command == "filters":
                text = self._filters.list_filters()
            elif command == "delete":
                text = self._filters.delete_filter(args)
            else:  # check
                check_for_delivery = getattr(
                    self._filters, "check_filters_for_delivery", self._filters.check_filters
                )
                result = check_for_delivery(args)
                raw_text = result.text if hasattr(result, "text") else str(result)
                text = truncate_for_telegram(raw_text)
                # Фиксируем только полные строки, которые действительно
                # остались после обрезки. Callback выполнится в handlers.py
                # только после успешной отправки сообщения.
                included = (
                    result.included_deals(text)
                    if hasattr(result, "included_deals")
                    else ()
                )
                on_delivered = None
                if getattr(result, "deals", ()):
                    on_delivered = lambda: self._filters.commit_deals(included)
                on_finished = (
                    result.release_claims
                    if hasattr(result, "release_claims")
                    else None
                )
                return Reply(
                    text=text,
                    on_delivered=on_delivered,
                    on_finished=on_finished,
                )
            return Reply(text=truncate_for_telegram(text))
        return Reply(text=UNKNOWN_COMMAND_TEXT)

    def _monochrome_reply(self, args: str) -> str:
        """Ответ на /monochrome: догрузка каталога @gifts_monochrome.

        Жёсткий лимит страниц — в самой команде (TELEGRAM_COMMAND_MAX_PAGES),
        а не только в настройках: случайный обход истории канала недопустим.
        """
        from bot.services.monochrome_catalog import TELEGRAM_COMMAND_MAX_PAGES

        raw = (args or "").strip()
        pages = TELEGRAM_COMMAND_MAX_PAGES
        if raw:
            if not (raw.isascii() and raw.isdigit()):
                return MONOCHROME_USAGE_TEXT
            pages = int(raw)
            if not 1 <= pages <= TELEGRAM_COMMAND_MAX_PAGES:
                return (
                    f"За один раз можно догрузить от 1 до "
                    f"{TELEGRAM_COMMAND_MAX_PAGES} страниц. {MONOCHROME_USAGE_TEXT}"
                )
        try:
            syncer = self._monochrome
            assert syncer is not None
            summary = syncer.sync(pages)
        except Exception as error:  # noqa: BLE001 — наружу не уходит traceback
            return (
                "Не удалось догрузить канал @gifts_monochrome: "
                f"{type(error).__name__}. Проверьте интернет и попробуйте ещё раз."
            )
        added = f"новых пар: {summary.combos_added}"
        updated = f", обновлено: {summary.combos_updated}"
        last = (
            f", последний пост: {summary.oldest_post_id}"
            if summary.oldest_post_id is not None
            else ""
        )
        return (
            "Каталог @gifts_monochrome догружен: "
            f"страниц {summary.pages}, постов {summary.posts_seen}, "
            f"{added}{updated}{last}. "
            "Цены канала (GRAM) не сохранялись: цены и floor берутся из Thermos."
        )

    @staticmethod
    def _with_buttons(service_reply: Reply) -> Reply:
        """Прикрепить кнопки, только если текст реально не обрезался.

        Если исходный текст длиннее лимита Telegram, его приходится
        обрезать — тогда кнопок нет: иначе могли бы остаться кнопки
        к лотам, которых в обрезанном тексте уже нет. Текст ровно
        в лимит (4096 символов) без обрезки кнопок не теряет.
        Уже обрезанный службами текст опознаётся по служебной пометке
        обрезки: форматтеры /search и /deal возвращают ровно 4096
        символов с этой пометкой, и такие кнопки тоже убираем.
        """
        original_text = service_reply.text
        text = truncate_for_telegram(original_text)
        was_truncated = len(original_text) > TELEGRAM_MAX_LENGTH or (
            "… (ответ обрезан под лимит Telegram)" in original_text
        )
        if was_truncated:
            return Reply(
                text=text,
                on_delivered=service_reply.on_delivered,
                on_finished=getattr(service_reply, "on_finished", None),
            )
        return Reply(
            text=text,
            buttons=service_reply.buttons,
            on_delivered=service_reply.on_delivered,
            on_finished=getattr(service_reply, "on_finished", None),
        )
