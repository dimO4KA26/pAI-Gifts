"""One bounded public Telegram preview request; no account, cookies or media."""

from __future__ import annotations

import threading
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser

import httpx

from bot.services.formatting import clip_utf16

NEWS_SOURCES = ("telegram", "portals_community", "official_mrkt", "getgems")
MAX_BYTES = 512 * 1024
MAX_POST_ID = 2**63 - 1
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


class NewsSourceError(RuntimeError):
    def __init__(self, message: str, *, retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def validate_source(source: str) -> str:
    if source not in NEWS_SOURCES:
        raise ValueError("unknown news source")
    return source


def valid_post_id(value) -> bool:
    return type(value) is int and 0 < value <= MAX_POST_ID


@dataclass(frozen=True)
class NewsPost:
    source: str
    post_id: int
    published_at: int | None
    text: str


def _date(value: str) -> int | None:
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if date.tzinfo is None:
            return None
        return int(date.astimezone(timezone.utc).timestamp())
    except (ValueError, OverflowError, OSError):
        return None


class _PreviewParser(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.source = source
        self.stack = []
        self.current = None
        self.posts = {}
        self.invalid = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set(attrs.get("class", "").split())
        if "tgme_widget_message" in classes:
            if self.current is not None:
                self.invalid = True
            raw = attrs.get("data-post", "").split("/")
            if len(raw) != 2 or raw[0] != self.source or not raw[1].isascii() or not raw[1].isdigit():
                self.invalid = True
            else:
                try:
                    post_id = int(raw[1])
                    if not valid_post_id(post_id):
                        raise ValueError
                    self.current = {"id": post_id, "depth": len(self.stack), "text": [], "date": None}
                except ValueError:
                    self.invalid = True
        blocked = tag in {"script", "style"} or any(
            "forwarded" in c for c in classes
        ) or (bool(self.stack) and self.stack[-1][2])
        text = "tgme_widget_message_text" in classes or (bool(self.stack) and self.stack[-1][3])
        own_date = (tag == "a" and "tgme_widget_message_date" in classes
                    and self.current is not None
                    and attrs.get("href") == f"https://t.me/{self.source}/{self.current['id']}")
        date_scope = own_date or (bool(self.stack) and self.stack[-1][4])
        if self.current is not None and not blocked:
            if tag == "br" and text:
                self.current["text"].append(" ")
            if tag == "time" and date_scope:
                self.current["date"] = _date(attrs.get("datetime", ""))
        if tag not in _VOID:
            self.stack.append((tag, classes, blocked, text, date_scope))

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        if not self.stack or self.stack[-1][0] != tag:
            # Unreliable message boundaries must never establish baseline.
            if self.current is not None:
                self.invalid = True
            return
        _, _, blocked, text, _ = self.stack.pop()
        if self.current is not None:
            if text and not blocked:
                self.current["text"].append(" ")
            if len(self.stack) == self.current["depth"]:
                item = self.current
                self.posts.setdefault(item["id"], NewsPost(
                    self.source, item["id"], item["date"],
                    clip_utf16(" ".join("".join(item["text"]).split()), 2000),
                ))
                self.current = None

    def handle_data(self, data):
        if self.current is not None and self.stack and self.stack[-1][3] and not self.stack[-1][2]:
            self.current["text"].append(data)


def parse_news_page(source: str, html: str) -> tuple[NewsPost, ...]:
    validate_source(source)
    parser = _PreviewParser(source)
    parser.feed(html)
    parser.close()
    if parser.invalid or parser.current is not None or not parser.posts:
        raise NewsSourceError("unrecognized public preview")
    return tuple(sorted(parser.posts.values(), key=lambda post: post.post_id))


def _retry_after(value: str | None, now: float) -> int | None:
    if not value:
        return None
    try:
        if value.isascii() and value.isdigit():
            return min(int(value), 2**31 - 1)
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            return None
        return min(max(0, int(date.timestamp() - now)), 2**31 - 1)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


class _DeadlineStream:
    """Apply the current request's remaining budget below HTTP/1.1 framing."""

    def __init__(self, stream, budget):
        self._stream = stream
        self._budget = budget

    def start_tls(self, *, timeout, **kwargs):
        try:
            self._stream = self._stream.start_tls(timeout=self._budget(timeout), **kwargs)
        except Exception:
            self.close()
            raise
        return self

    def read(self, max_bytes, timeout=None):
        return self._stream.read(max_bytes, timeout=self._budget(timeout))

    def write(self, buffer, timeout=None):
        self._stream.write(buffer, timeout=self._budget(timeout))

    def get_extra_info(self, info):
        return self._stream.get_extra_info(info)

    def close(self):
        self._stream.close()


class _DeadlineBackend:
    def __init__(self, backend, budget):
        self._backend = backend
        self._budget = budget

    def connect_tcp(self, *, timeout, **kwargs):
        stream = self._backend.connect_tcp(timeout=self._budget(timeout), **kwargs)
        return _DeadlineStream(stream, self._budget)


class NewsSource:
    def __init__(self, *, client=None, clock=time.monotonic, stop_event=None,
                 wall_clock=time.time):
        if client is None:
            transport = httpx.HTTPTransport(trust_env=False, retries=0)
            client = httpx.Client(transport=transport, trust_env=False, follow_redirects=False, timeout=2.0)
        else:
            transport = client._transport
        # httpx 0.29 has no public network-backend hook. Wrap only this
        # reader's private pool, before any connection can be opened. Mock
        # transports have no sockets and use the response checks below.
        if isinstance(transport, httpx.HTTPTransport):
            pool = transport._pool
            pool._network_backend = _DeadlineBackend(pool._network_backend, self._budget)
        self._client = client
        self._clock = clock
        self._wall_clock = wall_clock
        self._stop = stop_event if stop_event is not None else threading.Event()
        self._closed = False

    def set_stop_event(self, event):
        self._stop = event

    def _budget(self, timeout=None):
        remaining = self._deadline - self._clock()
        if self._closed or self._stop.is_set() or remaining <= 0:
            raise NewsSourceError("news request stopped or deadline exceeded")
        return min(remaining, timeout if timeout is not None else 2.0)

    def fetch(self, source: str) -> tuple[NewsPost, ...]:
        validate_source(source)
        # One synchronous worker owns this reader, including reused streams.
        self._deadline = self._clock() + 10
        self._budget()
        try:
            # Explicit request prevents an injected client's cookies/auth being
            # copied into public requests. No URL supplied by a publication.
            request = httpx.Request("GET", f"https://t.me/s/{source}", headers={
                "Accept": "text/html", "Accept-Encoding": "identity",
                "User-Agent": "pai-gifts-news/0.1",
            }, extensions={"timeout": {k: 2.0 for k in ("connect", "read", "write", "pool")}})
            with closing(self._client.send(request, stream=True, follow_redirects=False, auth=None)) as response:
                self._budget()
                if response.status_code != 200:
                    raise NewsSourceError(f"HTTP {response.status_code}", retry_after=_retry_after(
                        response.headers.get("retry-after"), self._wall_clock()))
                if response.headers.get("content-encoding", "identity").lower() not in ("identity", ""):
                    raise NewsSourceError("unsupported preview encoding")
                body = bytearray()
                # MockTransport may supply an already consumed response.
                chunks = (response.content,) if response.is_stream_consumed else response.iter_raw()
                for chunk in chunks:
                    self._budget()
                    if len(body) + len(chunk) > MAX_BYTES:
                        raise NewsSourceError("preview too large")
                    body.extend(chunk)
                self._budget()
                return parse_news_page(source, body.decode("utf-8", errors="replace"))
        except httpx.HTTPError as error:
            raise NewsSourceError(type(error).__name__) from error

    def interrupt(self):
        # Do not race httpx.close against an active read; the 2s read timeout
        # bounds that operation, then _budget observes this event.
        self._stop.set()

    def close(self):
        if not self._closed:
            self._closed = True
            self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
