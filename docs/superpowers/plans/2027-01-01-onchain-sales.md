# On-chain Sales Implementation Plan

> Исторический план первоначальной реализации. Оконная загрузка/timeout-заметка
> заменены [планом descending + watermark](2027-01-01-toncenter-desc.md) по 4.txt.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Бесплатная ограниченная история завершённых on-chain покупок с постоянным курсором и честным отображением.

**Architecture:** SalesSource отдельно от GiftSource, чистые модели, SQLite,
сбор одной страницы в существующем цикле и локальная команда /sales.

**Tech Stack:** Python 3.11+, httpx, SQLite, pytest; новых зависимостей нет.

**Spec:** `docs/superpowers/specs/2027-01-01-onchain-sales-design.md`

## Global Constraints

- Только бесплатные публичные GET; без секретов, аккаунтов и сделок.
- Не больше 1 HTTP старта/сек, одна страница 100 actions за цикл.
- Retention 30 суток, максимум 10000 последних записей, SQLite only.
- Строгое совпадение NFT, без присвоения неизвестного рынка/комиссии.
- Не трогать Mini App, AGENTS.md, docs/ARCHITECTURE.md и PR 5.
- Стабильный checkout /workspace/pAI-Gifts, отдельная ветка от dc237e4.

## Review Focus

- Одинаковые timestamps и ID на границе страниц: composite dedup без пропусков.
- Смена формата/некорректная purchase: fail closed, не потерять страницу.
- Долгое выключение/рестарт в середине окна: исходные filters с cursor.
- Параллельные вызовы/429 на последней попытке: общий cooldown без обхода.
- Неизвестные или отрицательные комиссии/неточный адрес: прибыль не выдавать.

### Task 1: Models, addresses and public source

**Files:** `bot/sources/models.py`, `bot/sources/base.py`, new
`bot/sources/ton_address.py`, `bot/sources/toncenter.py`, `tests/test_toncenter.py`.

**Interfaces:** Produces CompletedSale/SalesPage/SalesSource as in spec,
`normalize_ton_address(value: str) -> str | None`,
`ToncenterSource(client=None, clock=None, wall_clock=None, stop_event=None)`
with fetch_sales, set_stop_event, interrupt, close.

- [x] Write tests for raw/friendly checksum, finalized purchases vs transfers,
  malformed prices/currency/finality/page, required IDs, same filters + cursor.
- [x] Run `PYTHONPATH=/tmp/opencode/gifts-deps python3 -m pytest tests/test_toncenter.py -q` and observe RED.
- [x] Implement strict parser and bounded HTTP gate; test 429/503 numeric/date,
  next-call cooldown, concurrent calls, network/JSON errors and stop interrupt.
- [x] Run the same tests GREEN, commit explicit files.

### Task 2: Persistent collector and conservative analysis

**Files:** `bot/storage/database.py`, new `bot/services/sales_analysis.py`,
`bot/services/sales_service.py`, `tests/test_sales_analysis.py`, `tests/test_sales_storage.py`,
`tests/test_sales_service.py`.

**Interfaces:** Consumes Task 1 source and models. Produces atomic page/checkpoint
storage methods, SalesCollector(source, storage, now_provider).sync_once(),
SalesCollector.set_stop_event/stop/status_text, SalesService(storage, collector=None)
.history(args), analyze_sales(sales, nft_address, entry_price_nano=None,
costs=None, now=None); ConfirmedCosts with source evidence.

- [x] Write RED tests: composite dedup, cursor atomic rollback/reopen,
  repeated timestamps, empty/non-purchase page progression, 1-page limit,
  unchanged filters mid-window, caught-up overlap, pruning and stale/future data.
- [x] Implement bounded transactions, serial collector and local history.
- [x] Write RED analysis tests: no history, same name/different address,
  <3 observations, None costs vs explicit zero/evidence, correct integer formula.
- [x] Run sales storage/service/analysis tests GREEN; commit explicit files.

### Task 3: Existing-cycle integration and documentation

**Files:** `bot/main.py`, `bot/services/notification_service.py`,
`bot/services/message_router.py`, `bot/services/texts.py`, `.env.example`,
`README.md`, new `docs/API_TONCENTER.md`, `docs/PROGRESS.md`,
`tests/test_main_startup.py`, new `tests/test_sales_integration.py`.

**Interfaces:** Consumes Task 2 collector and history service. Optional sales_collector
in NotificationService; optional sales_service in MessageRouter. No second thread.

- [x] Write RED tests: disabled creates no client, enabled lifecycle/close,
  invalid setting disables, owner-only /sales, no command network calls,
  one sync after delivery, paused/stopped cycles skip, errors don't block alerts.
- [x] Wire optional collector and shared shutdown event, readable diagnostics,
  add /help and local status, document observed coverage and configuration.
- [x] Run integration/main/notification/router tests GREEN; commit explicit files.

## Closing verification and publication

- [x] Full `PYTHONPATH=/tmp/opencode/gifts-deps python3 -m pytest tests/ -q`.
- [x] `python3 -m compileall -q bot tests`; `node --check webapp/app.js`;
  `bash -n start.sh`; `git diff --check dc237e4..HEAD` all exit 0.
- [x] Fresh independent read-only whole-branch review; fix Important findings
  test-first, ledger deferred Minors; record actual verification in PROGRESS.
- [x] Commit/push feature branch and open PR against main, never merge.
- [ ] Verify remote head, clean tree, refresh and independently restore bundle.

## Outcome and acceptance limits

Implementation: `222e583`, `c097047`, `1edc4b8`. Draft PR #19 published.
Independent review range dc237e4..1edc4b8: Critical 0, Important 2, Minor 0;
independent suite 922 passed. Both Important fixed in one RED→GREEN pass:
strict boolean purchase success with mixed-page rollback, and atomic nonwaiting
cooldown deferral in background collector. Final author suite 934 passed in
28.35s; syntax/diff checks exit 0. No second independent review.

Draft remains: live windowed TON Center GET returned HTTP 500 server timeout,
while latest descending query works. Successful production/window continuation
acceptance is unproven. No main merge or PR5 work. Stable checkout preserved.
