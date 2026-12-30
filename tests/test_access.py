"""Проверки доступа владельца (задача 4): пустой OWNER_ID, чужой ID, свой ID.

Единица — AccessPolicy (без Telegram), интеграция — MessageRouter с подделкой
источника: сети и настоящего Telegram здесь нет.
"""

from bot.services.access import AccessDecision, AccessPolicy, parse_owner_id
from bot.services.message_router import MessageRouter
from bot.services.texts import SETUP_HINT_TEXT, SETUP_START_TEXT
from fakes import FakeGiftSource


class TestParseOwnerId:
    def test_valid_number(self):
        assert parse_owner_id("123456789") == 123456789

    def test_spaces_trimmed(self):
        assert parse_owner_id("  123456789  ") == 123456789

    def test_empty(self):
        assert parse_owner_id("") is None

    def test_none(self):
        assert parse_owner_id(None) is None

    def test_spaces_only(self):
        assert parse_owner_id("   ") is None

    def test_garbage(self):
        assert parse_owner_id("abc") is None

    def test_float_like(self):
        assert parse_owner_id("12.5") is None

    def test_negative(self):
        assert parse_owner_id("-5") is None

    def test_zero_rejected(self):
        # Telegram ID — положительное целое; 0 считаем незаданным.
        assert parse_owner_id("0") is None

    def test_non_ascii_digits_are_rejected_without_value_error(self):
        for value in ("²", "١٢٣", "１２３"):
            assert parse_owner_id(value) is None
            assert AccessPolicy(value).configured is False

    def test_too_long_ascii_number_is_rejected_without_value_error(self):
        assert parse_owner_id("9" * 5000) is None

    def test_zero_owner_is_setup_mode(self):
        policy = AccessPolicy("0")
        assert policy.configured is False
        assert policy.owner_id is None
        assert policy.decide(1) is AccessDecision.SETUP_MODE


class TestAccessPolicy:
    def test_empty_owner_is_setup_mode(self):
        policy = AccessPolicy("")
        assert policy.configured is False
        assert policy.owner_id is None
        assert policy.decide(1) is AccessDecision.SETUP_MODE
        assert policy.decide(999_999_999) is AccessDecision.SETUP_MODE

    def test_garbage_owner_is_setup_mode(self):
        policy = AccessPolicy("владелец")
        assert policy.configured is False
        assert policy.decide(1) is AccessDecision.SETUP_MODE

    def test_own_id_allowed(self):
        policy = AccessPolicy("123456789")
        assert policy.configured is True
        assert policy.owner_id == 123456789
        assert policy.decide(123456789) is AccessDecision.ALLOWED

    def test_foreign_id_denied(self):
        policy = AccessPolicy("123456789")
        assert policy.decide(111_222_333) is AccessDecision.DENIED


OWNER = AccessPolicy("424242")
EMPTY = AccessPolicy("")
SERVICE = FakeGiftSource()


def make_router(policy: AccessPolicy) -> MessageRouter:
    return MessageRouter(access=policy, gift_service=SERVICE)  # type: ignore[arg-type]


class TestRouterAccess:
    def test_owner_start_allowed(self):
        reply = make_router(OWNER).handle_message("/start", 424242)
        assert "/help" in reply

    def test_foreign_everything_denied(self):
        router = make_router(OWNER)
        for text in ("/start", "/help", "/search Xmas Stocking", "привет", None):
            assert router.handle_message(text, 111_222_333) == "Это приватный бот. Команды работают только у его владельца."

    def test_foreign_denial_has_no_data(self):
        # В отказе чужому не должно быть ни имён команд-примеров, ни настроек.
        reply = make_router(OWNER).handle_message("/search Xmas Stocking", 1)
        assert "Xmas" not in reply
        assert "OWNER_ID" not in reply
        assert "/search" not in reply

    def test_setup_start_shows_numeric_id_and_instruction(self):
        reply = make_router(EMPTY).handle_message("/start", 424242)
        assert "424242" in reply
        assert "OWNER_ID=424242" in reply
        assert reply.startswith("Ваш ID в Telegram: 424242")

    def test_setup_other_commands_closed(self):
        router = make_router(EMPTY)
        for text in ("/help", "/search Xmas Stocking", "/models Lol Pop", "привет"):
            assert router.handle_message(text, 424242) == SETUP_HINT_TEXT

    def test_setup_search_does_not_touch_source(self):
        # В режиме настройки поиск не выполняется вовсе (команда закрыта).
        source = FakeGiftSource()
        router = MessageRouter(access=AccessPolicy(""), gift_service=source)  # type: ignore[arg-type]
        router.handle_message("/search Xmas Stocking", 424242)
        assert source.search_calls == []

    def test_setup_start_text_template_has_id_twice(self):
        rendered = SETUP_START_TEXT.format(user_id=7)
        assert rendered.count("7") >= 2

    def test_setup_none_text_hint(self):
        assert make_router(EMPTY).handle_message(None, 1) == SETUP_HINT_TEXT
