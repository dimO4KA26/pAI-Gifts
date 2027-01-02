"""Explainable keyword rules and short original excerpts, never investment advice."""

import re
from datetime import datetime, timezone

from bot.services.formatting import clip_utf16, utf16_length
from bot.services.links import Button, Reply
from bot.sources.news import NEWS_SOURCES, valid_post_id

DISCLAIMER = "Это сообщения источников, не проверенные сделки и не оценка будущей прибыли. Превью может быть неполным."
_PROMO = re.compile(
    r"розыгрыш|розыгра|турнир|разыгра|доходност|прибыл|giveaway|raffle|tournament|staking|"
    r"\bstake\b|\bapr\b|profit|\bcs2\b|prediction|прогноз"
)
_CHANGE = re.compile(
    r"снижен|повышен|измен[её]н|приостанов|возобнов|недоступ|снова доступ|сбо[йи]|техработ|"
    r"\b(changed|reduced|lowered|increased|suspended|resumed|disabled|restored|unavailable|"
    r"now available|maintenance|outage|downtime)\b"
)


def classify_news(text: str) -> str | None:
    text = text.casefold()
    gift = bool(re.search(r"подар|коллекцион|\bgifts?\b|collectibl|upgrade|улучшен", text))
    market = gift or bool(re.search(r"\b(portals|mrkt|getgems|marketplace)\b|площадк|маркет", text))
    if not market:
        return None
    # In a promotion, require a change or incident in the same clause as
    # the operational term. An invitation to deposit gifts isn't an update.
    promo = _PROMO.search(text)
    clauses = [part for part in re.split(r"[.!?;\n]", text) if _CHANGE.search(part)] if promo else [text]
    for pattern, label in (
        (r"комисси|\bfees?\b", "комиссии"),
        (r"вывод|ввод|перевод|withdraw|deposit|transfer", "переводы"),
        (r"ограничен|сбо[йи]|недоступ|обслуживан|maintenance|outage|restrict|downtime", "ограничения/сбои"),
    ):
        if any(re.search(pattern, part) for part in clauses):
            return label
    return "подарки" if gift and not promo else None


def format_news(rows, *, heading: str, status: str = "") -> Reply:
    header = clip_utf16(heading, 100) + ("\n" + clip_utf16(status, 1200) if status else "")
    blocks = []
    buttons = []
    for row in rows:
        if len(blocks) >= 5:
            break
        if row["source"] not in NEWS_SOURCES or not valid_post_id(row["post_id"]) or row["published_at"] is None:
            continue
        try:
            date = datetime.fromtimestamp(row["published_at"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        except (ValueError, OSError, OverflowError):
            continue
        block = f"@{row['source']} · {date}\n{clip_utf16(row['text'], 320)}"
        if utf16_length("\n\n".join([header, *blocks, block, DISCLAIMER])) > 4096:
            break
        blocks.append(block)
        buttons.append(Button(text=f"Источник {len(blocks)}", url=f"https://t.me/{row['source']}/{row['post_id']}"))
    return Reply(text="\n\n".join([header, *(blocks or ["Нет подходящих сохранённых публикаций."]), DISCLAIMER]),
                 buttons=tuple(buttons))
