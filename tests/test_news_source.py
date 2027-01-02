"""Public preview boundaries and network budgets, no live requests."""

import threading

import httpx
import pytest

from bot.sources.news import NewsSource, NewsSourceError, parse_news_page


def post_html(post_id=1, *, source="telegram", text="New gifts &amp; upgrades 🎁",
              date="2027-01-01T00:00:00+00:00", before="", href=None):
    href = href or f"https://t.me/{source}/{post_id}"
    return (f'<div class="tgme_widget_message" data-post="{source}/{post_id}">'
            f'{before}<div class="tgme_widget_message_text js-message_text">{text}</div>'
            f'<div class="tgme_widget_message_footer"><a class="tgme_widget_message_date" '
            f'href="{href}"><time datetime="{date}">date</time></a></div></div>')


def test_parser_uses_own_permalink_date_and_text_not_forwarded_metadata():
    forwarded = ('<div class="tgme_widget_message_forwarded_from">'
                 '<a class="tgme_widget_message_date" href="https://t.me/telegram/1">'
                 '<time datetime="2099-01-01T00:00:00Z">fake</time></a></div>')
    html = post_html(2, before=forwarded, text="Gifts<br>🎁 &amp; news<script>bad</script><style>bad</style>")
    result = parse_news_page("telegram", html + html)
    assert len(result) == 1
    assert result[0].post_id == 2
    assert result[0].published_at == 1798761600
    assert result[0].text == "Gifts 🎁 & news"


@pytest.mark.parametrize("html", ["", "<html>Login</html>", post_html()[:-6],
                                      post_html(0), post_html(2**63),
                                      post_html(source="other")])
def test_unrecognized_or_unclosed_page_fails_instead_of_baselining(html):
    with pytest.raises(NewsSourceError):
        parse_news_page("telegram", html)


@pytest.mark.parametrize("date", ["", "bad", "2027-01-01T00:00:00"])
def test_invalid_date_is_not_invented(date):
    assert parse_news_page("telegram", post_html(date=date))[0].published_at is None


def test_arbitrary_href_does_not_supply_date_and_media_only_post_is_valid():
    p = parse_news_page("telegram", post_html(text="", href="https://evil.test/1"))[0]
    assert p.text == ""
    assert p.published_at is None
    long = parse_news_page("telegram", post_html(text="🎁"*3000))[0]
    assert len(long.text.encode("utf-16-le")) // 2 <= 2000


def test_source_uses_single_allowlisted_request_without_authorization_or_redirect():
    requests = []

    def handle(request):
        requests.append(request)
        assert str(request.url) == "https://t.me/s/telegram"
        assert "authorization" not in request.headers
        assert "cookie" not in request.headers
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(302, headers={"Location": "https://evil.test"})

    with NewsSource(client=httpx.Client(transport=httpx.MockTransport(handle))) as source:
        with pytest.raises(NewsSourceError):
            source.fetch("telegram")
        for invalid in ("other", "https://t.me/s/telegram", "telegram?x=1", "telegram#x"):
            with pytest.raises(ValueError):
                source.fetch(invalid)
    assert len(requests) == 1


@pytest.mark.parametrize("retry,expected", [("3600", 3600),
    ("Fri, 01 Jan 2027 01:00:00 GMT", 3600), ("garbage", None), ("-1", None)])
def test_retry_after_is_returned_without_waiting(retry, expected):
    client = httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(429, headers={"Retry-After": retry,
                                              "Date": "Fri, 01 Jan 2027 00:00:00 GMT"})))
    with NewsSource(client=client, wall_clock=lambda: 1798761600) as source:
        with pytest.raises(NewsSourceError) as error:
            source.fetch("telegram")
    assert error.value.retry_after == expected


def test_network_exception_is_bounded_news_error():
    def handle(request):
        raise httpx.ReadTimeout("read timed out")

    with NewsSource(client=httpx.Client(transport=httpx.MockTransport(handle))) as source:
        with pytest.raises(NewsSourceError):
            source.fetch("telegram")


@pytest.mark.parametrize("mode", ["size", "deadline", "stop", "encoding"])
def test_stream_limits_and_stop_are_enforced(mode):
    clock = [0.0]
    event = threading.Event()

    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"a"*1024
            if mode == "deadline":
                clock[0] = 11.0
            if mode == "stop":
                event.set()
            yield b"b"*524288 if mode == "size" else post_html().encode()

    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(
        200, stream=Stream(), headers={"Content-Encoding": "gzip"} if mode == "encoding" else {})))
    with NewsSource(client=client, clock=lambda: clock[0], stop_event=event) as source:
        with pytest.raises(NewsSourceError):
            source.fetch("telegram")
        source.interrupt()
        source.close()
        with pytest.raises(NewsSourceError):
            source.fetch("telegram")


def test_success_and_already_stopped_source():
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=post_html())))
    with NewsSource(client=client) as source:
        assert source.fetch("telegram")[0].post_id == 1
        event = threading.Event()
        source.set_stop_event(event)
        event.set()
        with pytest.raises(NewsSourceError):
            source.fetch("telegram")


@pytest.mark.parametrize("phase", ["headers", "framing"])
@pytest.mark.parametrize("stop_at", [None, 3])
def test_deadline_and_interrupt_inside_http_protocol(phase, stop_at):
    # Exercise the real HTTP/1.1 parser. Neither an incomplete header nor a
    # chunk extension produces any iter_raw() data for the caller to check.
    clock = [0.0]
    timeouts = []
    prefix = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
    drip = prefix if phase == "headers" else b"1;slow=" + b"a" * 32 + b"\r\nx\r\n0\r\n\r\n"
    parts = iter(([prefix] if phase == "framing" else []) + [bytes([b]) for b in drip])

    class Network:
        closed = False

        def connect_tcp(self, **kwargs):
            return self

        def start_tls(self, **kwargs):
            return self

        def get_extra_info(self, name):
            return None

        def write(self, data, timeout):
            pass

        def read(self, max_bytes, timeout):
            timeouts.append(timeout)
            clock[0] += 1
            if len(timeouts) == stop_at:
                source.interrupt()
            return next(parts, b"")

        def close(self):
            self.closed = True

    network = Network()
    transport = httpx.HTTPTransport(trust_env=False)
    transport._pool._network_backend = network
    with NewsSource(client=httpx.Client(transport=transport), clock=lambda: clock[0]) as source:
        with pytest.raises(NewsSourceError, match="stopped or deadline"):
            source.fetch("telegram")
        assert len(timeouts) == (stop_at or 10)
        assert timeouts[-1] == (2.0 if stop_at else 1.0)
        assert network.closed
