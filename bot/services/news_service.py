"""Low-priority news orchestration. Manual views read only local SQLite."""

from __future__ import annotations

import threading
from datetime import datetime, timezone

from bot.services.common import utc_now
from bot.services.formatting import clip_utf16
from bot.services.links import Button
from bot.services.news_formatting import classify_news, format_news
from bot.sources.news import NewsSourceError


def _date(value):
    if value is None:
        return "ещё нет"
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M")


class NewsService:
    def __init__(self, storage, source=None, *, now_provider=utc_now):
        self._store = storage.news
        self._source = source
        self._now = now_provider
        self._stop = threading.Event()
        self._error = None

    @property
    def enabled(self):
        return self._source is not None

    @property
    def has_pending(self):
        return self._store.pending() is not None

    def set_stop_event(self, event):
        self._stop = event
        if self._source is not None:
            self._source.set_stop_event(event)

    def stop(self):
        self._stop.set()
        if self._source is not None:
            self._source.interrupt()

    def note_error(self, error):
        self._error = type(error).__name__

    def sync_once(self):
        if not self.enabled or self._stop.is_set():
            return
        now = int(self._now().timestamp())
        self._store.expire(now=now)
        source = self._store.claim_source(now=now)
        if source is None:
            return
        try:
            posts = self._source.fetch(source)
            if self._stop.is_set():
                return
            self._store.save_page(source, posts, tuple(classify_news(p.text) for p in posts),
                                  now=int(self._now().timestamp()))
            self._error = None
        except Exception as error:
            detail = f"{type(error).__name__}: {str(error)}" if isinstance(error, NewsSourceError) else type(error).__name__
            self._store.fail_source(source, detail, now=int(self._now().timestamp()),
                                    retry_after=getattr(error, "retry_after", None))

    def deliver(self, send, *, ready=lambda: True) -> bool:
        """Return whether a real send was attempted (not number of lot alerts)."""
        if send is None or not self.enabled or self._stop.is_set():
            return False
        now = int(self._now().timestamp())
        self._store.expire(now=now)
        state = self._store.delivery_state()
        if state["last_attempt"] is not None and now-state["last_attempt"] < 3600:
            return False
        snapshot = self._store.pending()
        if snapshot is None:
            rows = self._store.candidates(now=now)
            if not rows:
                return False
            reply = format_news(rows, heading="Новости подарков · сообщения источников")
            # Bounded fixed labels guarantee all five selected rows fit. Keep
            # membership tied to actually rendered buttons if budget changes.
            included = rows[:len(reply.buttons)]
            snapshot = self._store.save_pending({
                "text": reply.text,
                "buttons": [{"text": b.text, "url": b.url} for b in reply.buttons],
                "items": [[r["source"], r["post_id"]] for r in included],
                "created_at": now, "oldest_at": min(r["published_at"] for r in included),
            })
        if not ready() or self._stop.is_set():
            return False
        now = int(self._now().timestamp())
        self._store.expire(now=now)
        if not self._store.claim_delivery(snapshot, now=now):
            return False
        try:
            result = send(snapshot["text"], tuple(Button(**b) for b in snapshot["buttons"]))
        except Exception as error:
            self._store.finish_delivery(snapshot, now=int(self._now().timestamp()), success=False,
                                        error=type(error).__name__)
        else:
            self._store.finish_delivery(snapshot, now=int(self._now().timestamp()), success=result is True)
        return True

    def status_text(self, *, paused=False):
        state = self._store.delivery_state()
        now = int(self._now().timestamp())
        lines = [f"Радар новостей: {'включен' if self.enabled else 'выключен'}; пауза: {'да' if paused else 'нет'}. Даты UTC."]
        for row in self._store.states():
            problem = f"; {row['error']}" if row["error"] else ""
            if not row["initialized"]:
                problem += "; ещё не загружено"
            if row["undated"]:
                problem += f"; без даты: {row['undated']}"
            if row["visible_at"] is not None and row["visible_at"] > now:
                problem += "; дата из будущего"
            lines.append(f"@{row['source']}: попытка {_date(row['last_attempt'])}; успех {_date(row['last_success'])}; пост {_date(row['visible_at'])}{problem}")
        lines.append(f"Сводка: попытка {_date(state['last_attempt'])}; успех {_date(state['last_success'])}; ошибка {state['error'] or self._error or 'нет'}. "
                     f"Пропущено по возрасту {state['skipped_age']}, по лимиту хранения {state['skipped_cap']}.")
        return clip_utf16("\n".join(lines), 1400)

    def reply(self, *, paused=False):
        rows = self._store.recent(now=int(self._now().timestamp()))
        status = self.status_text(paused=paused)
        if not rows:
            status += "\nНичего не подошло по правилам или нет достоверной даты."
        return format_news(rows, heading="Сохранённые новости", status=status)
