"""Каталог @gifts_monochrome: разбор, безопасность URL, SQLite, скоринг, CLI.

Сети в тестах нет: страницы канала отдаёт поддельный fetcher, а разбор
проверяется на локальном HTML-образце tests/samples/gifts_monochrome_page.html.
"""

from __future__ import annotations

import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.services import monochrome_catalog as catalog_module
from bot.services.access import AccessPolicy
from bot.services.gem_scoring import score_lot
from bot.services.message_router import MessageRouter
from bot.services.monochrome_catalog import (
    CHANNEL_URL,
    SOURCE_CHANNEL,
    MonochromeSyncer,
    SyncSummary,
    fetch_channel_page,
    find_monochrome_combo,
    is_allowed_channel_url,
    normalize_display_name,
    parse_channel_page,
    parse_post,
)
from bot.services.scanner_service import ScanOptions, ScannerService
from bot.sources.models import Attribute
from bot.storage.database import FilterStorage, normalize_monochrome_key
from tests.fakes import make_lot
from tests.test_scanner import default_lots, scanner_source

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "tests" / "samples" / "gifts_monochrome_page.html"
OWNER = 4242


def make_post(
    post_id: int,
    *,
    title: str,
    slug: str,
    number: int = 100,
    model: str | None = "Ice Craft",
    backdrop: str | None = "Seal Brown",
    symbol: str | None = "Top Hat",
) -> str:
    lines = [
        f'<a href="https://t.me/nft/{slug}-{number}">{title} #{number}</a> - 12.5 GRAM',
        "<br><br>",
    ]
    if model is not None:
        lines.append(f"<b>Model:</b> {model}<br>")
    if symbol is not None:
        lines.append(f"<b>Symbol:</b> {symbol}<br>")
    if backdrop is not None:
        lines.append(f"<b>Backdrop:</b> {backdrop}<br>")
    lines.append("<br><b>MRKT</b>")
    body = "".join(lines)
    return (
        f'<div class="tgme_widget_message_wrap" data-post="gifts_monochrome/{post_id}">'
        f'<div class="tgme_widget_message_text js-message_text" dir="auto">{body}</div>'
        f'<a class="tgme_widget_message_date" '
        f'href="https://t.me/gifts_monochrome/{post_id}">10:00</a></div>'
    )


def make_page(*posts: str, before: int | None = None) -> bytes:
    load_more = ""
    if before is not None:
        load_more = (
            f'<a href="https://t.me/s/gifts_monochrome?before={before}">Load more</a>'
        )
    html = "<html><body>" + "".join(posts) + load_more + "</body></html>"
    return html.encode("utf-8")


# -- разбор постов -----------------------------------------------------------------


def test_sample_page_parses_ids_pagination_and_combos():
    page = parse_channel_page(SAMPLE.read_text(encoding="utf-8"))

    assert page.post_ids == (90683, 90682, 90681, 90680)
    assert page.next_before == 90679
    assert ("Khabib's Papakha", "Brown Fur", "Seal Brown") in page.combos
    assert ("Ice Cream", "Ice Craft", "Seal Brown") in page.combos
    assert ("Candy Cane", "Amber Glitter", "Coral Red") in page.combos
    # Цена из канала (GRAM) в пару не попадает: только тройка названий.
    assert all(len(combo) == 3 for combo in page.combos)
    assert all("GRAM" not in " ".join(str(x) for x in combo) for combo in page.combos)


def test_live_relative_pagination_prev_data_before_and_canonical(tmp_path):
    """Живой формат t.me: rel=prev/data-before относительные, canonical — вперёд."""
    head = (
        '<link rel="canonical" href="/s/gifts_monochrome?before=90687">'
        '<link rel="prev" href="/s/gifts_monochrome?before=90667">'
    )
    posts = "".join(
        make_post(
            post_id,
            title="Ice Cream",
            slug="IceCream",
            model="Ice Craft",
            backdrop="Seal Brown",
        )
        for post_id in (90683, 90682, 90681, 90680)
    )
    more = (
        '<a href="/s/gifts_monochrome?before=90667" '
        'class="tme_messages_more js-messages_more" data-before="90667">Ещё</a>'
    )
    first_page = f"<html><head>{head}</head><body>{posts}{more}</body></html>".encode()
    parsed = parse_channel_page(first_page.decode("utf-8"))
    assert parsed.post_ids == (90683, 90682, 90681, 90680)
    assert parsed.next_before == 90667  # не canonical 90687 и не максимум кандидатов

    second_page = make_page(
        make_post(
            90666,
            title="Candy Cane",
            slug="CandyCane",
            model="Amber Glitter",
            backdrop="Coral Red",
        )
    )
    calls: list[tuple[str, int | None]] = []

    def fetcher(url: str, before: int | None = None):
        calls.append((url, before))
        return first_page if before is None else second_page

    storage = FilterStorage(tmp_path / "bot.db")
    try:
        syncer = MonochromeSyncer(
            storage,
            fetcher=fetcher,
            page_delay_seconds=0,
            sleep=lambda _: None,
            max_pages=2,
        )
        summary = syncer.sync(max_pages=2)
        assert summary.pages == 2
        assert calls == [(CHANNEL_URL, None), (CHANNEL_URL, 90667)]
    finally:
        storage.close()


def test_parse_post_typographic_apostrophe_matches_straight():
    fragment = make_post(
        42,
        title="Khabib’s Papakha",
        slug="KhabibsPapakha",
        model="Brown Fur",
        backdrop="Seal Brown",
        symbol=None,  # символ необязателен
    )

    parsed = parse_post(fragment)

    assert parsed.post_id == 42
    assert parsed.combo == ("Khabib's Papakha", "Brown Fur", "Seal Brown")
    assert normalize_monochrome_key(parsed.combo[0]) == normalize_monochrome_key(
        "KHABIB'S   PAPAKHA"
    )
    assert normalize_display_name("Khabib’s  Papakha") == "Khabib's Papakha"


def test_parse_post_missing_fields_and_slug_fallback():
    only_model = parse_post(
        make_post(1, title="Ice Cream", slug="IceCream", backdrop=None, symbol=None)
    )
    assert only_model.combo == ("Ice Cream", "Ice Craft", None)

    only_backdrop = parse_post(
        make_post(2, title="Ice Cream", slug="IceCream", model=None, symbol=None)
    )
    assert only_backdrop.combo == ("Ice Cream", None, "Seal Brown")

    neither = parse_post(
        make_post(3, title="Ice Cream", slug="IceCream", model=None, backdrop=None, symbol=None)
    )
    assert neither.post_id == 3
    assert neither.combo is None

    # Без текста якоря коллекция берётся из slug (CamelCase -> слова).
    plain = parse_post(
        "https://t.me/nft/IceCream-777\nModel: Ice Craft\nBackdrop: Seal Brown"
    )
    assert plain.combo == ("Ice Cream", "Ice Craft", "Seal Brown")


def test_parse_broken_html_does_not_raise():
    assert parse_post("").combo is None
    assert parse_post("<<< не html <div").combo is None
    assert parse_post("<b>Model:</b> Без ссылки").combo is None
    page = parse_channel_page("<div class='tgme_widget_message_text'>не закрыто")
    assert page.combos == ()
    assert parse_channel_page("").post_ids == ()


# -- безопасность адреса канала -----------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://t.me/s/gifts_monochrome",
        "https://t.me/s/gifts_monochrome?before=90667",
        "https://t.me:443/s/gifts_monochrome?before=1",
    ],
)
def test_allowed_channel_urls(url):
    assert is_allowed_channel_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "http://t.me/s/gifts_monochrome",
        "https://evil.t.me/s/gifts_monochrome",
        "https://t.me.evil.example/s/gifts_monochrome",
        "https://sub.t.me/s/gifts_monochrome",
        "https://t.me/gifts_monochrome/90683",
        "https://t.me/s/other_channel",
        "https://t.me/s/gifts_monochrome/extra",
        "https://t.me/s/gifts_monochrome?before=abc",
        "https://t.me/s/gifts_monochrome?before=-1",
        "https://t.me/s/gifts_monochrome?before=0",
        "https://t.me/s/gifts_monochrome?foo=bar",
        "https://t.me/s/gifts_monochrome?before=1&before=2",
        "https://t.me/s/gifts_monochrome?before=²",
        "https://t.me/s/gifts_monochrome?before=90667#frag",
        "https://user:pass@t.me/s/gifts_monochrome",
        "https://t.me:8443/s/gifts_monochrome",
        "https://t.me/s/gifts_monochrome\nhttps://evil.example/",
        "ftp://t.me/s/gifts_monochrome",
        None,
        123,
        "",
    ],
)
def test_forbidden_channel_urls(url):
    assert is_allowed_channel_url(url) is False


def test_fetch_channel_page_rejects_bad_url_before_network(monkeypatch):
    def forbidden_opener(*args, **kwargs):  # pragma: no cover - не должен вызываться
        raise AssertionError("opener не должен создаваться для плохого URL")

    monkeypatch.setattr(catalog_module.urllib.request, "build_opener", forbidden_opener)

    assert fetch_channel_page("http://t.me/s/gifts_monochrome") is None
    assert fetch_channel_page("https://evil.example/s/gifts_monochrome") is None
    assert fetch_channel_page("https://t.me/evil") is None


def test_redirect_handler_blocks_foreign_redirects():
    handler = catalog_module._validated_redirect_handler(())
    request = urllib.request.Request("https://t.me/s/gifts_monochrome")

    assert (
        handler.redirect_request(
            request, None, 302, "Found", {}, "https://evil.example/s/gifts_monochrome"
        )
        is None
    )
    assert (
        handler.redirect_request(
            request, None, 302, "Found", {}, "http://t.me/s/gifts_monochrome?before=1"
        )
        is None
    )
    assert (
        handler.redirect_request(
            request, None, 302, "Found", {}, "https://t.me/nft/IceCream-1"
        )
        is None
    )
    allowed = handler.redirect_request(
        request, None, 302, "Found", {}, "https://t.me/s/gifts_monochrome?before=41"
    )
    assert allowed is not None
    assert allowed.full_url == "https://t.me/s/gifts_monochrome?before=41"


# -- SQLite: upsert, дедупликация, курсор -------------------------------------------


def test_upsert_dedup_seen_count_and_normalized_lookup(tmp_path):
    storage = FilterStorage(tmp_path / "bot.db")
    try:
        assert storage.upsert_monochrome_combo(
            "Khabib’s Papakha", "Brown Fur", "Seal Brown", post_id=10
        ) is True
        # Тот же ключ с прямым апострофом, другим регистром и лишними пробелами.
        assert storage.upsert_monochrome_combo(
            " KHABIB'S   PAPAKHA ", "brown  fur", "SEAL BROWN", post_id=11
        ) is False
        assert storage.count_monochrome_combos() == 1

        combo = find_monochrome_combo(
            storage, "khabib's papakha", "BROWN FUR", "seal brown"
        )
        assert combo is not None
        assert combo.seen_count == 2
        assert combo.last_post_id == 11
        assert combo.source_channel == SOURCE_CHANNEL
        assert combo.collection_key == "khabib's papakha"
        # Цены в каталоге нет в принципе.
        assert not hasattr(combo, "price_ton")
        assert not hasattr(combo, "price_nano")

        assert find_monochrome_combo(storage, "Ice Cream", "Ice Craft", "Seal Brown") is None
        assert find_monochrome_combo(None, "X", "Y", "Z") is None

        state = storage.get_monochrome_sync_state()
        assert state.newest_post_id is None and state.oldest_post_id is None
        storage.set_monochrome_sync_state(newest_post_id=100, oldest_post_id=50)
        state = storage.get_monochrome_sync_state()
        assert (state.newest_post_id, state.oldest_post_id) == (100, 50)
    finally:
        storage.close()


# -- синхронизатор: пагинация, курсор, пределы ---------------------------------------


def test_syncer_pagination_cursor_and_incremental(tmp_path):
    storage = FilterStorage(tmp_path / "bot.db")
    calls: list[tuple[str, int | None]] = []
    sleeps: list[float] = []
    page1 = make_page(
        make_post(30, title="Ice Cream", slug="IceCream", model="Ice Craft"),
        make_post(29, title="Candy Cane", slug="CandyCane", model="Amber Glitter"),
        before=28,
    )
    page2 = make_page(
        make_post(27, title="Ice Cream", slug="IceCream", model="Fried Chicken"),
    )

    def fetcher(url: str, before: int | None = None):
        calls.append((url, before))
        return page1 if before is None else page2

    syncer = MonochromeSyncer(
        storage,
        fetcher=fetcher,
        page_delay_seconds=0.25,
        sleep=sleeps.append,
        max_pages=20,
    )
    try:
        summary = syncer.sync()
        assert summary.pages == 2
        assert summary.combos_added == 3
        assert summary.stopped_reason == "end"
        assert calls == [(CHANNEL_URL, None), (CHANNEL_URL, 28)]
        assert sleeps == [0.25]  # пауза только между страницами
        assert storage.count_monochrome_combos() == 3
        state = storage.get_monochrome_sync_state()
        assert (state.newest_post_id, state.oldest_post_id) == (30, 27)

        # Инкремент: та же первая страница, новых постов нет — seen_count цел.
        calls.clear()
        sleeps.clear()
        again = syncer.sync()
        assert again.pages == 1
        assert again.combos_added == 0 and again.combos_updated == 0
        assert again.stopped_reason == "caught_up"
        combo = find_monochrome_combo(storage, "Ice Cream", "Ice Craft", "Seal Brown")
        assert combo is not None and combo.seen_count == 1
    finally:
        storage.close()


def test_syncer_backfill_continues_from_oldest_cursor(tmp_path):
    """backfill=True: после 100..81 продолжать с before=81 до 80..61."""
    first_posts = []
    for post_id in range(100, 80, -1):
        if post_id == 100:
            first_posts.append(
                make_post(
                    post_id, title="Ice Cream", slug="IceCream",
                    model="Ice Craft", backdrop="Seal Brown",
                )
            )
        else:
            first_posts.append(
                make_post(
                    post_id, title="Candy Cane", slug="CandyCane",
                    model="Amber Glitter", backdrop="Coral Red",
                )
            )
    first_page = make_page(*first_posts, before=81)
    second_page = make_page(
        *(
            make_post(
                post_id, title="Candy Cane", slug="CandyCane",
                model="Amber Glitter", backdrop="Coral Red",
            )
            for post_id in range(80, 60, -1)
        )
    )
    pages = {None: first_page, 81: second_page}
    calls: list[tuple[str, int | None]] = []

    def fetcher(url: str, before: int | None = None):
        calls.append((url, before))
        return pages.get(before)

    storage = FilterStorage(tmp_path / "bot.db")
    try:
        syncer = MonochromeSyncer(
            storage,
            fetcher=fetcher,
            page_delay_seconds=0,
            sleep=lambda _: None,
            max_pages=20,
        )
        first = syncer.sync(1)  # только страница 100..81
        assert first.pages == 1
        state = storage.get_monochrome_sync_state()
        assert (state.newest_post_id, state.oldest_post_id) == (100, 81)
        only_first = find_monochrome_combo(storage, "Ice Cream", "Ice Craft", "Seal Brown")
        assert only_first is not None and only_first.seen_count == 1

        calls.clear()
        second = syncer.sync(backfill=True)
        assert second.pages == 1
        assert second.combos_added == 0
        assert second.combos_updated == 20
        assert calls == [(CHANNEL_URL, 81)]
        state = storage.get_monochrome_sync_state()
        assert (state.newest_post_id, state.oldest_post_id) == (100, 61)

        # Уже виденная первая страница повторно не пересчитывалась...
        only_first = find_monochrome_combo(storage, "Ice Cream", "Ice Craft", "Seal Brown")
        assert only_first is not None and only_first.seen_count == 1
        # ...а вторая пара честно выросла только на новых постах 80..61 (19 + 20).
        repeated = find_monochrome_combo(storage, "Candy Cane", "Amber Glitter", "Coral Red")
        assert repeated is not None and repeated.seen_count == 39

        with pytest.raises(ValueError):
            syncer.sync(backfill="yes")  # type: ignore[arg-type]
    finally:
        storage.close()


def test_syncer_respects_max_pages_and_network_failure(tmp_path):
    storage = FilterStorage(tmp_path / "bot.db")
    pages = {
        None: make_page(make_post(30, title="Ice Cream", slug="IceCream"), before=29),
        29: make_page(make_post(28, title="Candy Cane", slug="CandyCane"), before=27),
        27: make_page(make_post(26, title="Pool Float", slug="PoolFloat")),
    }

    def fetcher(url: str, before: int | None = None):
        return pages.get(before)

    try:
        syncer = MonochromeSyncer(
            storage, fetcher=fetcher, page_delay_seconds=0, sleep=lambda s: None, max_pages=2
        )
        summary = syncer.sync()
        assert summary.pages == 2
        assert summary.stopped_reason == "max_pages"
        assert storage.count_monochrome_combos() == 2

        failing = MonochromeSyncer(
            storage,
            fetcher=lambda url, before=None: None,
            page_delay_seconds=0,
            sleep=lambda s: None,
        )
        failed = failing.sync()
        assert failed.pages == 0
        assert failed.stopped_reason == "network"
        # Курсор после сетевой беды не откатился и не стёрся.
        assert storage.get_monochrome_sync_state().newest_post_id == 30
        with pytest.raises(ValueError):
            syncer.sync(0)  # аргумент лимита валидируется так же строго
    finally:
        storage.close()


def test_syncer_rejects_bad_limits(tmp_path):
    storage = FilterStorage(tmp_path / "bot.db")
    try:
        with pytest.raises(ValueError):
            MonochromeSyncer(storage, max_pages=0)
        with pytest.raises(ValueError):
            MonochromeSyncer(storage, page_delay_seconds=-1)
    finally:
        storage.close()


# -- скоринг: каталог и RGB ------------------------------------------------------------


def _combo(seen_count: int = 3):
    return SimpleNamespace(seen_count=seen_count, source_channel=SOURCE_CHANNEL)


def test_score_lot_curated_monochrome_without_rgb_match():
    lot = make_lot(
        collection="Khabib's Papakha",
        model="Brown Fur",
        backdrop="Seal Brown",
        number=124568,
    )
    lot = lot.__class__(
        marketplace=lot.marketplace,
        external_id=lot.external_id,
        collection=lot.collection,
        price_nano=lot.price_nano,
        model=lot.model,
        backdrop=Attribute(
            name="Seal Brown", center_color=0x0000FF, edge_color=0x0000FF
        ),
        symbol=lot.symbol,
        number=lot.number,
    )

    scored = score_lot(lot, model_rgb=(255, 0, 0), monochrome_combo=_combo(4))

    assert scored.curated_monochrome is True
    assert scored.curated_seen_count == 4
    assert scored.monochrome_source == "curated_monochrome"
    assert scored.is_monochrome_any is True
    assert scored.monochrome is False  # RGB далеко, но каталог решает
    assert any("@gifts_monochrome" in reason for reason in scored.reasons)


def test_score_lot_rgb_color_match_without_catalog():
    backdrop = Attribute(name="Reds", center_color=(200 << 16) | (30 << 8) | 30)
    lot = make_lot(model="RedModel", backdrop="Reds", number=124568)
    scored = score_lot(lot, backdrop_info=backdrop, model_rgb=(195, 28, 28))

    assert scored.monochrome is True
    assert scored.curated_monochrome is False
    assert scored.monochrome_source == "color_match"
    assert scored.is_monochrome_any is True


def test_scanner_uses_catalog_for_plain_lot(tmp_path):
    source = scanner_source(default_lots())
    storage = FilterStorage(tmp_path / "bot.db")
    try:
        storage.upsert_monochrome_combo("Xmas Stocking", "Common", "Bright", post_id=5)
        scanner = ScannerService(
            source,
            storage,
            image_fetcher=lambda url: None,
            monochrome_catalog=storage,
        )
        result = scanner.run_scan(
            ScanOptions(collection="Xmas Stocking", require_monochrome=True)
        )
        ids = [hit.lot.external_id for hit in result.hits]
        assert "plain" in ids  # без каталога у plain нет ни одного правила
        plain = next(h for h in result.hits if h.lot.external_id == "plain")
        assert plain.assessment.curated_monochrome is True
        assert plain.monochrome_source == "curated_monochrome"
        assert plain.monochrome_combo is not None
    finally:
        storage.close()


def test_run_scans_partial_failure_keeps_other_collections(tmp_path):
    source = scanner_source(default_lots())
    storage = FilterStorage(tmp_path / "bot.db")
    sleeps: list[float] = []
    try:
        scanner = ScannerService(source, storage, image_fetcher=lambda url: None)
        results = scanner.run_scans(
            [
                ScanOptions(collection="No Such Collection"),
                ScanOptions(collection="Xmas Stocking"),
            ],
            sleep=sleeps.append,
        )
        assert [result.collection for result in results] == ["Xmas Stocking"]
        assert sleeps == [0.5]
    finally:
        storage.close()


# -- команда бота /monochrome и CLI -----------------------------------------------------


class FakeSyncer:
    def __init__(self) -> None:
        self.calls = 0
        self.requested_pages: list = []

    def sync(self, max_pages=None) -> SyncSummary:
        self.calls += 1
        self.requested_pages.append(max_pages)
        return SyncSummary(
            pages=1,
            posts_seen=4,
            combos_seen=4,
            combos_added=3,
            combos_updated=1,
            started_at=None,
            oldest_post_id=80,
            newest_post_id=83,
            stopped_reason="end",
        )


def test_monochrome_command_owner_and_limits():
    syncer = FakeSyncer()
    router = MessageRouter(
        AccessPolicy(str(OWNER)),
        gift_service=SimpleNamespace(),  # для /monochrome не нужен
        monochrome_syncer=syncer,
    )

    reply = router.handle_message_reply("/monochrome 2", OWNER)
    assert "Каталог @gifts_monochrome догружен" in reply.text
    assert "GRAM" in reply.text
    assert syncer.calls == 1
    assert syncer.requested_pages == [2]  # лимит именно команды, не дефолт синхронизатора

    too_many = router.handle_message_reply("/monochrome 99", OWNER)
    assert "от 1 до 3" in too_many.text
    assert syncer.calls == 1  # жёсткий лимит: синхронизатор даже не звали

    unicode_pages = router.handle_message_reply("/monochrome ²", OWNER)
    assert "Пример: /monochrome 2" in unicode_pages.text  # не ValueError из int("²")
    assert syncer.calls == 1

    denied = router.handle_message_reply("/monochrome 1", OWNER + 1)
    assert syncer.calls == 1
    assert "приватный бот" in denied.text


def test_cli_validation_and_fake_sync(tmp_path, monkeypatch):
    from bot.scripts import sync_monochrome as cli

    assert cli.main(["--pages", "0"]) == 2
    assert cli.main(["--pages", "201"]) == 2  # потолок за один запуск

    captured: dict = {}

    class FakeCliSyncer:
        def __init__(self, storage, **kwargs):
            captured.update(kwargs)
            captured["storage"] = storage

        def sync(self, *args, **kwargs):
            captured["sync_args"] = args
            captured["sync_kwargs"] = kwargs
            return SyncSummary(
                pages=2,
                posts_seen=5,
                combos_seen=5,
                combos_added=5,
                combos_updated=0,
                started_at=None,
                oldest_post_id=20,
                newest_post_id=24,
                stopped_reason="max_pages",
            )

    monkeypatch.setattr(cli, "MonochromeSyncer", FakeCliSyncer)
    db_path = tmp_path / "bot.db"
    assert cli.main(["--pages", "2", "--db", str(db_path), "--delay", "0"]) == 0
    assert captured["max_pages"] == 2
    assert captured["page_delay_seconds"] == 0.0
    assert captured["sync_kwargs"] == {"backfill": False}
    assert db_path.exists()

    assert cli.main(["--pages", "2", "--backfill", "--db", str(db_path), "--delay", "0"]) == 0
    assert captured["sync_kwargs"] == {"backfill": True}
