"""Only public actions; all HTTP is an in-memory transport."""

import base64
import binascii
import threading
from concurrent.futures import ThreadPoolExecutor
from email.utils import formatdate

import httpx
import pytest

from bot.sources.exceptions import SourceError, SourceHTTPError, SourceParseError


ADDRESS = "0:" + "ab" * 32


def purchase(**updates):
    item = {
        "trace_id": "trace-1", "action_id": "action-1",
        "type": "nft_purchase", "success": True, "finality": "finalized",
        "trace_end_utime": 1700000000,
        "details": {"is_purchase": True, "nft_item": ADDRESS,
                    "nft_collection": "0:" + "cd" * 32,
                    "price": "12345678901", "marketplace": None},
    }
    item.update(updates)
    return item


class Clock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value

    def wait(self, seconds):
        self.value += seconds
        return False


def source_for(handler, **kwargs):
    from bot.sources.toncenter import ToncenterSource

    clock = kwargs.pop("clock", Clock())
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return ToncenterSource(client=client, clock=clock, wait=clock.wait, **kwargs)


def fetch(source, **kwargs):
    return source.fetch_sales(start_utime=1699999900, end_utime=1700000100, **kwargs)


def test_finalized_purchase_maps_only_public_sale_fields():
    source = source_for(lambda r: httpx.Response(200, json={
        "actions": [purchase()], "next_cursor": "opaque+/=cursor",
    }))
    page = fetch(source)
    assert page.action_count == 1
    assert page.next_cursor == "opaque+/=cursor"
    sale, = page.sales
    assert sale.source == "toncenter"
    assert sale.nft_address == ADDRESS
    assert sale.price_nano == 12345678901
    assert sale.occurred_at == 1700000000
    assert sale.marketplace is None
    assert not hasattr(sale, "old_owner")


@pytest.mark.parametrize("updates", [
    {"type": "nft_transfer"}, {"type": "auction_bid"},
    {"success": False},
    {"finality": "pending"}, {"finality": "confirmed"},
])
def test_non_completed_actions_do_not_become_sales(updates):
    page = fetch(source_for(lambda r: httpx.Response(200, json={
        "actions": [purchase(**updates)], "next_cursor": "next",
    })))
    assert page.sales == ()
    assert page.action_count == 1


@pytest.mark.parametrize("success", [None, "true", 1, {}, "missing"])
def test_malformed_purchase_success_is_a_page_error(success):
    item = purchase(success=success)
    if success == "missing":
        del item["success"]
    with pytest.raises(SourceParseError):
        fetch(source_for(lambda r: httpx.Response(200, json={"actions": [item]})))


@pytest.mark.parametrize("field,value", [
    ("price", "1.5"), ("price", 1.5), ("price", True), ("price", "0"),
    ("price", "-1"), ("price", "1e9"), ("price", str(2**63)),
    ("nft_item", "not-an-address"), ("is_purchase", False),
])
def test_malformed_or_non_ton_purchase_fails_page_closed(field, value):
    item = purchase()
    item["details"][field] = value
    with pytest.raises(SourceParseError):
        fetch(source_for(lambda r: httpx.Response(200, json={"actions": [item]})))


@pytest.mark.parametrize("field,value", [
    ("trace_id", ""), ("action_id", None), ("trace_end_utime", True),
    ("trace_end_utime", -1), ("trace_end_utime", 2**31),
    ("finality", "unknown"), ("details", None),
])
def test_incomplete_purchase_does_not_allow_cursor_advance(field, value):
    item = purchase(**{field: value})
    with pytest.raises(SourceParseError):
        fetch(source_for(lambda r: httpx.Response(200, json={"actions": [item]})))


@pytest.mark.parametrize("payload", [
    {}, {"actions": {}}, {"actions": [None]},
    {"actions": [], "next_cursor": 12},
    {"actions": [purchase()] * 100},
])
def test_changed_page_shape_is_not_an_empty_success(payload):
    with pytest.raises(SourceParseError):
        fetch(source_for(lambda r: httpx.Response(200, json=payload)))


def test_cursor_keeps_same_filter_and_does_not_use_offset():
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"actions": [], "next_cursor": None})

    fetch(source_for(handle), cursor="opaque+/=cursor")
    request, = requests
    assert str(request.url).startswith("https://toncenter.com/api/v3/actions?")
    assert dict(request.url.params) == {
        "action_type": "nft_purchase", "limit": "100", "sort": "desc",
        "cursor": "opaque+/=cursor",
    }
    assert "X-API-Key" not in request.headers


def test_client_filters_mixed_times_inclusively_but_reports_raw_page_bounds():
    actions = [purchase(action_id=name, trace_end_utime=when) for name, when in (
        ("newer", 1700000300), ("end", 1700000100), ("inside", 1700000000),
        ("start", 1699999900), ("older", 1699999800),
    )]
    page = fetch(source_for(lambda r: httpx.Response(200, json={
        "actions": actions, "next_cursor": "next",
    })))
    assert [sale.action_id for sale in page.sales] == ["end", "inside", "start"]
    assert page.action_count == 5
    assert page.newest_utime == 1700000300
    assert page.oldest_utime == 1699999800
    assert page.next_cursor == "next"


def test_raw_page_times_include_skipped_currency_and_unfinalized_actions():
    skipped = purchase(trace_end_utime=1700000200)
    skipped["details"]["currency"] = "USDT"
    page = fetch(source_for(lambda r: httpx.Response(200, json={
        "actions": [skipped, purchase(finality="pending", trace_end_utime=1699999800)],
        "next_cursor": "next",
    })))
    assert page.sales == ()
    assert page.newest_utime == 1700000200
    assert page.oldest_utime == 1699999800


@pytest.mark.parametrize("when", [None, True, "1700000000", -1])
def test_invalid_raw_time_cannot_mark_skipped_page_older_than_watermark(when):
    with pytest.raises(SourceParseError):
        fetch(source_for(lambda r: httpx.Response(200, json={
            "actions": [purchase(success=False, trace_end_utime=when)],
        })))


def test_malformed_success_outside_local_range_still_rejects_whole_page():
    with pytest.raises(SourceParseError):
        fetch(source_for(lambda r: httpx.Response(200, json={
            "actions": [purchase(), purchase(trace_end_utime=1700000300, success=1)],
        })))


@pytest.mark.parametrize("extra", [
    {"currency": "USDT"}, {"jetton_master": "0:" + "11" * 32},
    {"payment_asset": "unknown"},
])
def test_explicit_unsupported_currency_is_counted_but_not_mispriced(extra):
    item = purchase()
    item["details"].update(extra)
    page = fetch(source_for(lambda r: httpx.Response(200, json={
        "actions": [item], "next_cursor": "next",
    })))
    assert page.sales == ()
    assert page.action_count == 1
    assert page.next_cursor == "next"


def test_empty_actions_with_advancing_cursor_retains_continuation():
    page = fetch(source_for(lambda r: httpx.Response(200, json={
        "actions": [], "next_cursor": "next",
    })), cursor="previous")
    assert page.next_cursor == "next"


def test_repeated_cursor_even_on_empty_page_is_error():
    with pytest.raises(SourceParseError):
        fetch(source_for(lambda r: httpx.Response(200, json={
            "actions": [], "next_cursor": "same",
        })), cursor="same")


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("header", ["12", formatdate(2012, usegmt=True)])
def test_retry_after_is_shared_with_next_call_even_without_retry(status, header):
    clock = Clock()
    starts = []

    def handle(request):
        starts.append(clock())
        if len(starts) == 1:
            clock.value += 2
            return httpx.Response(status, headers={"Retry-After": header})
        return httpx.Response(200, json={"actions": []})

    source = source_for(handle, clock=clock, wall_clock=lambda: 2000.0)
    with pytest.raises(SourceHTTPError):
        fetch(source)
    fetch(source)
    assert starts == [1000.0, 1014.0]


def test_all_concurrent_http_starts_obey_one_second_spacing():
    clock = Clock()
    starts = []

    def handle(request):
        starts.append(clock())
        return httpx.Response(200, json={"actions": []})

    source = source_for(handle, clock=clock)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: fetch(source), range(4)))
    assert starts == [1000.0, 1001.0, 1002.0, 1003.0]


def test_stop_interrupts_cooldown_without_next_http():
    from bot.sources.toncenter import ToncenterSource

    event = threading.Event()
    entered = threading.Event()
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(429, headers={"Retry-After": "60"})

    def wait(seconds):
        entered.set()
        return event.wait(seconds)

    source = ToncenterSource(client=httpx.Client(transport=httpx.MockTransport(handle)),
                             stop_event=event, wait=wait)
    with pytest.raises(SourceHTTPError):
        fetch(source)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(fetch, source)
        assert entered.wait(2)
        event.set()
        with pytest.raises(SourceError):
            future.result(timeout=2)
    assert len(requests) == 1


def test_nonwaiting_fetch_defers_atomically_during_another_request():
    from bot.sources.exceptions import SourceNotReady

    entered = threading.Event()
    release = threading.Event()
    calls = []

    def handle(request):
        calls.append(request)
        entered.set()
        assert release.wait(2)
        return httpx.Response(200, json={"actions": []})

    source = source_for(handle)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(fetch, source)
        assert entered.wait(2)
        try:
            with pytest.raises(SourceNotReady):
                fetch(source, wait_until_ready=False)
        finally:
            release.set()
        pending.result(timeout=2)
    assert len(calls) == 1


@pytest.mark.parametrize("mode", ["network", "json", "http"])
def test_failure_is_not_returned_as_empty_history(mode):
    def handle(request):
        if mode == "network":
            raise httpx.ReadTimeout("offline")
        if mode == "json":
            return httpx.Response(200, text="not-json")
        return httpx.Response(500)

    with pytest.raises(SourceError):
        fetch(source_for(handle))


def test_redirect_is_not_followed_even_when_injected_client_enables_redirects():
    from bot.sources.toncenter import ToncenterSource

    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://example.org/elsewhere"})

    with httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True) as client:
        with pytest.raises(SourceHTTPError):
            fetch(ToncenterSource(client=client))
    assert len(requests) == 1


def test_oversized_response_cannot_return_partial_sales_or_cursor():
    with pytest.raises(SourceParseError, match="response too large"):
        fetch(source_for(lambda r: httpx.Response(200, content=b" " * 4_000_001)))


def friendly(raw, tag=0x11):
    wc, digits = raw.split(":")
    body = bytes([tag, int(wc) & 255]) + bytes.fromhex(digits)
    checksum = binascii.crc_hqx(body, 0).to_bytes(2, "big")
    return base64.urlsafe_b64encode(body + checksum).decode()


def test_normalize_address_checks_crc_network_and_raw_case():
    from bot.sources.ton_address import normalize_ton_address

    assert normalize_ton_address(ADDRESS.upper()) == ADDRESS
    assert normalize_ton_address(friendly(ADDRESS)) == ADDRESS
    assert normalize_ton_address(friendly(ADDRESS, 0x51)) == ADDRESS
    assert normalize_ton_address(friendly(ADDRESS, 0x91)) is None
    valid = friendly(ADDRESS)
    assert normalize_ton_address(valid[:-1] + ("A" if valid[-1] != "A" else "B")) is None
    assert normalize_ton_address("0:ab") is None
    assert normalize_ton_address(None) is None
