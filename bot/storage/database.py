"""SQLite-хранилище бота: сохранённые фильтры и уже замеченные лоты (задача 7).

Файл базы по умолчанию — ``data/bot.db`` (папка ``data/`` в .gitignore и
создаётся автоматически). Здесь только база, без Telegram и без сети.

Таблицы:

— ``filters``: id, collection (обязательно), model, backdrop,
  max_price_nano (целые нанотоны или NULL), min_diff_percent (строка с точным
  Decimal, по умолчанию «10»), created_at;
— ``model_colors``: кэш доминирующего цвета модели (collection + model —
  целые r/g/b 0..255), чтобы сканер PORTALS не скачивал картинку модели
  повторно при каждом скане;
— ``scan_rules``: сохранённые правила сканера находок (коллекция, рынки,
  максимум цены в целых нанотонах, требуемые признаки монохром/редкая
  модель/красивый номер/тёмный фон, минимальная скидка от floor модели
  точным Decimal-строкой, enabled/initialized);
— ``seen_lots``: уже замеченные события (лоты). Ключ повтора —
  marketplace + external_id + price_nano (PRIMARY KEY): тот же лот с той же
  ценой повторно не проходит отбор. filter_id здесь — только запись о том,
  какой фильтр первым заметил этот лот; ключ повтора от фильтра НЕ зависит.
  Снижение цены (новый, меньший price_nano того же лота) — новое событие.

Все SQL-запросы параметризованные (значения передаются через «?»), строки
в запросы не конкатенируются. Соединение одно на экземпляр хранилища,
доступ к нему защищён блокировкой (бот вызывает логику из разных потоков),
закрытие — методом ``close()``. Включён режим WAL (журнал рядом с базой;
файлы ``*.db-wal``/``*.db-shm`` уже в .gitignore).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional, Union

from bot.sources.models import CompletedSale
from bot.sources.ton_address import normalize_ton_address
from bot.storage.news import NewsStore, initialize as initialize_news

# База по умолчанию: папка data/ рядом с местом запуска бота (корень проекта).
DEFAULT_DB_PATH = Path("data") / "bot.db"

# Максимум сохранённых фильтров у владельца (правило задачи 7).
MAX_FILTERS = 5

# Порог разницы по умолчанию, если человек не указал «разница=...».
DEFAULT_MIN_DIFF_PERCENT = Decimal("10")

# Разумный диапазон процента: больше 0 и не больше 99.
_MIN_DIFF_EXCLUSIVE = Decimal("0")
_MAX_DIFF_PERCENT = Decimal("99")

# Верхняя граница signed 64-bit INTEGER в SQLite. Значение больше неё
# нельзя записать в базу: sqlite3 падает с OverflowError. Поэтому цену
# проверяем заранее и возвращаем понятную ошибку.
SQLITE_MAX_INT = 9_223_372_036_854_775_807
SALES_RETENTION_SECONDS = 30 * 86400
SALES_MAX_RECORDS = 10000


@dataclass(frozen=True)
class SalesCheckpoint:
    source: str
    window_start: int
    window_end: int
    cursor: Optional[str]
    complete: bool
    updated_at: int
    last_error: Optional[str] = None
    # None marks the old ascending/windowed cursor format (must be replayed).
    # Partial descending scans retain the last fully completed upper bound.
    watermark: Optional[int] = None

# Типографские апострофы, которые канал @gifts_monochrome ставит в названия
# (например, «Khabib’s Papakha»), приводятся к обычному '... Тогда ключ пары
# совпадает с названием из Thermos («Khabib's Papakha»).
_TYPOGRAPHIC_APOSTROPHES = str.maketrans({"’": "'", "‘": "'", "`": "'", "´": "'"})


def normalize_monochrome_key(value: Optional[str]) -> Optional[str]:
    """Нормализованный ключ пары монохрома: ', сжатые пробелы, без регистра.

    None/пусто -> None: неизвестная модель или фон остаются отдельным
    значением, а не «пустой строкой» (пустой ключ не должен совпадать сам
    с собой у всех лотов без модели).
    """
    if value is None:
        return None
    text = str(value).translate(_TYPOGRAPHIC_APOSTROPHES)
    text = " ".join(text.split()).casefold()
    return text or None


class TooManyFiltersError(ValueError):
    """Попытка сохранить фильтр сверх лимита MAX_FILTERS."""


class PriceTooLargeError(ValueError):
    """Цена в нанотонах не помещается в SQLite INTEGER (signed 64 bit)."""


@dataclass(frozen=True)
class SavedFilter:
    """Один сохранённый фильтр выгодных лотов (строка таблицы filters).

    Цены — целые нанотоны (int или None). min_diff_percent — точный Decimal
    (без float): в базе хранится строкой, чтобы не терять точность.
    """

    id: int
    collection: str
    model: Optional[str] = None
    backdrop: Optional[str] = None
    max_price_nano: Optional[int] = None
    min_diff_percent: Decimal = DEFAULT_MIN_DIFF_PERCENT
    created_at: str = ""
    initialized: bool = False

    @property
    def min_diff_percent_text(self) -> str:
        """Процент как короткая строка для показа человеку («10», «12.5»)."""
        return _percent_to_storage_text(self.min_diff_percent)


@dataclass(frozen=True)
class SavedScanRule:
    """Сохранённое правило сканера находок (строка таблицы scan_rules).

    Цены — целые нанотоны (int или None); min_discount_model_pct — точный
    Decimal (в базе строкой) или None, если скидку от floor модели не требуют.
    """

    id: int
    collection: str
    max_price_nano: Optional[int] = None
    require_monochrome: bool = False
    require_rare_model: bool = False
    require_nice_number: bool = False
    require_dark_backdrop: bool = False
    min_discount_model_pct: Optional[Decimal] = None
    enabled: bool = True
    initialized: bool = False
    created_at: str = ""
    markets: tuple[str, ...] = ("PORTALS",)

    @property
    def min_discount_model_pct_text(self) -> Optional[str]:
        """Процент скидки как короткая строка («15», «12.5») или None."""
        if self.min_discount_model_pct is None:
            return None
        return _percent_to_storage_text(self.min_discount_model_pct)


@dataclass(frozen=True)
class MonochromeCombo:
    """Пара монохрома из канала @gifts_monochrome (строка monochrome_combos).

    Ключ — нормализованная тройка (collection_key, model_key, backdrop_key);
    отображаемые названия хранятся как в канале (для показа человеку).
    ``seen_count`` — сколько раз пара встречалась в постах; ``last_post_id`` —
    последний пост с этой парой. Цен здесь нет намеренно: в канале они в
    GRAM, а настоящие цены берутся из Thermos.
    """

    collection: str
    model: Optional[str]
    backdrop: Optional[str]
    collection_key: str
    model_key: Optional[str]
    backdrop_key: Optional[str]
    source_channel: str
    seen_count: int
    last_post_id: Optional[int]
    updated_at: str


@dataclass(frozen=True)
class MonochromeSyncState:
    """Курсор последней синхронизации каталога @gifts_monochrome.

    newest_post_id — самый свежий просмотренный пост (начало истории),
    oldest_post_id — самый старый (куда дошли в глубь). Пока обхода не было,
    оба None: тогда следующий запуск идёт от свежих постов в глубь истории.
    """

    newest_post_id: Optional[int] = None
    oldest_post_id: Optional[int] = None


def _now_text() -> str:
    """Текущее время в UTC одной строкой ISO (для created_at/seen_at)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _percent_to_storage_text(value: Decimal) -> str:
    """Decimal -> каноничная строка для базы («10», «12.5», без лишних нулей)."""
    return format(value.normalize(), "f")


def _to_decimal_percent(value: Union[Decimal, int, str]) -> Decimal:
    """Привести процент к Decimal и проверить разумный диапазон (0, 99]."""
    if isinstance(value, bool):
        raise ValueError("процент разницы должен быть числом, получено «да/нет»")
    try:
        percent = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"процент разницы не похож на число: {value!r}") from None
    if not percent.is_finite():
        raise ValueError("процент разницы должен быть конечным числом")
    if percent <= _MIN_DIFF_EXCLUSIVE or percent > _MAX_DIFF_PERCENT:
        raise ValueError(
            "процент разницы должен быть больше 0 и не больше 99, "
            f"получено «{value}»"
        )
    return percent


def _to_decimal_discount(value: Union[Decimal, int, str]) -> Decimal:
    """Привести минимальную скидку от floor к Decimal: диапазон [0, 99]."""
    if isinstance(value, bool):
        raise ValueError("скидку от floor нужно указать числом, получено «да/нет»")
    try:
        percent = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"скидка от floor не похожа на число: {value!r}") from None
    if not percent.is_finite():
        raise ValueError("скидка от floor должна быть конечным числом")
    if percent < 0 or percent > _MAX_DIFF_PERCENT:
        raise ValueError(
            "скидка от floor должна быть от 0 до 99 процентов, "
            f"получено «{value}»"
        )
    return percent


def _validate_rgb_triple(value) -> tuple[int, int, int]:
    """Цвета модели: ровно три целых канала 0..255 (не bool, без float)."""
    if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list)):
        raise ValueError("цвет должен быть кортежем (r, g, b) целых чисел 0..255")
    if len(value) != 3:
        raise ValueError("цвет должен быть кортежем (r, g, b) целых чисел 0..255")
    channels: list[int] = []
    for channel in value:
        if isinstance(channel, bool) or not isinstance(channel, int):
            raise ValueError("каналы цвета должны быть целыми числами 0..255")
        if not 0 <= channel <= 255:
            raise ValueError("каналы цвета должны быть целыми числами 0..255")
        channels.append(channel)
    return channels[0], channels[1], channels[2]


def _clean_optional_text(value: Optional[str]) -> Optional[str]:
    """Обрезать текст; пустой после обрезки — None."""
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _validate_price_nano(value: Optional[int]) -> Optional[int]:
    """Цена в нанотонах: None или целое неотрицательное число (не bool)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("цена должна быть целым числом нанотонов или отсутствовать")
    if value < 0:
        raise ValueError("цена в нанотонах не может быть отрицательной")
    if value > SQLITE_MAX_INT:
        raise PriceTooLargeError(
            f"цена в нанотонах слишком большая для SQLite INTEGER "
            f"(signed 64-bit): {value}. Максимум, который можно сохранить "
            f"в базе, — {SQLITE_MAX_INT} нанотонов."
        )
    return value


def _validate_sqlite_integer(value: int, field_name: str) -> int:
    """Проверить целое поле перед связыванием с signed 64-bit SQLite INTEGER."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} должно быть целым числом")
    if value < -SQLITE_MAX_INT - 1 or value > SQLITE_MAX_INT:
        raise ValueError(
            f"{field_name} вне диапазона signed 64-bit SQLite INTEGER: {value}"
        )
    return value


def _validate_optional_filter_id(value: Optional[int]) -> Optional[int]:
    if value is None:
        return None
    return _validate_sqlite_integer(value, "filter_id")


_CREATE_FILTERS_SQL = """
CREATE TABLE IF NOT EXISTS filters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    collection TEXT NOT NULL,
    model TEXT,
    backdrop TEXT,
    max_price_nano INTEGER,
    min_diff_percent TEXT NOT NULL DEFAULT '10',
    created_at TEXT NOT NULL
)
"""

# Ключ повтора — первые три столбца (PRIMARY KEY). filter_id — информационный:
# фильтр, который первым заметил лот по этой цене. Внешнего ключа нет намеренно:
# при удалении фильтра уже замеченные лоты не «забываются».
_CREATE_SEEN_SQL = """
CREATE TABLE IF NOT EXISTS seen_lots (
    marketplace TEXT NOT NULL,
    external_id TEXT NOT NULL,
    price_nano INTEGER NOT NULL,
    filter_id INTEGER,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (marketplace, external_id, price_nano)
)
"""

_CREATE_MODEL_COLORS_SQL = """
CREATE TABLE IF NOT EXISTS model_colors (
    collection TEXT NOT NULL,
    model TEXT NOT NULL,
    r INTEGER NOT NULL,
    g INTEGER NOT NULL,
    b INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (collection, model)
)
"""


def normalize_scan_markets(markets: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """Непустой набор рынков: без пробелов, верхний регистр, стабильный порядок.

    Список сериализуется в JSON; перестановка и повторение рынков не меняют
    идентичность правила. Доступность рынка проверяется на границе источника/API.
    """
    if not isinstance(markets, (tuple, list)) or not markets:
        raise ValueError("markets должен быть непустым списком рынков")
    if any(not isinstance(name, str) or not name.strip() for name in markets):
        raise ValueError("названия рынков должны быть непустыми строками")
    return tuple(sorted({name.strip().upper() for name in markets}))


_CREATE_SCAN_RULES_SQL = """
CREATE TABLE IF NOT EXISTS scan_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    collection TEXT NOT NULL,
    markets TEXT NOT NULL DEFAULT '["PORTALS"]',
    max_price_nano INTEGER,
    require_monochrome INTEGER NOT NULL DEFAULT 0,
    require_rare_model INTEGER NOT NULL DEFAULT 0,
    require_nice_number INTEGER NOT NULL DEFAULT 0,
    require_dark_backdrop INTEGER NOT NULL DEFAULT 0,
    min_discount_model_pct TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    initialized INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
)
"""

# Каталог монохром-комбинаций из открытого канала @gifts_monochrome.
# Ключ уникален и нормализован (', сжатые пробелы, без регистра), поэтому
# «Khabib’s Papakha» из канала совпадает с «Khabib's Papakha» из Thermos.
# Цен в таблице нет: канал часто пишет GRAM, а не TON.
_CREATE_MONOCHROME_COMBOS_SQL = """
CREATE TABLE IF NOT EXISTS monochrome_combos (
    collection_key TEXT NOT NULL,
    model_key TEXT NOT NULL,
    backdrop_key TEXT NOT NULL,
    collection TEXT NOT NULL,
    model TEXT,
    backdrop TEXT,
    source_channel TEXT NOT NULL,
    seen_count INTEGER NOT NULL DEFAULT 1,
    last_post_id INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (collection_key, model_key, backdrop_key)
)
"""

# Курсор последней синхронизации каталога: одна строка (id = 1).
_CREATE_MONOCHROME_SYNC_SQL = """
CREATE TABLE IF NOT EXISTS monochrome_sync_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    newest_post_id INTEGER,
    oldest_post_id INTEGER,
    updated_at TEXT NOT NULL
)
"""

_CREATE_SENT_SQL = """
CREATE TABLE IF NOT EXISTS sent_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marketplace TEXT NOT NULL,
    external_id TEXT NOT NULL,
    price_nano INTEGER NOT NULL,
    sent_at INTEGER NOT NULL,
    UNIQUE (marketplace, external_id, price_nano)
)
"""

_CREATE_OBSERVATIONS_SQL = """
CREATE TABLE IF NOT EXISTS lot_observations (
    marketplace TEXT NOT NULL, external_id TEXT NOT NULL,
    price_nano INTEGER NOT NULL, observed_at INTEGER NOT NULL,
    detected_at INTEGER NOT NULL, generation INTEGER NOT NULL,
    pending INTEGER NOT NULL,
    PRIMARY KEY (marketplace, external_id)
)
"""

_CREATE_OUTBOX_SQL = """
CREATE TABLE IF NOT EXISTS notification_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marketplace TEXT NOT NULL, external_id TEXT NOT NULL,
    price_nano INTEGER NOT NULL, generation INTEGER NOT NULL,
    detected_at INTEGER NOT NULL, payload TEXT NOT NULL,
    filter_id INTEGER, scan_rule_id INTEGER,
    UNIQUE (marketplace, external_id, generation)
)
"""


class FilterStorage:
    """SQLite-хранилище: фильтры и замеченные лоты.

    Одно соединение на экземпляр, все операции под блокировкой.
    ``path=None`` — база по умолчанию ``data/bot.db``; папка создаётся сама.
    После ``close()`` операции запрещены (ValueError), повторный close() — нет.
    """

    def __init__(self, path: Union[str, Path, None] = None) -> None:
        self._path = Path(path) if path is not None else DEFAULT_DB_PATH
        if str(self._path) != ":memory:":
            self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        # Временные владения лотами для ручной и автоматической проверки.
        # Это только память процесса: сетевые вызовы не держат SQLite-транзакцию.
        self._deal_claims: dict[tuple[str, str, int], object] = {}
        self._connection = sqlite3.connect(
            str(self._path), check_same_thread=False
        )
        try:
            self._connection.row_factory = sqlite3.Row
            with self._lock:
                # WAL: журнал рядом с базой, читатели не блокируют писателя.
                # Для :memory: SQLite сам вернёт обычный журнал — это нормально.
                self._connection.execute("PRAGMA journal_mode=WAL")
                self._connection.execute(_CREATE_FILTERS_SQL)
                self._connection.execute(_CREATE_SEEN_SQL)
                self._connection.execute(_CREATE_SENT_SQL)
                self._connection.execute(_CREATE_MODEL_COLORS_SQL)
                self._connection.execute(_CREATE_SCAN_RULES_SQL)
                self._connection.execute(_CREATE_OBSERVATIONS_SQL)
                self._connection.execute(_CREATE_OUTBOX_SQL)
                self._connection.execute("""
                    CREATE TABLE IF NOT EXISTS completed_sales (
                        source TEXT NOT NULL, trace_id TEXT NOT NULL,
                        action_id TEXT NOT NULL, nft_address TEXT NOT NULL,
                        price_nano INTEGER NOT NULL CHECK(price_nano > 0),
                        occurred_at INTEGER NOT NULL,
                        collection_address TEXT, marketplace TEXT,
                        PRIMARY KEY(source, trace_id, action_id)
                    )
                """)
                self._connection.execute(
                    "CREATE INDEX IF NOT EXISTS sales_nft_time"
                    " ON completed_sales(nft_address, occurred_at)"
                )
                self._connection.execute("""
                    CREATE TABLE IF NOT EXISTS sales_checkpoints (
                        source TEXT PRIMARY KEY, window_start INTEGER NOT NULL,
                        window_end INTEGER NOT NULL, cursor TEXT,
                        complete INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                        last_error TEXT
                    )
                """)
                sales_columns = {
                    row["name"] for row in self._connection.execute("PRAGMA table_info(sales_checkpoints)")
                }
                if "watermark" not in sales_columns:
                    self._connection.execute("ALTER TABLE sales_checkpoints ADD COLUMN watermark INTEGER")
                outbox_columns = {
                    row["name"] for row in self._connection.execute("PRAGMA table_info(notification_outbox)")
                }
                if "origins" not in outbox_columns:
                    self._connection.execute(
                        "ALTER TABLE notification_outbox ADD COLUMN origins TEXT NOT NULL DEFAULT '[]'"
                    )
                # One-time copy preserves the pre-migration hourly budget.
                deliveries_exist = self._connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table'"
                    " AND name='notification_deliveries'"
                ).fetchone()
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS notification_deliveries"
                    " (id INTEGER PRIMARY KEY AUTOINCREMENT, sent_at INTEGER NOT NULL)"
                )
                if not deliveries_exist:
                    self._connection.execute(
                        "INSERT INTO notification_deliveries (sent_at)"
                        " SELECT sent_at FROM sent_notifications"
                    )
                self._connection.execute(
                    "CREATE INDEX IF NOT EXISTS deliveries_time"
                    " ON notification_deliveries(sent_at)"
                )
                self._connection.execute(
                    "CREATE TABLE IF NOT EXISTS notification_queue_stats"
                    " (id INTEGER PRIMARY KEY CHECK(id=1), discarded INTEGER NOT NULL)"
                )
                self._connection.execute(
                    "INSERT OR IGNORE INTO notification_queue_stats VALUES (1, 0)"
                )
                self._connection.execute(_CREATE_MONOCHROME_COMBOS_SQL)
                self._connection.execute(_CREATE_MONOCHROME_SYNC_SQL)
                columns = {
                    row["name"]
                    for row in self._connection.execute("PRAGMA table_info(filters)")
                }
                if "initialized" not in columns:
                    self._connection.execute(
                        "ALTER TABLE filters ADD COLUMN initialized INTEGER NOT NULL DEFAULT 0"
                    )
                scan_columns = {
                    row["name"]
                    for row in self._connection.execute("PRAGMA table_info(scan_rules)")
                }
                if "markets" not in scan_columns:
                    self._connection.execute(
                        "ALTER TABLE scan_rules ADD COLUMN markets TEXT NOT NULL"
                        " DEFAULT '[\"PORTALS\"]'"
                    )
                initialize_news(self._connection)
                self._connection.commit()
                self.news = NewsStore(self)
        except Exception:
            # Если база открылась, но структуру создать не удалось (битый файл,
            # нет прав), соединение не оставляем висеть открытым.
            self._connection.close()
            raise

    # -- жизненный цикл -----------------------------------------------------------

    def close(self) -> None:
        """Аккуратно закрыть соединение. Повторный вызов безопасен."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._connection.close()

    def __enter__(self) -> "FilterStorage":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _ensure_open(self) -> sqlite3.Connection:
        if self._closed:
            raise ValueError("хранилище уже закрыто")
        return self._connection

    # -- фильтры ------------------------------------------------------------------

    def get_sales_checkpoint(self, source: str) -> Optional[SalesCheckpoint]:
        with self._lock:
            row = self._ensure_open().execute(
                "SELECT * FROM sales_checkpoints WHERE source=?", (source,),
            ).fetchone()
            if row is None:
                return None
            fields = dict(row)
            fields["complete"] = bool(fields["complete"])
            return SalesCheckpoint(**fields)

    def record_sales_error(self, source: str, error: str) -> None:
        """Keep the checkpoint unchanged; only a safe error category is retained."""
        with self._lock:
            conn = self._ensure_open()
            with conn:
                conn.execute("UPDATE sales_checkpoints SET last_error=? WHERE source=?",
                             (error[:100], source))

    def save_sales_page(
        self, sales: tuple[CompletedSale, ...], checkpoint: SalesCheckpoint, *, now: int,
    ) -> None:
        """Page, frozen local bounds, cursor and completed watermark commit together."""
        if (not checkpoint.source or type(now) is not int or now < 0
                or type(checkpoint.window_start) is not int
                or type(checkpoint.window_end) is not int
                or not 0 <= checkpoint.window_start <= checkpoint.window_end
                or checkpoint.complete and checkpoint.cursor is not None
                or checkpoint.watermark is not None and (
                    type(checkpoint.watermark) is not int
                    or not 0 <= checkpoint.watermark <= checkpoint.window_end)):
            raise ValueError("invalid sales checkpoint")
        for sale in sales:
            if (sale.source != checkpoint.source
                    or not sale.trace_id or not sale.action_id
                    or normalize_ton_address(sale.nft_address) != sale.nft_address
                    or type(sale.price_nano) is not int or not 0 < sale.price_nano <= SQLITE_MAX_INT
                    or type(sale.occurred_at) is not int or sale.occurred_at < 0):
                raise ValueError("invalid completed sale")
        with self._lock:
            conn = self._ensure_open()
            with conn:
                conn.executemany(
                    "INSERT OR IGNORE INTO completed_sales VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [(s.source, s.trace_id, s.action_id, s.nft_address, s.price_nano,
                      s.occurred_at, s.collection_address, s.marketplace) for s in sales],
                )
                conn.execute("""
                    INSERT INTO sales_checkpoints
                        (source, window_start, window_end, cursor, complete, updated_at,
                         last_error, watermark)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source) DO UPDATE SET
                        window_start=excluded.window_start, window_end=excluded.window_end,
                        cursor=excluded.cursor, complete=excluded.complete,
                        updated_at=excluded.updated_at, last_error=excluded.last_error,
                        watermark=excluded.watermark
                """, (checkpoint.source, checkpoint.window_start, checkpoint.window_end,
                      checkpoint.cursor, checkpoint.complete, checkpoint.updated_at,
                      checkpoint.last_error, checkpoint.watermark))
                # A clock rollback must not erase genuine prior observations
                # while the completed watermark still covers their range.
                # Relative-future records remain hidden by list_sales until
                # wall time catches up; retention and the global cap still apply.
                conn.execute("DELETE FROM completed_sales WHERE occurred_at < ?",
                             (now - SALES_RETENTION_SECONDS,))
                conn.execute("""
                    DELETE FROM completed_sales WHERE rowid IN (
                        SELECT rowid FROM completed_sales
                        ORDER BY occurred_at DESC, source, trace_id, action_id LIMIT -1 OFFSET ?
                    )
                """, (SALES_MAX_RECORDS,))

    def list_sales(self, nft_address: str, *, now: int) -> tuple[CompletedSale, ...]:
        address = normalize_ton_address(nft_address)
        if address is None:
            return ()
        with self._lock:
            rows = self._ensure_open().execute(
                "SELECT * FROM completed_sales WHERE nft_address=? AND occurred_at BETWEEN ? AND ?"
                " ORDER BY occurred_at DESC, source, trace_id, action_id",
                (address, now - SALES_RETENTION_SECONDS, now),
            ).fetchall()
            return tuple(CompletedSale(**dict(row)) for row in rows)

    def add_filter(
        self,
        collection: str,
        *,
        model: Optional[str] = None,
        backdrop: Optional[str] = None,
        max_price_nano: Optional[int] = None,
        min_diff_percent: Union[Decimal, int, str] = DEFAULT_MIN_DIFF_PERCENT,
    ) -> SavedFilter:
        """Сохранить новый фильтр и вернуть его с id и created_at.

        Лимит MAX_FILTERS проверяется здесь же, внутри транзакции:
        сверх лимита — TooManyFiltersError и ничего не записывается.
        """
        if not isinstance(collection, str) or not collection.strip():
            raise ValueError("коллекция фильтра обязательна и не должна быть пустой")
        clean_collection = collection.strip()
        clean_model = _clean_optional_text(model)
        clean_backdrop = _clean_optional_text(backdrop)
        clean_price = _validate_price_nano(max_price_nano)
        percent = _to_decimal_percent(min_diff_percent)
        created_at = _now_text()

        with self._lock:
            connection = self._ensure_open()
            # «with connection» — транзакция: коммит при успехе, откат при ошибке.
            with connection:
                count = connection.execute(
                    "SELECT COUNT(*) AS n FROM filters"
                ).fetchone()["n"]
                if count >= MAX_FILTERS:
                    raise TooManyFiltersError(
                        f"достигнут лимит фильтров: уже {count} "
                        f"(максимум {MAX_FILTERS})"
                    )
                cursor = connection.execute(
                    "INSERT INTO filters"
                    " (collection, model, backdrop, max_price_nano,"
                    "  min_diff_percent, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        clean_collection,
                        clean_model,
                        clean_backdrop,
                        clean_price,
                        _percent_to_storage_text(percent),
                        created_at,
                    ),
                )
                filter_id = int(cursor.lastrowid)
        return SavedFilter(
            id=filter_id,
            collection=clean_collection,
            model=clean_model,
            backdrop=clean_backdrop,
            max_price_nano=clean_price,
            min_diff_percent=percent,
            created_at=created_at,
            initialized=False,
        )

    def list_filters(self) -> list[SavedFilter]:
        """Все сохранённые фильтры по возрастанию id."""
        with self._lock:
            connection = self._ensure_open()
            rows = connection.execute(
                "SELECT id, collection, model, backdrop, max_price_nano,"
                " min_diff_percent, created_at, initialized FROM filters ORDER BY id ASC"
            ).fetchall()
        return [self._row_to_filter(row) for row in rows]

    def get_filter(self, filter_id: int) -> Optional[SavedFilter]:
        """Один фильтр по id или None, если такого нет."""
        with self._lock:
            connection = self._ensure_open()
            row = connection.execute(
                "SELECT id, collection, model, backdrop, max_price_nano,"
                " min_diff_percent, created_at, initialized FROM filters WHERE id = ?",
                (filter_id,),
            ).fetchone()
        return self._row_to_filter(row) if row is not None else None

    def delete_filter(self, filter_id: int) -> bool:
        """Удалить фильтр по id. True — удалён, False — такого не было."""
        with self._lock:
            connection = self._ensure_open()
            with connection:
                cursor = connection.execute(
                    "DELETE FROM filters WHERE id = ?", (filter_id,)
                )
                return cursor.rowcount > 0

    def count_filters(self) -> int:
        """Сколько фильтров сейчас сохранено."""
        with self._lock:
            connection = self._ensure_open()
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM filters"
            ).fetchone()
        return int(row["n"])

    # -- уже замеченные лоты -------------------------------------------------------

    def observe_lot(
        self, marketplace: str, external_id: str, price_nano: int, *,
        observed_at_epoch: int, baseline: bool = False,
    ) -> None:
        """Record EVERY observed price, not just qualifying or delivered lows.

        An unchanged pending event stays pending until actual delivery. A new
        generation identifies reductions even when that price was sent before.
        Missing search results never create a sale event.
        """
        market, external, price = self._deal_claim_key(marketplace, external_id, price_nano)
        timestamp = _validate_sqlite_integer(observed_at_epoch, "observed_at_epoch")
        with self._lock:
            connection = self._ensure_open()
            with connection:
                row = connection.execute(
                    "SELECT * FROM lot_observations WHERE marketplace=? AND external_id=?",
                    (market, external),
                ).fetchone()
                if row is None:
                    legacy = connection.execute(
                        "SELECT price_nano FROM seen_lots WHERE marketplace=? AND external_id=?"
                        " ORDER BY seen_at DESC, rowid DESC LIMIT 1", (market, external),
                    ).fetchone()
                    pending = not baseline and (legacy is None or price < legacy["price_nano"])
                    connection.execute(
                        "INSERT INTO lot_observations VALUES (?, ?, ?, ?, ?, 1, ?)",
                        (market, external, price, timestamp, timestamp, int(pending)),
                    )
                elif price == row["price_nano"]:
                    connection.execute(
                        "UPDATE lot_observations SET observed_at=?"
                        " WHERE marketplace=? AND external_id=?", (timestamp, market, external),
                    )
                else:
                    connection.execute(
                        "UPDATE lot_observations SET price_nano=?, observed_at=?, detected_at=?,"
                        " generation=generation+1, pending=? WHERE marketplace=? AND external_id=?",
                        (price, timestamp, timestamp, int(price < row["price_nano"]), market, external),
                    )

    def observation_generation(self, marketplace: str, external_id: str, price_nano: int) -> Optional[int]:
        with self._lock:
            row = self._ensure_open().execute(
                "SELECT generation FROM lot_observations"
                " WHERE marketplace=? AND external_id=? AND price_nano=?",
                (marketplace, external_id, price_nano),
            ).fetchone()
            return int(row["generation"]) if row else None

    @staticmethod
    def _ack_observation(connection, market, external, price, generation=None) -> None:
        if generation is None:
            row = connection.execute(
                "SELECT generation FROM lot_observations"
                " WHERE marketplace=? AND external_id=? AND price_nano=?", (market, external, price),
            ).fetchone()
            if row is None:
                return
            generation = row["generation"]
        connection.execute(
            "UPDATE lot_observations SET pending=0"
            " WHERE marketplace=? AND external_id=? AND price_nano=? AND generation=?",
            (market, external, price, generation),
        )
        connection.execute(
            "DELETE FROM notification_outbox WHERE marketplace=? AND external_id=?"
            " AND price_nano=? AND generation=?", (market, external, price, generation),
        )

    def enqueue_notification(
        self, marketplace: str, external_id: str, price_nano: int, *, payload: str,
        filter_id: Optional[int] = None, scan_rule_id: Optional[int] = None,
        limit: int = 1000,
    ) -> bool:
        """Persist one event snapshot; False means capacity reached (not delivery)."""
        key = self._deal_claim_key(marketplace, external_id, price_nano)
        with self._lock:
            connection = self._ensure_open()
            with connection:
                row = connection.execute(
                    "SELECT * FROM lot_observations WHERE marketplace=? AND external_id=?",
                    key[:2],
                ).fetchone()
                if row is None or row["price_nano"] != key[2] or not row["pending"]:
                    return True  # no undelivered event
                existing = connection.execute(
                    "SELECT * FROM notification_outbox WHERE marketplace=? AND external_id=?"
                    " AND generation=?", (*key[:2], row["generation"]),
                ).fetchone()
                origins = self.notification_origins(dict(existing)) if existing else []
                for kind, origin_id in (("filter", filter_id), ("scan", scan_rule_id)):
                    if origin_id is not None and (kind, origin_id) not in origins:
                        origins.append((kind, origin_id))
                if existing:
                    connection.execute(
                        "UPDATE notification_outbox SET origins=? WHERE id=?",
                        (json.dumps(origins), existing["id"]),
                    )
                    return True
                if connection.execute("SELECT COUNT(*) FROM notification_outbox").fetchone()[0] >= limit:
                    return False
                connection.execute(
                    "INSERT INTO notification_outbox"
                    " (marketplace, external_id, price_nano, generation, detected_at, payload, filter_id, scan_rule_id, origins)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (*key, row["generation"], row["detected_at"], payload, filter_id, scan_rule_id,
                     json.dumps(origins)),
                )
                return True

    @staticmethod
    def notification_origins(row: dict) -> list[tuple[str, int]]:
        origins = [tuple(origin) for origin in json.loads(row["origins"])]
        # Preserve pending rows written before the origins migration.
        for kind, field in (("filter", "filter_id"), ("scan", "scan_rule_id")):
            if row[field] is not None and (kind, row[field]) not in origins:
                origins.append((kind, row[field]))
        return origins

    def list_pending_notifications(self) -> list[dict]:
        with self._lock:
            rows = self._ensure_open().execute(
                "SELECT q.*, o.generation AS current_generation, o.pending"
                " FROM notification_outbox q JOIN lot_observations o"
                " ON q.marketplace=o.marketplace AND q.external_id=o.external_id"
                " ORDER BY q.id"
            ).fetchall()
        return [dict(row) for row in rows]

    def claim_notification(self, notification_id: int, generation: int, *, owner: object) -> bool:
        """Validate durable eligibility and take the in-process claim atomically."""
        with self._lock:
            row = self._ensure_open().execute(
                "SELECT q.marketplace, q.external_id, q.price_nano"
                " FROM notification_outbox q JOIN lot_observations o"
                " ON q.marketplace=o.marketplace AND q.external_id=o.external_id"
                " WHERE q.id=? AND q.generation=? AND o.generation=q.generation"
                " AND o.price_nano=q.price_nano AND o.pending=1",
                (notification_id, generation),
            ).fetchone()
            return row is not None and self.claim_deal(
                row["marketplace"], row["external_id"], row["price_nano"], owner=owner,
            )

    def refresh_notification(
        self, notification_id: int, generation: int, *, price_nano: int,
        observed_at_epoch: int, payload: str, retain_on_drop: bool,
    ) -> bool:
        """Record an identified GET atomically; True only if event is unchanged.

        A cheaper otherwise identical candidate remains in the same bounded
        slot as a new generation. Rises/changed attributes await fresh selection.
        A stale GET cannot overwrite observations made while it was in flight.
        """
        price = _validate_price_nano(price_nano)
        timestamp = _validate_sqlite_integer(observed_at_epoch, "observed_at_epoch")
        with self._lock:
            connection = self._ensure_open()
            with connection:
                row = connection.execute(
                    "SELECT q.* FROM notification_outbox q JOIN lot_observations o"
                    " ON q.marketplace=o.marketplace AND q.external_id=o.external_id"
                    " WHERE q.id=? AND q.generation=? AND o.generation=q.generation AND o.pending=1",
                    (notification_id, generation),
                ).fetchone()
                if row is None:
                    return False
                if price == row["price_nano"]:
                    connection.execute(
                        "UPDATE lot_observations SET observed_at=? WHERE marketplace=? AND external_id=?",
                        (timestamp, row["marketplace"], row["external_id"]),
                    )
                    return True
                lower = price < row["price_nano"]
                connection.execute(
                    "UPDATE lot_observations SET price_nano=?, observed_at=?, detected_at=?,"
                    " generation=generation+1, pending=? WHERE marketplace=? AND external_id=?",
                    (price, timestamp, timestamp, int(lower), row["marketplace"], row["external_id"]),
                )
                if lower and retain_on_drop:
                    connection.execute(
                        "UPDATE notification_outbox SET price_nano=?, generation=generation+1,"
                        " detected_at=?, payload=? WHERE id=?", (price, timestamp, payload, notification_id),
                    )
                else:
                    connection.execute("DELETE FROM notification_outbox WHERE id=?", (notification_id,))
                    connection.execute("UPDATE notification_queue_stats SET discarded=discarded+1 WHERE id=1")
                return False

    def discard_notification(self, notification_id: int, *, acknowledge: bool = False) -> None:
        """Remove obsolete/expired event with a persistent visible counter."""
        with self._lock:
            connection = self._ensure_open()
            with connection:
                row = connection.execute(
                    "SELECT * FROM notification_outbox WHERE id=?", (notification_id,),
                ).fetchone()
                if row is None:
                    return
                if acknowledge:
                    connection.execute(
                        "UPDATE lot_observations SET pending=0 WHERE marketplace=? AND external_id=?"
                        " AND generation=?", (row["marketplace"], row["external_id"], row["generation"]),
                    )
                connection.execute("DELETE FROM notification_outbox WHERE id=?", (notification_id,))
                connection.execute("UPDATE notification_queue_stats SET discarded=discarded+1 WHERE id=1")

    def notification_queue_status(self) -> tuple[int, int]:
        with self._lock:
            connection = self._ensure_open()
            pending = connection.execute("SELECT COUNT(*) FROM notification_outbox").fetchone()[0]
            discarded = connection.execute("SELECT discarded FROM notification_queue_stats WHERE id=1").fetchone()[0]
        return int(pending), int(discarded)

    def check_and_mark_seen(
        self,
        *,
        filter_id: Optional[int],
        marketplace: str,
        external_id: str,
        price_nano: int,
        generation: Optional[int] = None,
    ) -> bool:
        """Проверить лот и, если он новый, отметить замеченным — одним шагом.

        Новый — значит: раньше этот лот (marketplace + external_id) не
        замечали вовсе ЛИБО сейчас цена НИЖЕ самой низкой из уже замеченных
        (снижение цены — новое событие). Та же цена или цена выше уже
        замеченной — повтор: False, ничего не записывается.
        True — событие новое и записано (с этим filter_id и временем).
        """
        clean_market = (marketplace or "").strip()
        clean_external = (external_id or "").strip()
        if not clean_market or not clean_external:
            raise ValueError("у лота должны быть marketplace и external_id")
        clean_price = _validate_price_nano(price_nano)
        assert clean_price is not None  # цена лота обязательна; проверка выше
        clean_filter_id = _validate_optional_filter_id(filter_id)

        with self._lock:
            connection = self._ensure_open()
            with connection:
                observed = connection.execute(
                    "SELECT generation FROM lot_observations WHERE marketplace=? AND external_id=?",
                    (clean_market, clean_external),
                ).fetchone()
                if observed:
                    if generation is not None and generation != observed["generation"]:
                        return False
                    if not self.is_new_lot(clean_market, clean_external, clean_price):
                        return False
                    connection.execute(
                        "INSERT OR IGNORE INTO seen_lots"
                        " (marketplace, external_id, price_nano, filter_id, seen_at) VALUES (?, ?, ?, ?, ?)",
                        (clean_market, clean_external, clean_price, clean_filter_id, _now_text()),
                    )
                    self._ack_observation(connection, clean_market, clean_external, clean_price, generation)
                    return True
                row = connection.execute(
                    "SELECT MIN(price_nano) AS min_price FROM seen_lots"
                    " WHERE marketplace = ? AND external_id = ?",
                    (clean_market, clean_external),
                ).fetchone()
                min_seen = row["min_price"]
                if min_seen is not None and clean_price >= int(min_seen):
                    return False
                connection.execute(
                    "INSERT INTO seen_lots"
                    " (marketplace, external_id, price_nano, filter_id, seen_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (
                        clean_market,
                        clean_external,
                        clean_price,
                        clean_filter_id,
                        _now_text(),
                    ),
                )
                return True

    def is_new_lot(self, marketplace: str, external_id: str, price_nano: int) -> bool:
        """Только проверить, новый ли это лот по ключу повтора (без записи).

        Правила — как в check_and_mark_seen: новинка — это отсутствие записи
        или цена ниже самой низкой уже замеченной цены этого лота.
        """
        clean_market = (marketplace or "").strip()
        clean_external = (external_id or "").strip()
        if not clean_market or not clean_external:
            raise ValueError("у лота должны быть marketplace и external_id")
        clean_price = _validate_price_nano(price_nano)
        assert clean_price is not None
        with self._lock:
            connection = self._ensure_open()
            observed = connection.execute(
                "SELECT price_nano, pending FROM lot_observations WHERE marketplace=? AND external_id=?",
                (clean_market, clean_external),
            ).fetchone()
            if observed:
                return clean_price < observed["price_nano"] or (
                    clean_price == observed["price_nano"] and bool(observed["pending"])
                )
            row = connection.execute(
                "SELECT MIN(price_nano) AS min_price FROM seen_lots"
                " WHERE marketplace = ? AND external_id = ?",
                (clean_market, clean_external),
            ).fetchone()
        min_seen = row["min_price"]
        return min_seen is None or clean_price < int(min_seen)

    @staticmethod
    def _deal_claim_key(marketplace: str, external_id: str, price_nano: int) -> tuple[str, str, int]:
        clean_market = (marketplace or "").strip()
        clean_external = (external_id or "").strip()
        if not clean_market or not clean_external:
            raise ValueError("у лота должны быть marketplace и external_id")
        clean_price = _validate_price_nano(price_nano)
        assert clean_price is not None
        return clean_market, clean_external, clean_price

    def claim_deal(
        self, marketplace: str, external_id: str, price_nano: int, *, owner: object
    ) -> bool:
        """Атомарно взять временное владение лотом между проверкой и отправкой.

        ``owner`` — уникальный объект вызывающего. Повторный вызов с тем же
        владельцем идемпотентен; другой владелец получает False. Блокировка
        защищает только словарь, поэтому HTTP/Telegram запросы вне неё.
        """
        key = self._deal_claim_key(marketplace, external_id, price_nano)
        with self._lock:
            current = self._deal_claims.get(key)
            if current is not None and current is not owner:
                return False
            self._deal_claims[key] = owner
            return True

    def release_deal(
        self,
        marketplace: str,
        external_id: str,
        price_nano: int,
        *,
        owner: Optional[object] = None,
    ) -> None:
        """Освободить владение; чужой владелец не может снять чужую заявку."""
        key = self._deal_claim_key(marketplace, external_id, price_nano)
        with self._lock:
            if owner is None or self._deal_claims.get(key) is owner:
                self._deal_claims.pop(key, None)

    def release_deals(self, keys, *, owner: object) -> None:
        with self._lock:
            for marketplace, external_id, price_nano in keys:
                key = self._deal_claim_key(marketplace, external_id, price_nano)
                if self._deal_claims.get(key) is owner:
                    self._deal_claims.pop(key, None)

    def is_deal_claimed(self, marketplace: str, external_id: str, price_nano: int) -> bool:
        key = self._deal_claim_key(marketplace, external_id, price_nano)
        with self._lock:
            return key in self._deal_claims

    def count_seen_lots(self) -> int:
        """Сколько событий (лот+цена) уже записано как замеченные."""
        with self._lock:
            connection = self._ensure_open()
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM seen_lots"
            ).fetchone()
        return int(row["n"])

    def is_filter_initialized(self, filter_id: int) -> bool:
        with self._lock:
            connection = self._ensure_open()
            row = connection.execute(
                "SELECT initialized FROM filters WHERE id = ?", (filter_id,)
            ).fetchone()
        return bool(row["initialized"]) if row is not None else False

    def initialize_filter(self, filter_id: int, lots: list[tuple[str, str, int]]) -> None:
        """Запомнить все лоты первичной индексации и пометить фильтр в одной транзакции."""
        clean_filter_id = _validate_optional_filter_id(filter_id)
        validated_lots: list[tuple[str, str, int]] = []
        for marketplace, external_id, price_nano in lots:
            clean_price = _validate_price_nano(price_nano)
            assert clean_price is not None
            validated_lots.append((marketplace, external_id, clean_price))
        with self._lock:
            connection = self._ensure_open()
            with connection:
                for marketplace, external_id, clean_price in validated_lots:
                    connection.execute(
                        "INSERT OR IGNORE INTO seen_lots"
                        " (marketplace, external_id, price_nano, filter_id, seen_at)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (marketplace, external_id, clean_price, clean_filter_id, _now_text()),
                    )
                connection.execute(
                    "UPDATE filters SET initialized = 1 WHERE id = ?", (clean_filter_id,)
                )

    def mark_sent(
        self,
        *,
        marketplace: str,
        external_id: str,
        price_nano: int,
        sent_at_epoch: int,
        filter_id: Optional[int] = None,
        generation: Optional[int] = None,
    ) -> None:
        """Сохранить факт успешной отправки и обновить минимум замеченной цены.

        Обе записи делаются в ОДНОЙ транзакции SQLite: либо отправка и новизна
        зафиксировались вместе, либо (при сбое) не зафиксировались вовсе.
        Вызывать только после того, как Telegram принял уведомление.
        """
        clean_market = (marketplace or "").strip()
        clean_external = (external_id or "").strip()
        if not clean_market or not clean_external:
            raise ValueError("у лота должны быть marketplace и external_id")
        clean_price = _validate_price_nano(price_nano)
        assert clean_price is not None
        clean_filter_id = _validate_optional_filter_id(filter_id)
        clean_sent_at = _validate_sqlite_integer(sent_at_epoch, "sent_at_epoch")
        with self._lock:
            connection = self._ensure_open()
            with connection:
                connection.execute(
                    "INSERT OR REPLACE INTO sent_notifications"
                    " (marketplace, external_id, price_nano, sent_at) VALUES (?, ?, ?, ?)",
                    (clean_market, clean_external, clean_price, clean_sent_at),
                )
                # Та же цена в seen_lots -> MIN(price_nano) по лоту понижается:
                # повторная цена или более высокая снова не станут «новыми».
                connection.execute(
                    "INSERT OR IGNORE INTO seen_lots"
                    " (marketplace, external_id, price_nano, filter_id, seen_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (clean_market, clean_external, clean_price, clean_filter_id, _now_text()),
                )
                connection.execute(
                    "INSERT INTO notification_deliveries (sent_at) VALUES (?)", (clean_sent_at,),
                )
                self._ack_observation(connection, clean_market, clean_external, clean_price, generation)

    def is_sent(self, marketplace: str, external_id: str, price_nano: int) -> bool:
        with self._lock:
            connection = self._ensure_open()
            observed = connection.execute(
                "SELECT price_nano, pending FROM lot_observations WHERE marketplace=? AND external_id=?",
                (marketplace, external_id),
            ).fetchone()
            if observed and price_nano == observed["price_nano"] and observed["pending"]:
                return False
            row = connection.execute(
                "SELECT 1 FROM sent_notifications WHERE marketplace = ? AND external_id = ?"
                " AND price_nano = ?", (marketplace, external_id, price_nano)
            ).fetchone()
        return row is not None

    def count_sent_since(self, since_epoch: int) -> int:
        with self._lock:
            connection = self._ensure_open()
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM notification_deliveries WHERE sent_at >= ?", (since_epoch,)
            ).fetchone()
        return int(row["n"])

    # -- кэш цветов моделей ---------------------------------------------------------

    def get_cached_model_color(
        self, collection: str, model: str
    ) -> Optional[tuple[int, int, int]]:
        """Доминирующий цвет модели из кэша или None (сравнение без регистра)."""
        clean_collection = (collection or "").strip()
        clean_model = (model or "").strip()
        if not clean_collection or not clean_model:
            return None
        with self._lock:
            connection = self._ensure_open()
            row = connection.execute(
                "SELECT r, g, b FROM model_colors"
                " WHERE collection = ? COLLATE NOCASE AND model = ? COLLATE NOCASE",
                (clean_collection, clean_model),
            ).fetchone()
        if row is None:
            return None
        return int(row["r"]), int(row["g"]), int(row["b"])

    def set_cached_model_color(
        self, collection: str, model: str, rgb: tuple[int, int, int]
    ) -> tuple[int, int, int]:
        """Сохранить (или обновить) доминирующий цвет модели в кэше."""
        if not isinstance(collection, str) or not collection.strip():
            raise ValueError("коллекция обязательна для кэша цвета модели")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("модель обязательна для кэша цвета модели")
        clean_collection = collection.strip()
        clean_model = model.strip()
        r, g, b = _validate_rgb_triple(rgb)
        with self._lock:
            connection = self._ensure_open()
            with connection:
                connection.execute(
                    "INSERT INTO model_colors (collection, model, r, g, b, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(collection, model) DO UPDATE SET"
                    " r = excluded.r, g = excluded.g, b = excluded.b,"
                    " updated_at = excluded.updated_at",
                    (clean_collection, clean_model, r, g, b, _now_text()),
                )
        return r, g, b

    def count_model_colors(self) -> int:
        """Сколько моделей уже лежит в кэше цветов."""
        with self._lock:
            connection = self._ensure_open()
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM model_colors"
            ).fetchone()
        return int(row["n"])

    # -- правила сканера ------------------------------------------------------------

    def add_scan_rule(
        self,
        collection: str,
        *,
        markets: tuple[str, ...] | list[str] = ("PORTALS",),
        max_price_nano: Optional[int] = None,
        require_monochrome: bool = False,
        require_rare_model: bool = False,
        require_nice_number: bool = False,
        require_dark_backdrop: bool = False,
        min_discount_model_pct: Union[Decimal, int, str, None] = None,
        enabled: bool = True,
    ) -> SavedScanRule:
        """Сохранить правило сканера и вернуть его с id и created_at."""
        if not isinstance(collection, str) or not collection.strip():
            raise ValueError("коллекция правила сканера обязательна и не должна быть пустой")
        clean_collection = collection.strip()
        clean_markets = normalize_scan_markets(markets)
        clean_price = _validate_price_nano(max_price_nano)
        for flag_name, flag_value in (
            ("require_monochrome", require_monochrome),
            ("require_rare_model", require_rare_model),
            ("require_nice_number", require_nice_number),
            ("require_dark_backdrop", require_dark_backdrop),
            ("enabled", enabled),
        ):
            if not isinstance(flag_value, bool):
                raise ValueError(f"{flag_name} должно быть логическим значением")
        discount = (
            None
            if min_discount_model_pct is None
            else _to_decimal_discount(min_discount_model_pct)
        )
        created_at = _now_text()
        with self._lock:
            connection = self._ensure_open()
            with connection:
                cursor = connection.execute(
                    "INSERT INTO scan_rules"
                    " (collection, markets, max_price_nano, require_monochrome,"
                    "  require_rare_model, require_nice_number, require_dark_backdrop,"
                    "  min_discount_model_pct, enabled, initialized, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                    (
                        clean_collection,
                        json.dumps(clean_markets),
                        clean_price,
                        int(require_monochrome),
                        int(require_rare_model),
                        int(require_nice_number),
                        int(require_dark_backdrop),
                        None
                        if discount is None
                        else _percent_to_storage_text(discount),
                        int(enabled),
                        created_at,
                    ),
                )
                rule_id = int(cursor.lastrowid)
        return SavedScanRule(
            id=rule_id,
            collection=clean_collection,
            markets=clean_markets,
            max_price_nano=clean_price,
            require_monochrome=require_monochrome,
            require_rare_model=require_rare_model,
            require_nice_number=require_nice_number,
            require_dark_backdrop=require_dark_backdrop,
            min_discount_model_pct=discount,
            enabled=enabled,
            initialized=False,
            created_at=created_at,
        )

    def list_scan_rules(self, *, enabled_only: bool = False) -> list[SavedScanRule]:
        """Все правила сканера по возрастанию id (или только включённые)."""
        with self._lock:
            connection = self._ensure_open()
            if enabled_only:
                rows = connection.execute(
                    "SELECT * FROM scan_rules WHERE enabled = 1 ORDER BY id ASC"
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM scan_rules ORDER BY id ASC"
                ).fetchall()
        return [self._row_to_scan_rule(row) for row in rows]

    def get_scan_rule(self, rule_id: int) -> Optional[SavedScanRule]:
        """Одно правило сканера по id или None, если такого нет."""
        clean_id = _validate_sqlite_integer(rule_id, "scan_rule_id")
        with self._lock:
            connection = self._ensure_open()
            row = connection.execute(
                "SELECT * FROM scan_rules WHERE id = ?", (clean_id,)
            ).fetchone()
        return self._row_to_scan_rule(row) if row is not None else None

    def delete_scan_rule(self, rule_id: int) -> bool:
        """Удалить правило сканера по id. True — удалено, False — не было."""
        clean_id = _validate_sqlite_integer(rule_id, "scan_rule_id")
        with self._lock:
            connection = self._ensure_open()
            with connection:
                cursor = connection.execute(
                    "DELETE FROM scan_rules WHERE id = ?", (clean_id,)
                )
                return cursor.rowcount > 0

    def set_scan_rule_enabled(self, rule_id: int, enabled: bool) -> bool:
        """Включить/выключить правило. False — такого правила нет."""
        clean_id = _validate_sqlite_integer(rule_id, "scan_rule_id")
        if not isinstance(enabled, bool):
            raise ValueError("enabled должно быть логическим значением")
        with self._lock:
            connection = self._ensure_open()
            with connection:
                cursor = connection.execute(
                    "UPDATE scan_rules SET enabled = ? WHERE id = ?",
                    (int(enabled), clean_id),
                )
                return cursor.rowcount > 0

    def count_scan_rules(self) -> int:
        """Сколько правил сканера сохранено."""
        with self._lock:
            connection = self._ensure_open()
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM scan_rules"
            ).fetchone()
        return int(row["n"])

    def is_scan_rule_initialized(self, rule_id: int) -> bool:
        clean_id = _validate_sqlite_integer(rule_id, "scan_rule_id")
        with self._lock:
            connection = self._ensure_open()
            row = connection.execute(
                "SELECT initialized FROM scan_rules WHERE id = ?", (clean_id,)
            ).fetchone()
        return bool(row["initialized"]) if row is not None else False

    def initialize_scan_rule(
        self, rule_id: int, lots: list[tuple[str, str, int]]
    ) -> None:
        """Запомнить лоты первичной индексации правила и пометить его одним шагом."""
        clean_id = _validate_sqlite_integer(rule_id, "scan_rule_id")
        validated_lots: list[tuple[str, str, int]] = []
        for marketplace, external_id, price_nano in lots:
            clean_price = _validate_price_nano(price_nano)
            assert clean_price is not None
            validated_lots.append((marketplace, external_id, clean_price))
        with self._lock:
            connection = self._ensure_open()
            with connection:
                for marketplace, external_id, clean_price in validated_lots:
                    connection.execute(
                        "INSERT OR IGNORE INTO seen_lots"
                        " (marketplace, external_id, price_nano, filter_id, seen_at)"
                        " VALUES (?, ?, ?, NULL, ?)",
                        (marketplace, external_id, clean_price, _now_text()),
                    )
                connection.execute(
                    "UPDATE scan_rules SET initialized = 1 WHERE id = ?", (clean_id,)
                )

    # -- каталог монохрома @gifts_monochrome -------------------------------------------

    def upsert_monochrome_combo(
        self,
        collection: str,
        model: Optional[str],
        backdrop: Optional[str],
        *,
        source_channel: str = "@gifts_monochrome",
        post_id: Optional[int] = None,
    ) -> bool:
        """Добавить пару в каталог или обновить существующую (seen_count += 1).

        Возвращает True, если пара новая, False — если уже была. Ключ —
        нормализованная тройка; неизвестная модель/фон становятся пустым
        ключом (''), а отображаемое название — None. Цены не хранятся.
        """
        if not isinstance(collection, str) or not collection.strip():
            raise ValueError("коллекция монохром-пары обязательна")
        clean_collection = " ".join(collection.split())
        clean_model = (
            " ".join(str(model).split()) if model is not None else None
        )
        clean_backdrop = (
            " ".join(str(backdrop).split()) if backdrop is not None else None
        )
        collection_key = normalize_monochrome_key(clean_collection) or ""
        model_key = normalize_monochrome_key(clean_model) or ""
        backdrop_key = normalize_monochrome_key(clean_backdrop) or ""
        clean_source = (
            source_channel.strip() if isinstance(source_channel, str) else ""
        ) or "@gifts_monochrome"
        clean_post_id = (
            None
            if post_id is None
            else _validate_sqlite_integer(post_id, "last_post_id")
        )
        updated_at = _now_text()
        with self._lock:
            connection = self._ensure_open()
            with connection:
                existing = connection.execute(
                    "SELECT seen_count FROM monochrome_combos"
                    " WHERE collection_key = ? AND model_key = ? AND backdrop_key = ?",
                    (collection_key, model_key, backdrop_key),
                ).fetchone()
                if existing is None:
                    connection.execute(
                        "INSERT INTO monochrome_combos"
                        " (collection_key, model_key, backdrop_key, collection, model,"
                        "  backdrop, source_channel, seen_count, last_post_id, updated_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                        (
                            collection_key,
                            model_key,
                            backdrop_key,
                            clean_collection,
                            clean_model,
                            clean_backdrop,
                            clean_source,
                            clean_post_id,
                            updated_at,
                        ),
                    )
                    return True
                connection.execute(
                    "UPDATE monochrome_combos SET collection = ?, model = ?,"
                    " backdrop = ?, source_channel = ?, seen_count = seen_count + 1,"
                    " last_post_id = ?, updated_at = ?"
                    " WHERE collection_key = ? AND model_key = ? AND backdrop_key = ?",
                    (
                        clean_collection,
                        clean_model,
                        clean_backdrop,
                        clean_source,
                        clean_post_id,
                        updated_at,
                        collection_key,
                        model_key,
                        backdrop_key,
                    ),
                )
                return False

    def find_monochrome_combo(
        self,
        *,
        collection_key: Optional[str],
        model_key: Optional[str],
        backdrop_key: Optional[str],
    ) -> Optional[MonochromeCombo]:
        """Найти пару по нормализованному ключу или None."""
        if collection_key is None:
            return None
        with self._lock:
            connection = self._ensure_open()
            row = connection.execute(
                "SELECT * FROM monochrome_combos"
                " WHERE collection_key = ? AND model_key = ? AND backdrop_key = ?",
                (
                    normalize_monochrome_key(collection_key) or "",
                    normalize_monochrome_key(model_key) or "",
                    normalize_monochrome_key(backdrop_key) or "",
                ),
            ).fetchone()
        return self._row_to_monochrome_combo(row) if row is not None else None

    def count_monochrome_combos(self) -> int:
        """Сколько пар лежит в каталоге @gifts_monochrome."""
        with self._lock:
            connection = self._ensure_open()
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM monochrome_combos"
            ).fetchone()
        return int(row["n"])

    def get_monochrome_sync_state(self) -> MonochromeSyncState:
        """Курсор последней синхронизации (None, если обхода ещё не было)."""
        with self._lock:
            connection = self._ensure_open()
            row = connection.execute(
                "SELECT newest_post_id, oldest_post_id FROM monochrome_sync_state"
                " WHERE id = 1"
            ).fetchone()
        if row is None:
            return MonochromeSyncState(newest_post_id=None, oldest_post_id=None)
        return MonochromeSyncState(
            newest_post_id=(
                int(row["newest_post_id"])
                if row["newest_post_id"] is not None
                else None
            ),
            oldest_post_id=(
                int(row["oldest_post_id"])
                if row["oldest_post_id"] is not None
                else None
            ),
        )

    def set_monochrome_sync_state(
        self,
        *,
        newest_post_id: Optional[int] = None,
        oldest_post_id: Optional[int] = None,
    ) -> None:
        """Обновить курсор синхронизации (одна строка id = 1)."""
        clean_newest = (
            None
            if newest_post_id is None
            else _validate_sqlite_integer(newest_post_id, "newest_post_id")
        )
        clean_oldest = (
            None
            if oldest_post_id is None
            else _validate_sqlite_integer(oldest_post_id, "oldest_post_id")
        )
        updated_at = _now_text()
        with self._lock:
            connection = self._ensure_open()
            with connection:
                connection.execute(
                    "INSERT INTO monochrome_sync_state (id, newest_post_id, oldest_post_id, updated_at)"
                    " VALUES (1, ?, ?, ?)"
                    " ON CONFLICT(id) DO UPDATE SET"
                    " newest_post_id = excluded.newest_post_id,"
                    " oldest_post_id = excluded.oldest_post_id,"
                    " updated_at = excluded.updated_at",
                    (clean_newest, clean_oldest, updated_at),
                )

    # -- helpers -------------------------------------------------------------------

    @staticmethod
    def _row_to_monochrome_combo(row: sqlite3.Row) -> MonochromeCombo:
        return MonochromeCombo(
            collection=row["collection"],
            model=row["model"],
            backdrop=row["backdrop"],
            collection_key=row["collection_key"],
            model_key=row["model_key"],
            backdrop_key=row["backdrop_key"],
            source_channel=row["source_channel"],
            seen_count=int(row["seen_count"]),
            last_post_id=(
                int(row["last_post_id"]) if row["last_post_id"] is not None else None
            ),
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_scan_rule(row: sqlite3.Row) -> SavedScanRule:
        discount_raw = row["min_discount_model_pct"]
        return SavedScanRule(
            id=int(row["id"]),
            collection=row["collection"],
            markets=normalize_scan_markets(json.loads(row["markets"])),
            max_price_nano=(
                int(row["max_price_nano"])
                if row["max_price_nano"] is not None
                else None
            ),
            require_monochrome=bool(row["require_monochrome"]),
            require_rare_model=bool(row["require_rare_model"]),
            require_nice_number=bool(row["require_nice_number"]),
            require_dark_backdrop=bool(row["require_dark_backdrop"]),
            min_discount_model_pct=(
                Decimal(str(discount_raw)) if discount_raw is not None else None
            ),
            enabled=bool(row["enabled"]),
            initialized=bool(row["initialized"]),
            created_at=row["created_at"],
        )

    @staticmethod
    def _row_to_filter(row: sqlite3.Row) -> SavedFilter:
        return SavedFilter(
            id=int(row["id"]),
            collection=row["collection"],
            model=row["model"],
            backdrop=row["backdrop"],
            max_price_nano=(
                int(row["max_price_nano"])
                if row["max_price_nano"] is not None
                else None
            ),
            # Строка из базы -> Decimal напрямую: точно, без float.
            min_diff_percent=Decimal(str(row["min_diff_percent"])),
            created_at=row["created_at"],
            initialized=bool(row["initialized"]),
        )
