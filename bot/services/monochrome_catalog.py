"""Каталог монохром-комбинаций из открытого канала @gifts_monochrome.

Здесь три части, все без Telegram и без личного аккаунта:

— разбор открытого HTML-превью канала ``https://t.me/s/gifts_monochrome``:
  из поста берётся пара (коллекция, модель, фон) из ссылки ``t.me/nft/...``
  и строк ``Model:`` / ``Backdrop:`` (символ необязателен и в каталог не
  кладётся — ключ пары состоит из трёх полей);
— загрузка страниц строго с проверенного адреса: только HTTPS, точный хост
  ``t.me``, путь ``/s/gifts_monochrome`` (редиректы проверяются тем же
  правилом), таймаут, лимит размера ответа, пауза между страницами и потолок
  числа страниц за один запуск;
— ``MonochromeSyncer``: обход страниц с курсором в SQLite, догрузка новых
  постов без повторного обхода всей истории.

Цены из канала НЕ сохраняются и НЕ пересчитываются: в канале они часто в
GRAM, а настоящие цены и floor берутся из Thermos. Модуль про деньги ничего
не знает и не считает.

Обновление базы — только явным запуском (``python -m bot.scripts.sync_monochrome``
или команда бота ``/monochrome``): при старте бота обхода канала нет, чтобы
запуск оставался быстрым и не расходовал память.
"""

from __future__ import annotations

import html as html_module
import logging
import re
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol
from urllib.parse import parse_qsl, urlsplit

from bot.storage.database import (
    DEFAULT_DB_PATH,
    MonochromeCombo,
    MonochromeSyncState,
    normalize_monochrome_key,
)

logger = logging.getLogger(__name__)

# Открытое превью канала: публичный HTML без авторизации и без личного аккаунта.
CHANNEL_URL = "https://t.me/s/gifts_monochrome"
CHANNEL_HOST = "t.me"
CHANNEL_PATH = "/s/gifts_monochrome"
SOURCE_CHANNEL = "@gifts_monochrome"

# Пределы одного запуска: честная защита от случайного обхода всей истории
# канала (десятки тысяч постов) и от долгого висения на одном запуске.
DEFAULT_MAX_PAGES = 20
DEFAULT_PAGE_DELAY_SECONDS = 0.75
DEFAULT_TIMEOUT_SECONDS = 15.0
MAX_PAGE_BYTES = 2 * 1024 * 1024
USER_AGENT = "pai-gifts/0.1 (+https://github.com/dimO4KA26/pAI-Gifts)"

# Команда бота: жёсткий потолок страниц на один вызов (без обхода истории).
TELEGRAM_COMMAND_MAX_PAGES = 3

# Строки поста, из которых берётся пара. Префикс ** (жирный текст Telegram)
# и двоеточие в любом регистре; значение — до перевода строки.
_FIELD_PATTERNS = {
    "model": re.compile(
        r"(?im)^\s*\*{0,2}\s*model\s*:?\s*\*{0,2}\s*(?P<value>[^\n<]+?)\s*\*{0,2}\s*$"
    ),
    "backdrop": re.compile(
        r"(?im)^\s*\*{0,2}\s*backdrop\s*:?\s*\*{0,2}\s*(?P<value>[^\n<]+?)\s*\*{0,2}\s*$"
    ),
}
# Запасной разбор: то же поле, но без требования «строка начинается с Model».
_FIELD_LOOSE_PATTERNS = {
    "model": re.compile(r"(?im)\bmodel\s*:\s*\*{0,2}\s*(?P<value>[^\n<]{1,80})"),
    "backdrop": re.compile(r"(?im)\bbackdrop\s*:\s*\*{0,2}\s*(?P<value>[^\n<]{1,80})"),
}
# Ссылка на подарок в Telegram: коллекция и номер.
_NFT_LINK = re.compile(
    r"https?://t\.me/nft/(?P<slug>[A-Za-z0-9_]+?)-(?P<number>\d+)(?![\w-])"
)
# Та же ссылка вместе с текстом якоря: «Khabib’s Papakha #8773». Текст якоря —
# настоящее отображаемое название коллекции; slug («KhabibsPapakha») для
# сравнения с Thermos не годится (нет пробелов и апострофа).
_NFT_LINK_WITH_TITLE = re.compile(
    r"<a\b[^>]*href=[\"']https?://t\.me/nft/(?P<slug>[A-Za-z0-9_]+?)-(?P<number>\d+)(?![\w-])[^\"']*[\"'][^>]*>(?P<title>[^<]{1,160})</a>",
    re.IGNORECASE,
)
# Пагинация открытого превью на живой странице задана относительными ссылками:
# <link rel="prev" href="/s/gifts_monochrome?before=<id>"> и кнопка
# js-messages_more с data-before="<id>". rel="canonical" указывает вперёд
# и как «следующая страница» не используется.
_HTML_TAG = re.compile(r"<[^>]+>", re.DOTALL)
_POST_ID = re.compile(r"t\.me/gifts_monochrome/(?P<id>\d+)")
_POST_ID_ATTR = re.compile(r'data-post="gifts_monochrome/(?P<id>\d+)"')
_MESSAGE_TEXT_CLASS = re.compile(
    r'class="[^"]*tgme_widget_message_text[^"]*"', re.IGNORECASE
)
_TAG = re.compile(r"<[^>]+>")


# -- Нормализация ключей -------------------------------------------------------------


def normalize_display_name(value: Optional[str]) -> Optional[str]:
    """Отображаемое название: типографские апострофы -> ', пробелы сжаты."""
    if value is None:
        return None
    text = str(value).replace("’", "'").replace("‘", "'")
    text = " ".join(text.split())
    return text or None


# -- Разбор одного поста ---------------------------------------------------------------


@dataclass(frozen=True)
class ParsedPost:
    """Один пост канала: id и одна-единственная пара (если она разобрана)."""

    post_id: Optional[int]
    combo: Optional[tuple[str, Optional[str], Optional[str]]] = None


@dataclass(frozen=True)
class ParsedPage:
    """Разобранная страница канала."""

    posts: tuple[ParsedPost, ...] = ()
    post_ids: tuple[int, ...] = ()
    next_before: Optional[int] = None
    combos: tuple[tuple[str, Optional[str], Optional[str]], ...] = field(
        default_factory=tuple
    )


def _strip_tags(fragment: str) -> str:
    """Убрать HTML-теги и раскрыть сущности; переводы строк сохраняются."""
    text = _TAG.sub("\n", fragment)
    return html_module.unescape(text)


def _clean_field_value(value: str) -> Optional[str]:
    cleaned = normalize_display_name(value)
    if cleaned is None:
        return None
    # Остатки разметки и мусор: жирность, подчёркивание, ссылки.
    cleaned = cleaned.strip(" *_# \t")
    cleaned = " ".join(cleaned.split())
    if not cleaned or len(cleaned) > 120:
        return None
    return cleaned


def _collection_from_title(title: Optional[str]) -> Optional[str]:
    """Название коллекции из текста якоря «<Название> #<номер>»."""
    if not title:
        return None
    text = html_module.unescape(title)
    text = re.sub(r"#\s*\d+\s*$", "", text.strip())
    return normalize_display_name(text)


def _collection_from_slug(slug: str) -> Optional[str]:
    """Запасной вариант без текста якоря: CamelCase-slug -> слова.

    Точность не гарантирована (KhabibsPapakha -> «Khabibs Papakha»), поэтому
    это только запасной путь; основной — текст якоря ссылки.
    """
    words = re.findall(r"[A-Z]+(?=[A-Z][a-z])|[A-Z][a-z0-9]*|[a-z0-9]+", slug)
    return normalize_display_name(" ".join(words)) if words else None


def _extract_nft_link(text: str) -> Optional[tuple[str, int]]:
    """Первая ссылка t.me/nft/<slug>-<number>: (название коллекции, номер).

    Название берётся из текста якоря, если он есть; иначе — из slug.
    """
    titled = _NFT_LINK_WITH_TITLE.search(text)
    if titled is not None:
        collection = _collection_from_title(titled.group("title"))
        if collection:
            return collection, int(titled.group("number"))
    match = _NFT_LINK.search(text)
    if match is None:
        return None
    slug = match.group("slug")
    if not slug:
        return None
    collection = _collection_from_slug(slug) or slug
    return collection, int(match.group("number"))


def _parse_field(text: str, name: str) -> Optional[str]:
    match = _FIELD_PATTERNS[name].search(text)
    if match is None:
        match = _FIELD_LOOSE_PATTERNS[name].search(text)
    if match is None:
        return None
    return _clean_field_value(match.group("value"))


def _post_id_from(fragment: str) -> Optional[int]:
    match = _POST_ID_ATTR.search(fragment) or _POST_ID.search(fragment)
    return int(match.group("id")) if match is not None else None


def parse_post(fragment: str) -> ParsedPost:
    """Разобрать один пост (фрагмент HTML или уже извлечённый текст).

    Ищем ссылку ``t.me/nft/...`` (коллекция + номер) и строки
    ``Model:``/``Backdrop:``. Пост без ссылки или без модели/фона не даёт
    пары — это нормально, а не ошибка. Битый HTML не роняет разбор.
    """
    if not fragment:
        return ParsedPost(post_id=None, combo=None)
    text = _strip_tags(fragment)

    post_id = _post_id_from(fragment)

    link = _extract_nft_link(fragment) or _extract_nft_link(text)
    if link is None:
        return ParsedPost(post_id=post_id, combo=None)
    collection, _number = link
    model = _parse_field(text, "model")
    backdrop = _parse_field(text, "backdrop")
    if model is None and backdrop is None:
        return ParsedPost(post_id=post_id, combo=None)
    return ParsedPost(
        post_id=post_id,
        combo=(collection, model, backdrop),
    )


def _valid_ascii_id(value: object) -> Optional[int]:
    """Строгий положительный id: только ASCII-цифры (Unicode-цифры вроде ² — нет)."""
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        return None
    try:
        number = int(value)
    except ValueError:
        return None
    return number if number > 0 else None


def _tag_attr(tag: str, name: str) -> Optional[str]:
    """Значение атрибута одного HTML-тега (сущности уже раскрыты) или None."""
    match = re.search(
        rf"\b{re.escape(name)}\s*=\s*(['\"])(.*?)\1", tag, re.IGNORECASE | re.DOTALL
    )
    if match is None:
        return None
    return html_module.unescape(match.group(2))


def _before_id_from_href(href: str) -> Optional[int]:
    """before=<id> из href «следующей страницы» или None.

    Живая страница даёт относительный адрес ``/s/gifts_monochrome?before=...``;
    полный ``https://t.me/s/gifts_monochrome?before=...`` тоже допустим. Пути,
    хосты и параметры проверяются тем же строгим правилом, что и загрузка.
    """
    text = html_module.unescape(href.strip())
    if text.startswith("//"):
        text = "https:" + text
    elif text.startswith("/"):
        text = "https://t.me" + text
    if not is_allowed_channel_url(text):
        return None
    pairs = parse_qsl(urlsplit(text).query, keep_blank_values=True)
    if len(pairs) != 1 or pairs[0][0] != "before":
        return None
    return _valid_ascii_id(pairs[0][1])


def _pagination_before_candidates(html_text: str) -> list[int]:
    """Все кандидаты next_before со страницы (rel=canonical исключён).

    Источники: href тегов (в живой разметке это ``<link rel="prev" ...>`` и
    ссылка «ещё» у кнопки) и ``data-before`` кнопки ``js-messages_more``.
    """
    candidates: list[int] = []
    for match in _HTML_TAG.finditer(html_text):
        tag = match.group(0)
        rel = (_tag_attr(tag, "rel") or "").casefold().split()
        if "canonical" in rel:
            # Канонический адрес указывает на более свежую страницу — не «дальше».
            continue
        href = _tag_attr(tag, "href")
        if href:
            candidate = _before_id_from_href(href)
            if candidate is not None:
                candidates.append(candidate)
        classes = (_tag_attr(tag, "class") or "").split()
        if "js-messages_more" in classes:
            candidate = _valid_ascii_id(_tag_attr(tag, "data-before") or "")
            if candidate is not None:
                candidates.append(candidate)
    return candidates


def parse_channel_page(html_text: str) -> ParsedPage:
    """Разобрать HTML страницы ``t.me/s/gifts_monochrome``.

    Посты ищутся по блокам ``tgme_widget_message``; если разметка поста
    неизвестна (Telegram её меняет), разбор откатится на весь текст
    страницы: главное — не потерять пары и не упасть.
    """
    if not html_text or not html_text.strip():
        return ParsedPage()
    # Основной границей поста считаем обёртку с data-post="gifts_monochrome/<id>":
    # она стоит в начале поста и у каждого поста своя. Резать по классу текста
    # нельзя: открывающий тег следующей обёртки попадает в конец предыдущего
    # куска, и id поста уезжает к соседнему посту.
    markers = list(_POST_ID_ATTR.finditer(html_text))
    if markers:
        blocks = [
            html_text[match.start() : markers[index + 1].start() if index + 1 < len(markers) else len(html_text)]
            for index, match in enumerate(markers)
        ]
    else:
        # Запасной вариант для урезанных фрагментов без data-post.
        pieces = _MESSAGE_TEXT_CLASS.split(html_text)
        blocks = [html_text] if len(pieces) == 1 else pieces[1:]

    posts: list[ParsedPost] = []
    post_ids: list[int] = []
    combos: list[tuple[str, Optional[str], Optional[str]]] = []
    for block in blocks:
        parsed = parse_post(block)
        posts.append(parsed)
        if parsed.post_id is not None:
            post_ids.append(parsed.post_id)
        if parsed.combo is not None:
            combos.append(parsed.combo)

    # Кандидаты «дальше»: rel="prev", data-before у js-messages_more и прочие
    # href на ту же страницу (rel="canonical" уже исключён). Берём минимальный
    # валидный id, не новее самого старого поста страницы: значение вперёд
    # (как у canonical) означало бы повтор уже виденного, а не следующую страницу.
    candidates = _pagination_before_candidates(html_text)
    if post_ids:
        page_oldest = min(post_ids)
        eligible = [candidate for candidate in candidates if candidate <= page_oldest]
        next_before = min(eligible) if eligible else None
    else:
        next_before = min(candidates) if candidates else None
    return ParsedPage(
        posts=tuple(posts),
        post_ids=tuple(post_ids),
        next_before=next_before,
        combos=tuple(combos),
    )


# -- Загрузка страницы -------------------------------------------------------------------


def is_allowed_channel_url(url: object) -> bool:
    """Только https://t.me/s/gifts_monochrome, без лишнего вообще.

    Точный хост ``t.me`` (не поддомен и не ``evil-t.me``), схема https,
    путь строго равен ``/s/gifts_monochrome`` (никаких ``/extra``), без
    fragment, без логина и нестандартного порта. Query либо пуст, либо
    содержит ровно один параметр ``before=<ASCII-цифры, >= 1>`` — дубликаты
    и лишние ключи запрещены. Это же правило применяется к каждому редиректу.
    """
    if not isinstance(url, str):
        return False
    text = url.strip()
    if not text or len(text) > 2048:
        return False
    for char in text:
        if char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F:
            return False
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or parts.hostname is None:
        return False
    if parts.hostname.casefold() != CHANNEL_HOST:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if port is not None and port != 443:
        return False
    if parts.fragment or "#" in text:
        return False
    if parts.path != CHANNEL_PATH:
        return False
    if parts.query:
        try:
            pairs = parse_qsl(parts.query, keep_blank_values=True)
        except ValueError:
            return False
        if len(pairs) != 1:
            return False
        key, value = pairs[0]
        if key != "before":
            return False
        if _valid_ascii_id(value) is None:
            return False
    return True


def _validated_redirect_handler(
    allowed_hosts: tuple[str, ...],
) -> urllib.request.HTTPRedirectHandler:
    class _Handler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
            if not is_allowed_channel_url(newurl):
                return None
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    return _Handler()


def fetch_channel_page(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = MAX_PAGE_BYTES,
) -> Optional[bytes]:
    """Скачать одну страницу канала, или None при любой беде.

    Не-https, чужой хост/путь, редирект в чужое место, превышение лимита
    размера, таймаут, неверный код ответа — всё это None без исключения.
    """
    if not is_allowed_channel_url(url):
        return None
    opener = urllib.request.build_opener(_validated_redirect_handler(()))
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html; charset=utf-8",
        },
        method="GET",
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            if getattr(response, "status", 200) != 200:
                return None
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = response.read(8192)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    return None
                chunks.append(chunk)
            data = b"".join(chunks)
            return data or None
    except Exception:  # noqa: BLE001 — канал недоступен, это не критично
        return None


PageFetcher = Callable[[str, Optional[int]], Optional[bytes]]


def _default_page_fetcher() -> PageFetcher:
    def fetch(url: str, before: Optional[int] = None) -> Optional[bytes]:
        target = f"{url}?before={before}" if before is not None else url
        return fetch_channel_page(target)

    return fetch


def _wrap_fetcher(fetcher: object) -> PageFetcher:
    """Привести фетчер теста к виду (url, before) -> bytes.

    Поддерживаются и одиночные формы: ``fetch(url)`` и ``fetch(url, before)``.
    """
    if not callable(fetcher):
        raise TypeError("fetcher должен быть вызываемым")

    def call(url: str, before: Optional[int] = None) -> Optional[bytes]:
        try:
            return fetcher(url, before)  # type: ignore[call-arg]
        except TypeError:
            return fetcher(url)  # type: ignore[call-arg]

    return call


# -- Синхронизация -----------------------------------------------------------------------


@dataclass(frozen=True)
class SyncSummary:
    """Итог одного запуска синхронизации (для отчёта человеку)."""

    pages: int
    posts_seen: int
    combos_seen: int
    combos_added: int
    combos_updated: int
    started_at: Optional[int]
    oldest_post_id: Optional[int]
    newest_post_id: Optional[int]
    stopped_reason: str


class CatalogStorage(Protocol):
    """Что нужно синхронизатору от хранилища (реализует FilterStorage)."""

    def get_monochrome_sync_state(self) -> MonochromeSyncState: ...

    def upsert_monochrome_combo(
        self,
        collection: str,
        model: Optional[str],
        backdrop: Optional[str],
        *,
        source_channel: str = SOURCE_CHANNEL,
        post_id: Optional[int] = None,
    ) -> bool: ...

    def set_monochrome_sync_state(self, **kwargs: object) -> None: ...


class MonochromeSyncer:
    """Обход открытого канала и догрузка пар в SQLite.

    Курсор хранится в базе: ``newest_post_id`` — самый свежий просмотренный
    пост, ``oldest_post_id`` — самый старый просмотренный. Пока курсор не
    установлен (первый запуск), синхронизатор идёт от свежих постов в глубь
    истории и останавливается по ``max_pages``; после этого обычный запуск
    догружает только новое, а ``sync(backfill=True)`` отдельной явной
    командой докачивает старую историю от oldest-курсора в глубь.
    """

    def __init__(
        self,
        storage: CatalogStorage,
        *,
        fetcher: object = None,
        page_delay_seconds: float = DEFAULT_PAGE_DELAY_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> None:
        self._storage = storage
        self._fetcher: PageFetcher = (
            _default_page_fetcher() if fetcher is None else _wrap_fetcher(fetcher)
        )
        if isinstance(page_delay_seconds, bool) or not isinstance(
            page_delay_seconds, (int, float)
        ):
            raise ValueError("пауза между страницами должна быть числом")
        if page_delay_seconds < 0 or page_delay_seconds > 60:
            raise ValueError("пауза между страницами должна быть от 0 до 60 секунд")
        self._page_delay = float(page_delay_seconds)
        self._sleep = sleep
        self._clock = clock
        if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1:
            raise ValueError("max_pages должен быть положительным целым числом")
        self._max_pages = max_pages

    def sync(
        self,
        max_pages: Optional[int] = None,
        *,
        backfill: bool = False,
    ) -> SyncSummary:
        """Один запуск: обойти не больше страниц и обновить базу.

        Лимит запуска — ``max_pages`` аргумента, но не выше конструкторского
        потолка синхронизатора (меньший из двух). Без backfill первый запуск
        (курсора ещё нет) идёт от свежих постов в глубь истории, последующие —
        инкрементные: от свежих постов назад до уже виденного курсора, без
        пересчёта старых пар. С ``backfill=True`` и заданным oldest-курсором
        запуск наоборот продолжает старую историю: стартует с
        ``before=oldest_post_id``, идёт в глубь и двигает только oldest,
        не затирая newest.
        """
        if max_pages is None:
            pages_limit = self._max_pages
        else:
            if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1:
                raise ValueError("max_pages должен быть положительным целым числом")
            pages_limit = min(max_pages, self._max_pages)
        if not isinstance(backfill, bool):
            raise ValueError("backfill должен быть логическим значением")
        state = self._storage.get_monochrome_sync_state()
        started_at = state.newest_post_id
        backfill_deep = bool(backfill and state.oldest_post_id is not None)
        incremental = started_at is not None and not backfill

        pages = 0
        posts_seen = 0
        combos_seen = 0
        combos_added = 0
        combos_updated = 0
        oldest = state.oldest_post_id
        newest = state.newest_post_id
        before: Optional[int] = state.oldest_post_id if backfill_deep else None
        reason = "max_pages"

        while pages < pages_limit:
            if pages > 0:
                self._sleep(self._page_delay)
            data = self._fetcher(CHANNEL_URL, before)
            if data is None:
                reason = "network"
                break
            try:
                text = data.decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001 — байты уже получены, декодирование мягкое
                reason = "decode"
                break
            page = parse_channel_page(text)
            pages += 1
            posts_seen += len(page.posts)
            combos_seen += len(page.combos)

            page_oldest = min(page.post_ids) if page.post_ids else None
            page_newest = max(page.post_ids) if page.post_ids else None
            if page_oldest is not None and page_newest is not None:
                if backfill_deep:
                    # Докачка старой истории: newest не трогаем (он уже
                    # указывает на свежие посты), двигаем только oldest вниз.
                    oldest = (
                        page_oldest if oldest is None else min(oldest, page_oldest)
                    )
                else:
                    newest = (
                        page_newest if newest is None else max(newest, page_newest)
                    )
                    oldest = (
                        page_oldest if oldest is None else min(oldest, page_oldest)
                    )

            for post in page.posts:
                if post.combo is None:
                    continue
                # Инкрементная догрузка: посты не новее курсора уже в базе,
                # повторно их не считаем (seen_count не раздувается).
                if (
                    incremental
                    and post.post_id is not None
                    and started_at is not None
                    and post.post_id <= started_at
                ):
                    continue
                try:
                    added = self._storage.upsert_monochrome_combo(
                        post.combo[0],
                        post.combo[1],
                        post.combo[2],
                        source_channel=SOURCE_CHANNEL,
                        post_id=post.post_id,
                    )
                except Exception:  # noqa: BLE001 — одна битая запись не роняет обход
                    logger.exception("не удалось сохранить монохром-пару")
                    continue
                if added:
                    combos_added += 1
                else:
                    combos_updated += 1

            if page_oldest is None:
                # Постов на странице не разобрали: дальше идти некуда, чтобы
                # не зациклиться на той же странице.
                reason = "no_posts"
                break
            if incremental and started_at is not None and page_oldest <= started_at:
                # Дошли до уже виденного: новых постов глубже нет.
                reason = "caught_up"
                break
            if page.next_before is None:
                reason = "end"
                break
            if page.next_before > page_oldest or page.next_before == before:
                # Ссылка «дальше» не продвинулась (тот же или более новый id):
                # ещё одна страница зациклилась бы на уже виденном.
                reason = "end"
                break
            if pages >= pages_limit:
                reason = "max_pages"
                break
            before = page.next_before
        else:
            reason = "max_pages"

        self._storage.set_monochrome_sync_state(
            newest_post_id=newest,
            oldest_post_id=oldest,
        )
        return SyncSummary(
            pages=pages,
            posts_seen=posts_seen,
            combos_seen=combos_seen,
            combos_added=combos_added,
            combos_updated=combos_updated,
            started_at=started_at,
            oldest_post_id=oldest,
            newest_post_id=newest,
            stopped_reason=reason,
        )


# -- Курсор для чтения из других слоёв ----------------------------------------------------


def find_monochrome_combo(
    storage: object,
    collection: Optional[str],
    model: Optional[str],
    backdrop: Optional[str],
) -> Optional[MonochromeCombo]:
    """Найти пару лота в каталоге @gifts_monochrome по нормализованному ключу.

    Вызывает ``storage.find_monochrome_combo``; возвращает None, если
    хранилища нет или пара не найдена. Никогда не бросает исключений:
    отсутствие каталога не должно ломать сканер.
    """
    finder = getattr(storage, "find_monochrome_combo", None)
    if not callable(finder):
        return None
    try:
        return finder(
            collection_key=normalize_monochrome_key(collection),
            model_key=normalize_monochrome_key(model),
            backdrop_key=normalize_monochrome_key(backdrop),
        )
    except Exception:  # noqa: BLE001 — каталог необязателен для скана
        logger.exception("не удалось прочитать каталог монохрома")
        return None


__all__ = [
    "CHANNEL_HOST",
    "CHANNEL_PATH",
    "CHANNEL_URL",
    "DEFAULT_MAX_PAGES",
    "MonochromeSyncer",
    "ParsedPage",
    "ParsedPost",
    "SOURCE_CHANNEL",
    "SyncSummary",
    "TELEGRAM_COMMAND_MAX_PAGES",
    "fetch_channel_page",
    "find_monochrome_combo",
    "is_allowed_channel_url",
    "normalize_display_name",
    "parse_channel_page",
    "parse_post",
]
