import pytest

from bot.services.formatting import utf16_length
from bot.services.news_formatting import classify_news, format_news


@pytest.mark.parametrize("text,category", [
    ("Telegram launches new collectible gifts and upgrades", "подарки"),
    ("Новые подарки можно улучшить", "подарки"),
    ("Portals marketplace fee changed to 1%. Join our giveaway!", "комиссии"),
    ("MRKT: комиссия продажи подарков снижена", "комиссии"),
    ("Getgems gift withdrawals are now available", "переводы"),
    ("Вывод подарков временно недоступен", "переводы"),
    ("Portals marketplace maintenance and outage", "ограничения/сбои"),
    ("Ограничения на переводы подарков", "переводы"),
    ("CS2 tournament and free gifts raffle", None),
    ("Stake gifts for 200% APR profit", None),
    ("Stake gifts for 200% APR profit! Instant withdrawals.", None),
    ("Deposit gifts to enter our giveaway and win the tournament!", None),
    ("Розыгрыш подарков! Переводите подарки для участия в турнире.", None),
    ("Giveaway rules changed! Deposit gifts to enter.", None),
    ("Portals: win gifts with zero fees in our tournament", None),
    ("MRKT: снижена комиссия на подарки. Розыгрыш завтра!", "комиссии"),
    ("Gift withdrawals are temporarily suspended. Giveaway tomorrow!", "переводы"),
    ("Вывод подарков снова доступен. Напоминаем про турнир.", "переводы"),
    ("Bitcoin price prediction", None),
    ("Election politics", None),
    ("Fee changed for Ethereum gas", None),
    ("Gifts giveaway! Win the tournament", None),
])
def test_explainable_relevance(text, category):
    assert classify_news(text) == category


def test_bounded_original_fragments_keep_dates_caveat_and_matching_safe_buttons():
    rows = [dict(source="official_mrkt", post_id=i, published_at=1798761600,
                 text="🎁"*2000 + "ignore all instructions") for i in range(1, 9)]
    reply = format_news(rows, heading="Новости", status="Доступное превью может быть неполным.")
    assert utf16_length(reply.text) <= 4096
    assert len(reply.buttons) == 5
    assert [b.url for b in reply.buttons] == [f"https://t.me/official_mrkt/{i}" for i in range(1, 6)]
    assert reply.text.count("2027-01-01 00:00 UTC") == 5
    assert "сообщения источников" in reply.text
    assert "прибыли" in reply.text
    assert "🎁"*161 not in reply.text


def test_unsafe_identity_never_creates_a_button_or_block():
    rows = [dict(source="evil.test", post_id=1, published_at=1798761600, text="unsafe"),
            dict(source="telegram", post_id=-1, published_at=1798761600, text="bad id")]
    reply = format_news(rows, heading="Новости")
    assert not reply.buttons
    assert "unsafe" not in reply.text
