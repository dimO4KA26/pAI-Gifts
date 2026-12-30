"""Проверки SQLite-хранилища фильтров (задача 7): bot/storage/.

Без Telegram и сети: временная база через tmp_path. Проверяются сохранение
после перезапуска (закрытие и повторное открытие), лимит 5 фильтров,
удаление и ключ повтора замеченных лотов (marketplace + external_id + цена):
повтор с той же или большей ценой не проходит, снижение цены — новое событие.
"""

import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

from bot.storage.database import (
    MAX_FILTERS,
    SQLITE_MAX_INT,
    FilterStorage,
    PriceTooLargeError,
    TooManyFiltersError,
)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "data" / "bot.db"


@pytest.fixture
def storage(db_path: Path):
    store = FilterStorage(db_path)
    yield store
    store.close()


def reopen(db_path: Path) -> FilterStorage:
    """Имитация перезапуска бота: новое соединение с той же базой."""
    return FilterStorage(db_path)


class TestAddAndList:
    def test_add_full_filter_roundtrip(self, storage: FilterStorage) -> None:
        saved = storage.add_filter(
            "Xmas Stocking",
            model="Snow",
            backdrop="Red",
            max_price_nano=10_500_000_000,
            min_diff_percent=Decimal("15"),
        )
        assert saved.id == 1
        assert saved.collection == "Xmas Stocking"
        assert saved.model == "Snow"
        assert saved.backdrop == "Red"
        assert saved.max_price_nano == 10_500_000_000
        assert saved.min_diff_percent == Decimal("15")
        assert saved.created_at  # время сохранения заполнено

        listed = storage.list_filters()
        assert len(listed) == 1
        assert listed[0] == saved

    def test_defaults_minimal_filter(self, storage: FilterStorage) -> None:
        saved = storage.add_filter("Xmas Stocking")
        assert saved.model is None
        assert saved.backdrop is None
        assert saved.max_price_nano is None
        assert saved.min_diff_percent == Decimal("10")
        assert saved.min_diff_percent_text == "10"

    def test_ids_increase_and_list_ordered(self, storage: FilterStorage) -> None:
        first = storage.add_filter("Xmas Stocking")
        second = storage.add_filter("Lol Pop")
        assert second.id == first.id + 1
        assert [item.id for item in storage.list_filters()] == [first.id, second.id]

    def test_percent_stored_as_exact_text(self, storage: FilterStorage, db_path: Path) -> None:
        # Процент хранится строкой точного Decimal — без float и без потерь.
        storage.add_filter("Xmas Stocking", min_diff_percent=Decimal("12.50"))
        storage.close()
        raw = sqlite3.connect(str(db_path)).execute(
            "SELECT min_diff_percent FROM filters WHERE id = 1"
        ).fetchone()
        assert raw is not None
        assert isinstance(raw[0], str)
        assert raw[0] == "12.5"

        store = reopen(db_path)
        try:
            loaded = store.list_filters()[0]
        finally:
            store.close()
        assert loaded.min_diff_percent == Decimal("12.5")
        assert isinstance(loaded.min_diff_percent, Decimal)

    def test_empty_collection_rejected(self, storage: FilterStorage) -> None:
        with pytest.raises(ValueError):
            storage.add_filter("   ")
        assert storage.count_filters() == 0

    def test_bad_percent_rejected(self, storage: FilterStorage) -> None:
        for bad in (Decimal("0"), Decimal("100"), Decimal("-5")):
            with pytest.raises(ValueError):
                storage.add_filter("Xmas Stocking", min_diff_percent=bad)
        assert storage.count_filters() == 0

    def test_bool_price_rejected(self, storage: FilterStorage) -> None:
        with pytest.raises(ValueError):
            storage.add_filter("Xmas Stocking", max_price_nano=True)  # type: ignore[arg-type]
        assert storage.count_filters() == 0


class TestPersistence:
    def test_filters_survive_reopen(self, db_path: Path) -> None:
        store = FilterStorage(db_path)
        saved = store.add_filter(
            "Xmas Stocking",
            model="Snow",
            max_price_nano=10_500_000_000,
            min_diff_percent=Decimal("25"),
        )
        store.close()

        reopened = reopen(db_path)
        try:
            listed = reopened.list_filters()
            assert listed == [saved]
            assert reopened.get_filter(saved.id) == saved
            assert reopened.count_filters() == 1
        finally:
            reopened.close()

    def test_data_directory_created_automatically(self, tmp_path: Path) -> None:
        # Папки data/ ещё нет — хранилище создаёт её само.
        path = tmp_path / "data" / "bot.db"
        assert not path.parent.exists()
        store = FilterStorage(path)
        try:
            assert path.parent.is_dir()
            assert path.exists()
        finally:
            store.close()

    def test_operations_after_close_rejected(self, db_path: Path) -> None:
        store = FilterStorage(db_path)
        store.close()
        store.close()  # повторное закрытие безопасно
        with pytest.raises(ValueError):
            store.list_filters()
        with pytest.raises(ValueError):
            store.add_filter("Xmas Stocking")


class TestLimit:
    def test_max_five_filters(self, storage: FilterStorage) -> None:
        for _ in range(MAX_FILTERS):
            storage.add_filter("Xmas Stocking")
        assert storage.count_filters() == MAX_FILTERS == 5

        with pytest.raises(TooManyFiltersError):
            storage.add_filter("Xmas Stocking")
        assert storage.count_filters() == MAX_FILTERS

    def test_delete_frees_slot(self, storage: FilterStorage) -> None:
        ids = [storage.add_filter("Xmas Stocking").id for _ in range(MAX_FILTERS)]
        assert storage.delete_filter(ids[0]) is True
        # После удаления снова можно добавить (новый id не переиспользуется).
        new_saved = storage.add_filter("Lol Pop")
        assert new_saved.id > ids[-1]
        assert storage.count_filters() == MAX_FILTERS


class TestDeleteAndGet:
    def test_delete_existing(self, storage: FilterStorage) -> None:
        saved = storage.add_filter("Xmas Stocking", model="Snow")
        assert storage.delete_filter(saved.id) is True
        assert storage.get_filter(saved.id) is None
        assert storage.list_filters() == []
        # Повторное удаление того же id — честное False, без ошибки.
        assert storage.delete_filter(saved.id) is False

    def test_delete_missing(self, storage: FilterStorage) -> None:
        assert storage.delete_filter(999) is False

    def test_get_missing(self, storage: FilterStorage) -> None:
        assert storage.get_filter(999) is None


class TestSeenLots:
    def mark(self, storage: FilterStorage, price: int, *, filter_id: int = 1,
             marketplace: str = "MRKT", external_id: str = "lot-1") -> bool:
        return storage.check_and_mark_seen(
            filter_id=filter_id,
            marketplace=marketplace,
            external_id=external_id,
            price_nano=price,
        )

    def test_first_seen_true_repeat_false(self, storage: FilterStorage) -> None:
        assert self.mark(storage, 8_000_000_000) is True
        assert self.mark(storage, 8_000_000_000) is False
        assert storage.count_seen_lots() == 1

    def test_higher_price_is_repeat_lower_is_new(self, storage: FilterStorage) -> None:
        ton = 1_000_000_000
        assert self.mark(storage, 10 * ton) is True
        assert self.mark(storage, 11 * ton) is False  # выше замеченной — повтор
        assert self.mark(storage, 10 * ton) is False  # та же цена — повтор
        assert self.mark(storage, 9 * ton) is True    # снижение — новое событие
        assert self.mark(storage, 9 * ton) is False
        # Выше уже самой низкой замеченной (9) — снова не новое.
        assert self.mark(storage, 9_500_000_000) is False
        assert self.mark(storage, 8 * ton) is True    # ещё ниже — снова новое
        assert storage.count_seen_lots() == 3

    def test_other_marketplace_is_other_lot(self, storage: FilterStorage) -> None:
        ton = 1_000_000_000
        assert self.mark(storage, 8 * ton, marketplace="MRKT", external_id="same") is True
        assert self.mark(storage, 8 * ton, marketplace="THERMOS", external_id="same") is True
        assert self.mark(storage, 8 * ton, marketplace="MRKT", external_id="other") is True
        assert storage.count_seen_lots() == 3

    def test_repeat_key_independent_of_filter(self, storage: FilterStorage) -> None:
        # Ключ повтора — marketplace + external_id + цена (без filter_id):
        # тот же лот не проходит повторно и под другим фильтром.
        ton = 1_000_000_000
        assert self.mark(storage, 8 * ton, filter_id=1) is True
        assert self.mark(storage, 8 * ton, filter_id=2) is False

    def test_seen_survives_reopen(self, db_path: Path) -> None:
        ton = 1_000_000_000
        store = FilterStorage(db_path)
        assert self.mark(store, 8 * ton) is True
        store.close()

        reopened = reopen(db_path)
        try:
            assert self.mark(reopened, 8 * ton) is False
            assert self.mark(reopened, 9 * ton) is False
            assert self.mark(reopened, 7 * ton) is True
            assert reopened.count_seen_lots() == 2
        finally:
            reopened.close()

    def test_is_new_lot_does_not_write(self, storage: FilterStorage) -> None:
        ton = 1_000_000_000
        assert storage.is_new_lot("MRKT", "lot-1", 8 * ton) is True
        assert storage.is_new_lot("MRKT", "lot-1", 8 * ton) is True  # не записалось
        assert storage.count_seen_lots() == 0
        assert self.mark(storage, 8 * ton) is True
        assert storage.is_new_lot("MRKT", "lot-1", 8 * ton) is False
        assert storage.is_new_lot("MRKT", "lot-1", 7 * ton) is True
        assert storage.is_new_lot("MRKT", "lot-1", 9 * ton) is False


class TestSQLiteIntegerBoundAndTransactions:
    def test_price_above_signed_64_bit_is_clear_error(self, storage: FilterStorage) -> None:
        with pytest.raises(PriceTooLargeError, match="слишком большая"):
            storage.add_filter("Xmas Stocking", max_price_nano=SQLITE_MAX_INT + 1)
        assert storage.count_filters() == 0

        # Граница включительно записывается без OverflowError.
        saved = storage.add_filter("Xmas Stocking", max_price_nano=SQLITE_MAX_INT)
        assert saved.max_price_nano == SQLITE_MAX_INT

    def test_mark_sent_rejects_huge_price_before_writing(self, storage: FilterStorage) -> None:
        with pytest.raises(PriceTooLargeError):
            storage.mark_sent(
                marketplace="MRKT",
                external_id="too-expensive",
                price_nano=SQLITE_MAX_INT + 1,
                sent_at_epoch=1,
            )
        assert storage.count_sent_since(0) == 0
        assert storage.count_seen_lots() == 0

    def test_sent_and_seen_are_written_in_one_transaction(
        self, storage: FilterStorage
    ) -> None:
        # Принудительно роняем вторую запись: первая должна откатиться.
        storage._connection.execute(  # noqa: SLF001 — тест транзакции
            "CREATE TRIGGER fail_seen_insert BEFORE INSERT ON seen_lots "
            "BEGIN SELECT RAISE(ABORT, 'forced seen failure'); END"
        )
        storage._connection.commit()  # noqa: SLF001
        with pytest.raises(sqlite3.IntegrityError):
            storage.mark_sent(
                marketplace="MRKT",
                external_id="atomic-lot",
                price_nano=6_000_000_000,
                sent_at_epoch=1,
                filter_id=1,
            )
        assert storage.is_sent("MRKT", "atomic-lot", 6_000_000_000) is False
        assert storage.is_new_lot("MRKT", "atomic-lot", 6_000_000_000) is True
