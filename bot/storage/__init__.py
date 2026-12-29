"""Хранение данных (storage): база SQLite и работа с ней.

Файлы базы лежат в папке data/ и не попадают в репозиторий (см. .gitignore).
Задача 7: сохранённые фильтры выгодных лотов и уже замеченные лоты
(чтобы один и тот же лот не показывался повторно).
"""

from bot.storage.database import (
    DEFAULT_DB_PATH,
    DEFAULT_MIN_DIFF_PERCENT,
    MAX_FILTERS,
    FilterStorage,
    SavedFilter,
    TooManyFiltersError,
)

__all__ = [
    "DEFAULT_DB_PATH",
    "DEFAULT_MIN_DIFF_PERCENT",
    "MAX_FILTERS",
    "FilterStorage",
    "SavedFilter",
    "TooManyFiltersError",
]
