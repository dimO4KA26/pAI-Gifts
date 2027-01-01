# Public news radar Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Бесплатно собирать четыре публичных preview в локальную `/news` и редкую устойчивую сводку, не мешая алертам лотов.

**Architecture:** Ограниченный HTTP adapter/parser, отдельный news-helper поверх connection/RLock существующего FilterStorage, синхронный NewsService последним в notification worker. Команда только читает SQLite; immutable pending snapshot сохраняется до send, новостные отметки не касаются lot outbox.

**Tech Stack:** Python 3.11+, HTMLParser, dataclasses, SQLite, уже используемые httpx/pytest; новых зависимостей нет.

**Spec:** `docs/superpowers/specs/2027-01-01-news-radar-design.md`, полный дизайн утверждён 2027-01-01.

## Global Constraints

- База `752b643`, ветка `pr6-news-radar`, стабильный checkout `/workspace/pAI-Gifts`; сохранить ignored ledgers и bundles PR 1–5.
- Ровно `telegram`, `portals_community`, `official_mrkt`, `getgems`; HTTPS `t.me`, пути `/s/<username>`, без redirects/query/fragment/userinfo/портов/env-proxy/авторизации/медиа/пагинации.
- Не более одного HTTP чтения за цикл; минимум 900 секунд между попытками одного канала, persisted до HTTP, плюс Retry-After. Ответ <=512 KiB.
- HTTP connect/read/write/pool timeout по 2 секунды; общий deadline 10 секунд (проверяется между raw chunks); stop проверяется до запроса и между chunks, активный read ограничен timeout. Не повторять запрос внутри tick.
- `NEWS_ENABLED=0` по умолчанию; invalid выключает с предупреждением. Без OWNER_ID/автоцикла нет HTTP. Общие pause/stop, один worker и sender, новости после истории и лотов.
- Сводка <=5 постов возрастом <=86400 секунд, attempt не чаще раза в 3600 секунд, включая ошибки. Исходный текст <=2000 UTF-16, фрагмент 320 UTF-16, итог <=4096 UTF-16.
- Первая успешная страница каждого источника baseline без алертов; dedup `(source, post_id)` и монотонный high-water ID; редактирование не создаёт новости. Хранить 200/источник плюс <=5 защищённых pending.
- Нет exactly-once гарантии в окне send/commit. Нет влияния на ranking, комиссии, net, lot FIFO/TTL/claims/часовой бюджет/scan JSON/Mini App.
- Без платных сервисов, личной Telegram-сессии, токенов/кошельков/сделок. Только offline тесты и ограниченный публичный smoke, без реальных отправок.

## Review Focus

- Вложенная forwarded дата или произвольный href не должны подменять дату/ID своего поста (Task 1).
- Неуспешный первый fetch, а также повтор уже удалённого cap-ом ID после reopen не должны породить «новую» новость (Task 2).
- Откат часов и pending из будущего должны отложить send, не удалять данные или обходить часовой лимит (Tasks 2–3).
- Pause/stop, включившиеся в момент ожидания spacing, должны отменять send без записи delivery attempt (Task 4).
- Новостная ошибка после успешного lot send не должна портить счётчики/лимит/возвращаемое число алертов или скрывать прежний Thermos status (Task 4).

## File map and cross-task interfaces

- Create `bot/sources/news.py`: frozen `NewsPost(source: str, post_id: int, published_at: int | None, text: str)`, `NEWS_SOURCES` tuple usernames; `NewsSourceError(message: str, *, retry_after: int | None = None)`; `parse_news_page(source: str, html: str) -> tuple[NewsPost, ...]`; `NewsSource(*, client=None, clock=time.monotonic, stop_event=None)` with `fetch(source: str) -> tuple[NewsPost, ...]`, `set_stop_event(event)`, `interrupt()`, idempotent `close()`.
- Create `bot/storage/news.py`: `NewsStore(owner: FilterStorage)` uses owner's existing connection/RLock, no separate connection; `initialize(connection)` called during FilterStorage init; expose as `storage.news`.
  `states() -> tuple[dict, ...]`; `claim_source(*, now: int) -> str | None` persists attempt/next_due; `save_page(source, posts, categories, *, now)` atomic baseline/checkpoint/cap; `fail_source(source, error, *, now, retry_after=None)`; `recent(*, now, limit=5) -> tuple[dict, ...]`; `candidates(*, now) -> tuple[dict, ...]` (ascending oldest, max5); `pending() -> dict | None`; `save_pending(snapshot: dict) -> dict`; `claim_delivery(snapshot, *, now) -> bool`; `finish_delivery(snapshot, *, now, success: bool, error: str | None = None)`; `expire(*, now)`; `delivery_state() -> dict`. Snapshot keys: text/buttons/items/created_at/oldest_at; items list `[source, post_id]`, buttons list `{text,url}`.
- Create `bot/services/news_formatting.py`: `classify_news(text: str) -> str | None`; `format_news(rows, *, heading: str, status: str = '') -> Reply`; pure, constructs links from validated registry/ID; no HTTP/storage.
- Create `bot/services/news_service.py`: `NewsService(storage, source=None, *, now_provider=utc_now)`; enabled iff source present; `set_stop_event(event)`, `stop()`, `sync_once()`, `deliver(send: Callable[[str, tuple[Button,...]], bool | None])`, `reply(*, paused=False) -> Reply`, `status_text(*, paused=False) -> str`. A send callback returning None means cancelled before actual send, no durable attempt. Service accepts a `ready` callback for final pause/stop and spacing gate before `claim_delivery`; actual send returns bool only.
- Modify `notification_service.py`: optional `news_service=None`, attach stop, news sync/delivery last and isolated, common spacing gate for news/lot/warning sends. `run_cycle()` return count still lot-only. Status adds bounded news text.
- Modify `message_router.py`, `texts.py`: optional NewsService, owner-only local `/news`, `/help`, status even when worker unavailable.
- Modify `main.py`, `.env.example`: NEWS_ENABLED, resource wiring/cleanup once, always local service for reading saved posts when disabled.
- Tests: create `tests/test_news_source.py`, `test_news_storage.py`, `test_news_formatting.py`, `test_news_service.py`, `test_news_integration.py`; extend `tests/test_main_startup.py`. Docs README, PROGRESS, review record and external PR/recovery files.

### Task 1: Bounded public reader and deterministic relevance/formatting

**Files:** Create source/formatter modules and `tests/test_news_source.py`, `tests/test_news_formatting.py`.
**Consumes:** existing UTF-16 helpers and Button/Reply.
**Produces:** NewsPost, registry, parse/fetch and pure classify/format interfaces above.

- [ ] Write failing parser tests: own wrapper/post/time/permalink, wrong channel/overflow/zero ID, duplicate wrappers, forwarded time/script/style excluded, br/entities/emoji preserved, missing/naive/bad date => None, missing wrapper/login/empty/truncated page => error, valid media-only post accepted without text. Date aware and datetime representable, canonical permalink built, not trusted href.
- [ ] Write failing MockTransport/raw stream tests: unknown source rejected before HTTP; exactly allowlisted URL/one GET, 302 not followed; 429/503 numeric and HTTP-date Retry-After; network error, >524288 raw bytes, unsupported content encoding or decoded oversized body, 10s deadline, stop before/within stream, close/interrupt idempotence. No auth/cookies/env-proxy.
- [ ] Write failing formatter cases with assertion tables: gift/upgrade/fee/withdrawal/outage updates RU/EN included; generic crypto/CS2/politics, pure raffle/game/APR/staking/profit excluded; real fee change plus giveaway retained. Input is data, never instructions. Assert <=5 complete blocks, 320 fragment units, total <=4096 units, buttons exactly shown safe IDs, UTC dates and original fragment/caveat intact with 2000 emoji.
- [ ] Run `PYTHONPATH=/tmp/opencode/gifts-deps python3 -m pytest tests/test_news_source.py tests/test_news_formatting.py -q`; capture RED for missing APIs.
- [ ] Implement frozen records, strict HTMLParser boundaries with closed own message wrapper and own message-date permalink; fail closed on unrecognizable/malformed envelope. Fetch streams raw identity encoding with size/deadline/stop checks, no retry/redirect/proxy, closes response. Store at most 2000 UTF-16 units/post.
- [ ] Implement bounded normalized RU/EN categories; fee/transfer/maintenance with market/gift context outrank promo tails; gifts alone do not override pure game/hype vocabulary. Formatter builds source/date/fragment whole blocks and matching buttons, disclaimer retained.
- [ ] Run target tests GREEN; update PROGRESS and commit explicit Task 1 paths.

### Task 2: Durable bounded SQLite news state

**Files:** Create `bot/storage/news.py`, `tests/test_news_storage.py`; modify `bot/storage/database.py` only init hook/property.
**Consumes:** NewsPost/registry; category tuple aligned to parsed posts.
**Produces:** NewsStore methods and snapshot contract above.

- [ ] Write failing storage tests against temporary real DB: current legacy tables unchanged after additive news init; baseline stores for manual reads but candidates empty; failed fetch leaves uninitialized; claim_source survives reopen/900s with fair registry tie order; Retry-After only extends schedule.
- [ ] Add regression assertions: overlapping/edit/reordered page and pruned IDs <=high-water never requeue; cap 200/source plus pending IDs; update checkpoint and rows all-or-nothing on invalid input/SQL failure; UTF-16 cap; future/unknown date stored but excluded at reads without deletion after clock rollback.
- [ ] Add pending tests: immutable stored snapshot survives new posts/edit/reopen; membership validated and <=5; durable hour attempt at 3599/3600, failed send keeps snapshot; success atomically marks only included IDs and clears; expired pending at >86400 skipped/counted; cap counters exclude baseline/irrelevant/delivered; reopening does not repeat prune/age counts. Candidate ties stable, `/news` reverse order, pending future hidden not expired.
- [ ] Run storage tests RED, then implement parameterized SQL under same RLock with transaction context. Snapshot JSON bounded/validated, singleton update compare pending contents; no SQLite lock across HTTP/send. Add initialization before main init commit, no executescript implicit commit in migration.
- [ ] Run storage/source/formatter tests GREEN; existing storage/outbox tests also GREEN; update PROGRESS and commit.

### Task 3: One-source ticks, local reads, restart-safe digest orchestration

**Files:** Create `bot/services/news_service.py`, `tests/test_news_service.py`.
**Consumes:** Task 1 parse/format APIs; Task 2 NewsStore.
**Produces:** NewsService API above; final `deliver(send, *, ready=lambda: True)` with ready after formatting, before claim; send callback never returns None after claim (cancellation belongs in ready).

- [ ] Write failing tests with fake clock/source/sender: one oldest due source/tick, persisted claim before HTTP and reopen; failure per-source status without starvation; first successful parse baseline; no sender/disabled/stop no claim/send; local reply/status perform no HTTP/no writes, including paused/disabled saved history.
- [ ] Add digest failure tests: persist before callback, false/exception waits3600, reopen uses same text/buttons/IDs without HTTP, true only included marked; up to5 then next hour; age skipped with status; clock rollback doesn't delete future or bypass last attempt; pending future not sent; ready cancellation no attempt consumed.
- [ ] Run service tests RED; implement tick/error isolation and bounded error type strings, last successful/visible/source attempts status with UTC, failures do not mutate baseline. Pending retry chosen before sync in worker to avoid HTTP on retry; normal new digest may follow one sync. Use current clock immediately before claim/send, expiry checked after spacing.
- [ ] Run all news tests GREEN; update PROGRESS and commit.

### Task 4: Worker priority, shared delivery spacing, owner commands and lifecycle

**Files:** Modify notification_service, router, texts, main, .env.example; create `tests/test_news_integration.py`, extend startup tests.
**Consumes:** NewsService and ready/send interfaces; existing NotificationSender.
**Produces:** Optional backwards-compatible wiring and owner `/news`.

- [ ] Write failing integration: actual lot delivered before sales sync before news, returning1 not2; lot max/hour exhausted still permits news, news doesn't increment lot count/delivery failures/Thermos failure streak. One source max/tick; same sender used. Unexpected news exception isolated and visible.
- [ ] Write failing spacing tests with fake delivery clock/wait: lot→news, news→next lot, warning→news and news→warning >=1s; pause/stop while waiting prevents send/claim; no sender leaves snapshot pending/last_attempt unchanged; pause/stop before tick prevents HTTP; stop interrupts/closes resources idempotently with bounded shutdown.
- [ ] Write failing router/startup tests: owner only, setup/outsider cannot call news; /news@bot local no writes and disabled still reads baseline; /help includes /news; /status has news state even no worker; NEWS_ENABLED unset/0/invalid disables without requests, 1+valid owner+interval enables, invalid owner/interval disables with warning, startup failure closes news exactly once.
- [ ] Run targeted tests RED; wire optional service last, final ready uses common send spacing with recheck pause/stop. Share spacing with existing lot and warning sends without changing claims or counting; place warning before final news tick so all lot-related sends precede news. Do not change Mini App status JSON or source/budget semantics.
- [ ] Always instantiate local NewsService for router; create HTTP resource only under enabled+owner+valid cycle. Attach stop to reader and interrupt via worker stop, idempotent close in main cleanup. Add env/help copy and bounded status without chopping existing required lot status.
- [ ] Run news/startup/notifications/router/sales integration tests GREEN, then full suite; update PROGRESS and commit.

### Task 5: Verification, independent review, publication and recovery

**Files:** README, PROGRESS, `docs/superpowers/reviews/2027-01-01-news-radar.md`; external `/workspace/pAI-Gifts-pr6-{PR,RECOVERY}.md` and `.bundle`.

- [ ] Document enable step, four sources, 900/3600/86400/5 limits, baseline, plain original snippets/local reads, preview gaps/stale dates, one bounded request delaying next cycle, deterministic-filter limitations and rare send/commit duplicate window. Journal separate next PR.
- [ ] Run all `PYTHONPATH=/tmp/opencode/gifts-deps python3 -m pytest tests/ -q --tb=short`, `python3 -m compileall -q bot tests`, `node --check webapp/app.js`, `bash -n start.sh`, `git diff --check 752b643`; record actual results. Optional smoke through real adapter max1 GET/source in temporary SQLite; never real Telegram.
- [ ] Request fresh read-only whole-branch review against spec. Reproduce Important findings RED, fix GREEN; record explicit dispositions of all findings/declined-to-judge boundaries and no unperformed review claims.
- [ ] Rerun full checks, commit docs, push only `pr6-news-radar`, create PR targeting main with checks/review/limits; never merge. If GitHub inaccessible report exact blocker instead of claiming published.
- [ ] Create PR6 bundle containing main and branch, `git bundle verify`, independent clone and compare HEAD, run restored tests when possible. Preserve PR1–5 hashes. Report exact branch/PR/test counts and live scenarios not verified.

## Execution and self-review

Native/inline per existing owner workflow: no new intermediate approval gate for ordinary code. Independent whole-branch review before publication. Stable checkout preference retained; no second worktree that would hide ignored project ledgers; branch isolation is weaker than filesystem isolation and must remain explicit. Before Task1 restore temporary dependencies and run untouched full baseline; if pinned versions unavailable stop and report rather than silently changing project pins.

Coverage: source/parser/safety/relevance/text→1; migrations/baseline/dedup/cap/atomicity→2; scheduler/hour/restart/age/local read→3; owner/access/pause/spacing/order/lifecycle→4; docs/checks/review/recovery→5. Cross-task names use NewsPost/NewsStore/NewsService consistently; `deliver(send, *, ready=...)` is the final callback contract (no tri-state send). All five Review Focus items have tests in their owning tasks. No journal/UI/trade or provider expansion.
