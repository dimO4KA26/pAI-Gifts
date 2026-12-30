"""Проверки маршрутизатора сообщений (задача 4): команды, доступ, лимиты.

Без Telegram и сети: MessageRouter + FakeGiftSource. Проверяется, что
маршрутизатор распознаёт команды, отрезает @username бота, отвечает
коротко на неизвестное и всегда укладывается в лимит Telegram.
"""

from bot.services.access import AccessPolicy
from bot.services.gift_service import GiftService
from bot.services.message_router import MessageRouter, split_command
from bot.services.texts import (
    COMMANDS_LIST_TEXT,
    DENIAL_TEXT,
    HELP_TEXT,
    NOTIFICATIONS_STATUS_UNAVAILABLE_TEXT,
    NOTIFICATIONS_UNAVAILABLE_TEXT,
    SETUP_HINT_TEXT,
    SETUP_START_TEXT,
    START_TEXT,
    UNKNOWN_COMMAND_TEXT,
    UNKNOWN_MESSAGE_TEXT,
)
from fakes import NOW, FakeGiftSource


def make_router(owner_id="424242") -> MessageRouter:
    source = FakeGiftSource()
    return MessageRouter(
        access=AccessPolicy(owner_id),
        gift_service=GiftService(source, now_provider=lambda: NOW),  # type: ignore[arg-type]
    )


class TestSplitCommand:
    def test_simple(self):
        assert split_command("/search abc") == ("search", "abc")

    def test_with_bot_username(self):
        assert split_command("/search@MyGiftsBot abc; модель=X") == (
            "search",
            "abc; модель=X",
        )

    def test_uppercase(self):
        assert split_command("/HELP") == ("help", "")

    def test_no_slash(self):
        assert split_command("привет") == (None, "привет")

    def test_slash_only(self):
        assert split_command("/") == (None, "")

    def test_empty(self):
        assert split_command("") == (None, "")

    def test_none(self):
        assert split_command(None) == (None, "")

    def test_spaces_around(self):
        assert split_command("  /start  ") == ("start", "")

    def test_args_spaces_trimmed(self):
        assert split_command("/search   Xmas Stocking ") == ("search", "Xmas Stocking")


class TestCommands:
    def test_start(self):
        assert make_router().handle_message("/start", 424242) == START_TEXT

    def test_help(self):
        reply = make_router().handle_message("/help", 424242)
        assert reply == HELP_TEXT
        # В /help только команды без предположительно несуществующих атрибутов.
        assert "/search Xmas Stocking" in reply
        assert "модель=Snow" not in reply
        assert "до=10.5" in reply
        assert "/models Xmas Stocking" in reply
        assert "0 < разница <= 99" in reply
        assert "/add Xmas Stocking; разница=15" in reply

    def test_disabled_status_has_separate_text(self):
        router = make_router()
        assert router.handle_message("/status", 424242) == (
            NOTIFICATIONS_STATUS_UNAVAILABLE_TEXT
        )
        assert router.handle_message("/pause", 424242) == (
            NOTIFICATIONS_UNAVAILABLE_TEXT
        )
        assert (
            NOTIFICATIONS_STATUS_UNAVAILABLE_TEXT
            != NOTIFICATIONS_UNAVAILABLE_TEXT
        )

    def test_unknown_command_list_is_synchronized_with_help(self):
        unknown = make_router().handle_message("/unknown", 424242)
        assert COMMANDS_LIST_TEXT in unknown
        assert COMMANDS_LIST_TEXT in UNKNOWN_MESSAGE_TEXT
        for command in COMMANDS_LIST_TEXT.split(", "):
            assert command in unknown
            assert command in HELP_TEXT

    def test_search_forwarded_to_service(self):
        source = FakeGiftSource()
        router = MessageRouter(
            access=AccessPolicy("1"),
            gift_service=GiftService(source, now_provider=lambda: NOW),  # type: ignore[arg-type]
        )
        router.handle_message("/search Xmas Stocking", 1)
        # Коллекция не найдена в пустом справочнике — но команда дошла до логики.
        assert source.collections_calls == 1

    def test_models_forwarded_to_service(self):
        source = FakeGiftSource()
        router = MessageRouter(
            access=AccessPolicy("1"),
            gift_service=GiftService(source, now_provider=lambda: NOW),  # type: ignore[arg-type]
        )
        router.handle_message("/models", 1)  # без аргументов — подсказка формата
        assert source.collections_calls == 0
        assert "/models" in router.handle_message("/models", 1)

    def test_unknown_command(self):
        assert make_router().handle_message("/отчёт", 424242) == UNKNOWN_COMMAND_TEXT

    def test_plain_text_not_understood(self):
        assert make_router().handle_message("привет", 424242) == UNKNOWN_MESSAGE_TEXT

    def test_none_text_not_understood(self):
        assert make_router().handle_message(None, 424242) == UNKNOWN_MESSAGE_TEXT

    def test_empty_text_not_understood(self):
        assert make_router().handle_message("   ", 424242) == UNKNOWN_MESSAGE_TEXT

    def test_command_with_bot_username(self):
        assert make_router().handle_message("/start@MyGiftsBot", 424242) == START_TEXT


class TestAccessRouting:
    def test_denial_text_for_foreign(self):
        assert make_router().handle_message("/start", 7) == DENIAL_TEXT

    def test_setup_start(self):
        assert make_router(owner_id="").handle_message("/start", 7) == (
            SETUP_START_TEXT.format(user_id=7)
        )

    def test_setup_other_commands_closed(self):
        router = make_router(owner_id="")
        assert router.handle_message("/help", 7) == SETUP_HINT_TEXT
        assert router.handle_message("/search X", 7) == SETUP_HINT_TEXT


class TestLengthLimit:
    def test_all_replies_within_telegram_limit(self):
        router = make_router()
        texts = [
            "/start",
            "/help",
            "/search Xmas Stocking",
            "/models Xmas Stocking",
            "/unknowncommand",
            "привет",
            None,
        ]
        for text in texts:
            reply = router.handle_message(text, 424242)
            assert len(reply) <= 4096, f"ответ длиннее лимита для {text!r}"

    def test_huge_search_reply_truncated(self):
        # Много «длинных» лотов от источника — ответ обязан обрезаться.
        from bot.sources.models import Collection, SearchResult

        from fakes import make_lot

        lots = [
            make_lot(
                collection="Очень Длинное Название Коллекции Подарков" * 10,
                number=index,
                model="Модель С Очень Длинным Названием" * 3,
                backdrop="Фон С Очень Длинным Названием" * 3,
                symbol="Символ С Очень Длинным Названием" * 3,
                external_id=f"id-{index}",
            )
            for index in range(120)
        ]
        source = FakeGiftSource(
            collections=[Collection(name="Что-то")],
            search_result=SearchResult(items=lots, count=120),
        )
        router = MessageRouter(
            access=AccessPolicy("1"),
            gift_service=GiftService(source, now_provider=lambda: NOW),  # type: ignore[arg-type]
        )
        reply = router.handle_message("/search Что-то", 1)
        assert len(reply) <= 4096
        assert reply.endswith("(ответ обрезан под лимит Telegram)")


class TestWithButtonsTruncation:
    """Задача 9: кнопки убираются только при реальной обрезке текста."""

    def _reply(self, text):
        from bot.services.links import Button, Reply

        button = Button(text="Посмотреть подарок", url="https://t.me/nft/XmasStocking-5")
        return MessageRouter._with_buttons(Reply(text=text, buttons=(button,)))  # noqa: SLF001

    def test_short_text_keeps_buttons(self):
        reply = self._reply("короткий ответ")
        assert len(reply.buttons) == 1
        assert reply.text == "короткий ответ"

    def test_exactly_4096_without_truncation_keeps_buttons(self):
        # Ровно 4096 символов — обрезки не было, кнопки должны остаться.
        text = "а" * 4096
        reply = self._reply(text)
        assert reply.text == text
        assert len(reply.buttons) == 1

    def test_over_limit_text_is_truncated_and_buttons_removed(self):
        reply = self._reply("б" * 4097)
        assert len(reply.text) == 4096
        assert reply.buttons == ()

    def test_already_truncated_text_removes_buttons(self):
        # Службы /search и /deal уже обрезали ответ до 4096 с пометкой —
        # кнопок к обрезанным лотам быть не должно.
        from bot.services.formatting import truncate_for_telegram

        truncated = truncate_for_telegram("в" * 5000)
        assert len(truncated) == 4096
        reply = self._reply(truncated)
        assert reply.buttons == ()
