"""Общие помощники тестов веб-слоя: подпись initData и сборка служб без сети."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from bot.services.filter_service import FilterService
from bot.services.gift_service import GiftService
from bot.services.notification_service import NotificationService
from bot.storage.database import FilterStorage

BOT_TOKEN = "123456:TEST-TOKEN-NOT-REAL"
OWNER_ID = 4242
NOW = 1_800_000_000  # фиксированное «сейчас» в секундах Unix


def sign_init_data(
    fields: dict[str, str],
    *,
    token: str = BOT_TOKEN,
) -> str:
    """Собрать initData с валидной подписью по официальной схеме WebApp."""
    data_check_string = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    digest = hmac.new(secret, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    parts = [f"{key}={quote(value, safe='')}" for key, value in fields.items()]
    parts.append(f"hash={digest}")
    return "&".join(parts)


def owner_init_data(*, auth_date: int = NOW, user_id: int = OWNER_ID) -> str:
    user = json.dumps({"id": user_id, "first_name": "Owner"}, separators=(",", ":"))
    return sign_init_data({"auth_date": str(auth_date), "user": user, "query_id": "AAH"})


def build_services(tmp_path: Path, source, *, with_notifications: bool = True):
    """Реальные службы поверх фейкового источника и временной SQLite-базы."""
    storage = FilterStorage(tmp_path / "bot.db")
    gift = GiftService(source)
    filters = FilterService(source, storage)
    notifications = None
    if with_notifications:
        notifications = NotificationService(
            source, storage, sender=None, owner_id=OWNER_ID
        )
    return storage, gift, filters, notifications


def optional_text(value: Optional[str]) -> str:
    return value or ""
