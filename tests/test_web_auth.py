"""Проверка initData Mini App: подпись, свежесть, владелец (без сети и Telegram)."""

from __future__ import annotations

import json

import pytest

from bot.web.auth import AuthError, validate_init_data
from tests.web_helpers import BOT_TOKEN, NOW, OWNER_ID, owner_init_data, sign_init_data


def check(init_data, **overrides):
    kwargs = {"bot_token": BOT_TOKEN, "owner_id": OWNER_ID, "now": NOW}
    kwargs.update(overrides)
    return validate_init_data(init_data, **kwargs)


def test_valid_owner_init_data_returns_user_id():
    assert check(owner_init_data()) == OWNER_ID


def test_changed_field_breaks_signature():
    original = owner_init_data()
    tampered = original.replace("query_id=AAH", "query_id=BBB")
    with pytest.raises(AuthError) as info:
        check(tampered)
    assert info.value.status == 401


def test_changed_user_breaks_signature():
    original = owner_init_data()
    other = original.replace(str(OWNER_ID), "9999")
    with pytest.raises(AuthError) as info:
        check(other)
    assert info.value.status == 401


def test_wrong_bot_token_is_rejected():
    init_data = sign_init_data(
        {"auth_date": str(NOW), "user": json.dumps({"id": OWNER_ID})}, token="999:OTHER"
    )
    with pytest.raises(AuthError) as info:
        check(init_data)
    assert info.value.status == 401


def test_expired_auth_date_is_rejected():
    init_data = owner_init_data(auth_date=NOW - 24 * 60 * 60 - 1)
    with pytest.raises(AuthError) as info:
        check(init_data)
    assert info.value.status == 401


def test_auth_date_exactly_24h_old_is_accepted():
    assert check(owner_init_data(auth_date=NOW - 24 * 60 * 60)) == OWNER_ID


def test_auth_date_far_in_future_is_rejected():
    init_data = owner_init_data(auth_date=NOW + 6 * 60)
    with pytest.raises(AuthError) as info:
        check(init_data)
    assert info.value.status == 401


def test_auth_date_small_future_skew_is_accepted():
    assert check(owner_init_data(auth_date=NOW + 4 * 60)) == OWNER_ID


def test_foreign_user_gets_403():
    init_data = owner_init_data(user_id=OWNER_ID + 1)
    with pytest.raises(AuthError) as info:
        check(init_data)
    assert info.value.status == 403


def test_user_id_bool_is_rejected_even_when_signed():
    # True == 1 в Python; подписанный bool не должен пройти как владелец.
    init_data = sign_init_data(
        {"auth_date": str(NOW), "user": json.dumps({"id": True})}
    )
    with pytest.raises(AuthError) as info:
        check(init_data, owner_id=1)
    assert info.value.status == 401


def test_user_id_float_is_rejected_even_when_signed():
    init_data = sign_init_data(
        {"auth_date": str(NOW), "user": json.dumps({"id": float(OWNER_ID)})}
    )
    with pytest.raises(AuthError) as info:
        check(init_data)
    assert info.value.status == 401


def test_non_positive_user_id_is_rejected():
    init_data = sign_init_data({"auth_date": str(NOW), "user": json.dumps({"id": 0})})
    with pytest.raises(AuthError):
        check(init_data, owner_id=0)


@pytest.mark.parametrize("header", [None, "", "   "])
def test_empty_header_is_401(header):
    with pytest.raises(AuthError) as info:
        check(header)
    assert info.value.status == 401


def test_error_message_does_not_leak_token():
    init_data = owner_init_data()
    with pytest.raises(AuthError) as info:
        check(init_data.replace("hash=", "hash=00"), bot_token=BOT_TOKEN)
    assert BOT_TOKEN not in info.value.message
    assert "Traceback" not in info.value.message


def test_duplicate_fields_are_rejected():
    init_data = owner_init_data() + "&auth_date=1"
    with pytest.raises(AuthError) as info:
        check(init_data)
    assert info.value.status == 401
