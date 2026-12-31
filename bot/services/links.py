"""Построитель ссылок и Inline-кнопок для лотов (задача 6 плана).

Чистая логика без aiogram и без сети: здесь только простые данные и
чистые функции. Telegram-слой (bot/telegram) сам превращает ``Button``
в ``InlineKeyboardButton``.

Простые данные:
- ``Button`` — текст кнопки + URL;
- ``Reply`` — готовый ответ службы: текст + список кнопок (пустой, если
  кнопок нет).

Правила выбора кнопки для одного лота (``lot_button``):

1. Если формат конкретной площадки ПОДТВЕРЖДЁН и ссылка по лоту строится
   и валидна — кнопка «Открыть лот» (см. реестр
   ``MARKETPLACE_URL_BUILDERS``).
2. Иначе, если формат открытой страницы подарка в Telegram ПОДТВЕРЖДЁН
   (``https://t.me/nft/<slug>-<number>``) и у лота есть collection + number
   (и slug строится только из латиницы) — кнопка «Посмотреть подарок».
3. Иначе кнопки НЕТ: ничего не выдумываем.

Важно (правила задачи 6):
- Поле Thermos ``address`` — это адрес NFT в блокчейне, а НЕ ссылка на
  маркет. Он здесь НЕ используется для построения ссылок.
- Реферальных меток нет и не будет: ни ``?ref=``, ни ``startapp=ref_``.
  Mini-apps площадок (MRKT, TONNEL, PORTALS, THERMOS) как раз открываются
  такими ``startapp``-ссылками, поэтому публичной ссылки на лот у них нет.
- Подтверждённые форматы и источники — в ``docs/LINKS.md``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Iterable, Optional
from urllib.parse import quote, urlsplit

from bot.sources.models import Lot

# -- Простые данные ---------------------------------------------------------------


@dataclass(frozen=True)
class Button:
    """Одна Inline-кнопка как простые данные: текст + URL."""

    text: str
    url: str


@dataclass(frozen=True)
class Reply:
    """Готовый ответ служб: текст сообщения и кнопки под ним (может быть пусто).

    ``on_delivered`` вызывается только после ФАКТИЧЕСКОЙ доставки ответа
    в Telegram. Например, им отмечаются просмотренными показанные лоты.
    При ошибке отправки callback не выполняется.
    """

    text: str
    buttons: tuple[Button, ...] = ()
    on_delivered: Optional[Callable[[], None]] = None
    on_finished: Optional[Callable[[], None]] = None
    # HTTPS-адрес Mini App для кнопки WebApp (задаёт MessageRouter только владельцу).
    web_app_url: Optional[str] = None

    def deliver(self) -> None:
        """Подтвердить доставку и выполнить последующее действие, если оно есть."""
        if self.on_delivered is not None:
            self.on_delivered()

    def finish(self) -> None:
        """Завершить попытку доставки и отпустить временные ресурсы."""
        if self.on_finished is not None:
            self.on_finished()


# -- Валидация URL ----------------------------------------------------------------


def is_valid_url(url: object) -> bool:
    """Валидна ли ссылка: только https://, без пробелов и управляющих символов.

    Нужна, чтобы в Telegram не отправить битую или небезопасную ссылку.
    """
    if not isinstance(url, str) or not url:
        return False
    if not url.startswith("https://"):
        return False
    for char in url:
        code = ord(char)
        if char.isspace() or code < 0x20 or code == 0x7F:
            return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.netloc)


# -- Открытая страница подарка в Telegram (t.me/nft) ------------------------------
# Формат ПОДТВЕРЖДЁН: официальный API Telegram (core.telegram.org/api/links,
# ``t.me/nft/<slug>`` — идентификатор подарка) и блог Telegram (24.01.2025,
# «every collectible gift has a unique link in the format of t.me/nft»),
# а также реальные страницы t.me/nft (DurovsCap-3046, PlushPepe-1,
# PoolFloat-65739). Подробности и источники — в docs/LINKS.md.

TELEGRAM_NFT_BASE = "https://t.me/nft/"

# Знаки, которые в slug убираются: пробелы, апострофы, дефисы.
# Подтверждено для пробела и апострофа («Pool Float» -> PoolFloat,
# «Durov's Cap» -> DurovsCap). Удаление дефиса — по аналогии с Fragment
# («B-Day Candle» -> bdaycandle); для t.me/nft это НЕ проверено отдельно
# (см. docs/LINKS.md, примечание про дефисы).
_SLUG_SEPARATORS = re.compile(r"[\s'’`´\-‐‑–—]+")

# В slug разрешены ТОЛЬКО латинские буквы и цифры: реальные ссылки t.me/nft
# используют латиницу (DurovsCap, PlushPepe, PoolFloat). Если в названии
# коллекции остались другие символы (кириллица, эмодзи и т.п.), формат не
# подтверждён — slug не строим, а не «подчищаем» название насильно.
_SLUG_ALLOWED = re.compile(r"^[A-Za-z0-9]+$")


def collection_slug(collection: str) -> Optional[str]:
    """Собрать slug для t.me/nft из названия коллекции, или None.

    Пробелы и апострофы убираются, регистр букв сохраняется (названия
    подарков уже в PascalCase). Результат должен состоять только из
    латинских букв и цифр, иначе формат не подтверждён -> None.
    """
    if not collection:
        return None
    slug = _SLUG_SEPARATORS.sub("", collection)
    if not slug or not _SLUG_ALLOWED.match(slug):
        return None
    return slug


def telegram_gift_url(collection: str, number: Optional[int]) -> Optional[str]:
    """Ссылка на открытую страницу подарка в Telegram, или None.

    Нужны и название коллекции, и номер подарка. Ссылка строится только
    если slug подтвердился и весь URL прошёл валидацию. Номер должен быть
    настоящим целым числом больше нуля: bool (True/False — подвид int),
    ноль и отрицательные номера ссылкой не становятся.
    """
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        return None
    slug = collection_slug(collection)
    if slug is None:
        return None
    # slug уже состоит только из [A-Za-z0-9], quote оставляет его как есть —
    # это страховка «безопасного кодирования» пути.
    url = f"{TELEGRAM_NFT_BASE}{quote(slug, safe='')}-{number}"
    return url if is_valid_url(url) else None


# -- Ссылки на лоты площадок (реестр подтверждённых форматов) ---------------------
# Ключ — код маркета (MRKT, TONNEL, GETGEMS, PORTALS, THERMOS,
# THERMOS_ONCHAIN), значение — функция, которая по лоту строит ПУБЛИЧНУЮ
# ссылку на лот или None.
#
# Реестр ПУСТОЙ намеренно: по открытым источникам ни у одного из шести
# маркетов нет официально подтверждённого формата публичной ссылки на лот,
# который можно построить из полей лота (marketplace/external_id/collection/
# number). MRKT, TONNEL, PORTALS и THERMOS — только Telegram mini-apps со
# startapp-ссылками (реферальные метки, они запрещены); GETGEMS и
# THERMOS_ONCHAIN keyed by адрес NFT в блокчейне, а поле ``address`` — не
# ссылка на маркет и по правилам задачи не используется. Подробности — в
# docs/LINKS.md. Когда формат подтвердится, туда добавляется builder.
MARKETPLACE_URL_BUILDERS: dict[str, Callable[[Lot], Optional[str]]] = {}


def marketplace_lot_url(lot: Lot) -> Optional[str]:
    """Публичная ссылка на лот маркета, если формат подтверждён, иначе None."""
    builder = MARKETPLACE_URL_BUILDERS.get(lot.marketplace.strip().upper())
    if builder is None:
        return None
    try:
        return builder(lot)
    except Exception:  # noqa: BLE001 — битый builder не должен ронять бота
        return None


# -- Кнопки -----------------------------------------------------------------------

# Self-imposed ограничение длины подписи кнопки. Telegram не задаёт жёсткого
# лимита на текст URL-кнопки, но длинные подписи переносятся непредсказуемо,
# поэтому держим коротко.
BUTTON_TEXT_MAX = 64

# Self-imposed ограничение общего числа кнопок под одним сообщением. Официальный
# Bot API не публикует жёсткий лимит числа кнопок, поэтому держим заведомо
# маленькое число (одна кнопка на строку), чтобы гарантированно не выходить за
# любые разумные пределы Telegram. Подробности — в docs/LINKS.md.
MAX_BUTTONS_PER_MESSAGE = 10


def _lot_label(lot: Lot) -> str:
    """Короткая подпись лота: коллекция и, если есть, номер."""
    label = lot.collection
    if lot.number is not None:
        label += f" #{lot.number}"
    return label


def _button_text(verb: str, lot: Lot) -> str:
    """Подпись кнопки «<глагол>: коллекция #номер», не длиннее лимита."""
    text = f"{verb}: {_lot_label(lot)}"
    if len(text) <= BUTTON_TEXT_MAX:
        return text
    return text[: BUTTON_TEXT_MAX - 1].rstrip() + "…"


def lot_button(lot: Lot) -> Optional[Button]:
    """Кнопка для одного лота, или None, если ссылку построить нельзя.

    Порядок: подтверждённый формат маркета («Открыть лот») -> открытая
    страница подарка в Telegram («Посмотреть подарок») -> ничего.
    """
    market_url = marketplace_lot_url(lot)
    if market_url is not None and is_valid_url(market_url):
        return Button(text=_button_text("Открыть лот", lot), url=market_url)

    telegram_url = telegram_gift_url(lot.collection, lot.number)
    if telegram_url is not None:
        return Button(text=_button_text("Посмотреть подарок", lot), url=telegram_url)

    return None


def buttons_for_lots(
    lots: Iterable[Lot], *, max_buttons: int = MAX_BUTTONS_PER_MESSAGE
) -> list[Button]:
    """Кнопки для списка лотов (не больше max_buttons, лоты без ссылки пропускаются)."""
    buttons: list[Button] = []
    for lot in lots:
        if len(buttons) >= max_buttons:
            break
        button = lot_button(lot)
        if button is not None:
            buttons.append(button)
    return buttons
