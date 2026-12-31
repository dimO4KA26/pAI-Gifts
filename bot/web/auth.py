"""Проверка initData Telegram Mini App (официальная схема WebApp).

Схема (core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app):
- строка initData — query-string; поле ``hash`` — подпись;
- data_check_string = все поля кроме hash, отсортированы по имени, «ключ=значение»
  через перевод строки;
- secret_key = HMAC-SHA256(key=b"WebAppData", msg=BOT_TOKEN);
- подпись = HMAC-SHA256(key=secret_key, msg=data_check_string) в hex;
- сравнение — hmac.compare_digest.

Дополнительно: auth_date не старше 24 часов и не в будущем больше чем на 5 минут;
поле user — JSON-объект с user.id, который является настоящим положительным
целым (не bool) и строго равен OWNER_ID.

Ошибки: AuthError со статусом 401 (нет/битые/подделанные/устаревшие данные) или
403 (чужой пользователь). Текст ошибки не содержит токена и трассировок.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Optional
from urllib.parse import parse_qsl

AUTH_HEADER = "X-Telegram-Init-Data"
MAX_AGE_SECONDS = 24 * 60 * 60
FUTURE_SKEW_SECONDS = 5 * 60
MAX_INIT_DATA_LENGTH = 8192
MAX_FIELDS = 50

_AUTH_DATE_PATTERN = re.compile(r"^\d{1,12}$")


class AuthError(Exception):
    """Ошибка авторизации с HTTP-статусом (401 или 403) и безопасным текстом."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _secret_key(bot_token: str) -> bytes:
    return hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()


def validate_init_data(
    init_data: Optional[str],
    *,
    bot_token: str,
    owner_id: int,
    now: float,
) -> int:
    """Проверить initData и вернуть user.id владельца. Иначе AuthError."""
    if not isinstance(init_data, str) or not init_data.strip():
        raise AuthError(401, "нет данных авторизации Telegram: откройте интерфейс из бота")
    if len(init_data) > MAX_INIT_DATA_LENGTH:
        raise AuthError(401, "данные авторизации Telegram слишком большие")

    try:
        pairs = parse_qsl(
            init_data, keep_blank_values=True, strict_parsing=False, max_num_fields=MAX_FIELDS
        )
    except ValueError:
        raise AuthError(401, "данные авторизации Telegram не разобрать") from None
    names = [name for name, _value in pairs]
    if len(names) != len(set(names)):
        raise AuthError(401, "данные авторизации Telegram содержат повторяющиеся поля")

    fields = dict(pairs)
    received = fields.pop("hash", None)
    if not received:
        raise AuthError(401, "в данных авторизации нет подписи")

    data_check_string = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    expected = hmac.new(
        _secret_key(bot_token), data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected.encode("ascii"), received.lower().encode("utf-8", "replace")):
        raise AuthError(401, "подпись данных Telegram не совпадает")

    auth_date_text = fields.get("auth_date", "")
    if not _AUTH_DATE_PATTERN.fullmatch(auth_date_text):
        raise AuthError(401, "в данных авторизации нет корректной даты auth_date")
    auth_date = int(auth_date_text)
    if now - auth_date > MAX_AGE_SECONDS:
        raise AuthError(401, "данные авторизации устарели: откройте интерфейс заново из бота")
    if auth_date - now > FUTURE_SKEW_SECONDS:
        raise AuthError(401, "дата в данных авторизации из будущего")

    try:
        user = json.loads(fields.get("user", ""))
    except (ValueError, TypeError):
        raise AuthError(401, "в данных авторизации нет пользователя") from None
    if not isinstance(user, dict):
        raise AuthError(401, "в данных авторизации нет пользователя")
    user_id = user.get("id")
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        raise AuthError(401, "в данных авторизации некорректный user.id")
    if user_id != owner_id:
        raise AuthError(403, "доступ только для владельца бота")
    return user_id
