"""Разовая догрузка каталога монохрома из открытого канала @gifts_monochrome.

Запуск из папки проекта:

    python -m bot.scripts.sync_monochrome --pages 20

Страницы обхода ограничены (по умолчанию 20, максимум --max-pages): это
защита от случайного обхода всей истории канала. Между страницами — пауза,
лимит размера ответа, таймаут и проверка адреса (только https://t.me/s/
gifts_monochrome). Цены из канала (часто GRAM) не сохраняются.

Курсор последней синхронизации лежит в базе: при уже заполненном курсоре
один запуск догружает только новые посты (первая страница), а при пустом —
идёт от свежих постов в глубь истории на --pages страниц. Флаг --backfill
отдельно докачивает старую историю от самой старой уже виденной записи
вглубь порциями по --pages страниц, не затирая курсор свежих постов.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bot.services.monochrome_catalog import (  # noqa: E402
    CHANNEL_URL,
    DEFAULT_MAX_PAGES,
    MonochromeSyncer,
)
from bot.storage.database import DEFAULT_DB_PATH, FilterStorage  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Догрузить пары (коллекция, модель, фон) из открытого канала "
            f"{CHANNEL_URL} в SQLite. Цены канала не сохраняются."
        )
    )
    parser.add_argument(
        "--pages",
        type=int,
        default=DEFAULT_MAX_PAGES,
        help=(
            "сколько страниц обойти за один запуск "
            f"(по умолчанию {DEFAULT_MAX_PAGES})"
        ),
    )
    parser.add_argument(
        "--backfill",
        action="store_true",
        help=(
            "докачать старую историю: начать с самой старой уже виденной "
            "записи в курсоре и идти вглубь --pages страницами за запуск"
        ),
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=200,
        help="жёсткий потолок страниц за один запуск (по умолчанию 200)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.75,
        help="пауза между страницами в секундах (по умолчанию 0.75)",
    )
    parser.add_argument(
        "--db",
        type=str,
        default=str(DEFAULT_DB_PATH),
        help=f"путь к базе SQLite (по умолчанию {DEFAULT_DB_PATH})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    pages = args.pages
    if pages < 1:
        print("Ошибка: --pages должен быть не меньше 1.")
        return 2
    if pages > args.max_pages:
        print(
            f"Ошибка: --pages {pages} больше потолка --max-pages {args.max_pages}. "
            "За один запуск столько страниц не догружаем."
        )
        return 2
    if args.delay < 0:
        print("Ошибка: --delay не может быть отрицательным.")
        return 2
    storage = FilterStorage(Path(args.db))
    try:
        syncer = MonochromeSyncer(storage, page_delay_seconds=args.delay, max_pages=pages)
        summary = syncer.sync(backfill=args.backfill)
    except (OSError, ValueError) as exc:
        print(f"Не удалось догрузить канал: {exc}")
        return 1
    finally:
        storage.close()
    print(
        "Каталог @gifts_monochrome: страниц {pages}, постов {posts}, "
        "пар встречено {combos}, новых пар {added}, обновлено {updated}; "
        "последний пост {last}, причина остановки: {reason}".format(
            pages=summary.pages,
            posts=summary.posts_seen,
            combos=summary.combos_seen,
            added=summary.combos_added,
            updated=summary.combos_updated,
            last=summary.oldest_post_id,
            reason=summary.stopped_reason,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
