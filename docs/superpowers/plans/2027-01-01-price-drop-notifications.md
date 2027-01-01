# Price-drop notifications Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans. Steps use checkbox syntax for tracking.

**Goal:** detect every observed reduction, preserve delayed candidates and honor HTTP-date Retry-After.
**Architecture:** last-observation state and bounded durable outbox in existing SQLite; shared delivery path for filters and scanner.
**Tech Stack:** existing Python 3.11, SQLite, httpx and pytest; no new dependencies.
**Spec:** `docs/superpowers/specs/2027-01-01-price-drop-notifications-design.md`

## Global Constraints
- Single process; SQLite; no paid APIs, credentials, trades or UI changes.
- Preserve legacy history; first rule check indexes without alerts; no sale inference.
- Outbox <=1000, age <=24h, 4096 UTF-16 units; hourly limit remains configured.

## Review Focus
- Repeated price after a rise: separate event, each delivery counts toward hourly limit.
- Queued candidate absent from next search page: survives restart and is GET-checked.
- Manual delivery and automatic claims: no ordinary duplicate, no transaction during network.
- Queue overflow/expiry/deleted rules: explicit status, never silently declared delivered.
- Slow HTTP responses and date parsing: relative to response receipt, bounded wait.

### Task 1: Observation and outbox storage
**Files:** `bot/storage/database.py`, `tests/test_filter_storage.py`.
**Interfaces:** `observe_lot(marketplace, external_id, price_nano, *, observed_at_epoch, baseline=False)`; `enqueue_notification(..., payload, filter_id=None, scan_rule_id=None)`; `list_pending_notifications()`; `discard_notification(id)`; `notification_queue_status()`.
- [x] Write storage tests for 10/8/10/9/repeat9, market separation, restart, legacy history, repeated-price delivery count, capacity and acknowledgement atomicity.
- [x] Run RED: `PYTHONPATH=/tmp/opencode/gifts-deps python3 -m pytest tests/test_filter_storage.py -q` (new tests fail).
- [x] Add additive schemas, observation/acknowledgement, bounded outbox and event delivery log.
- [x] Run GREEN with the same command; commit storage changes with tests.

### Task 2: Integrate detection and queued delivery
**Files:** `bot/services/filter_service.py`, `bot/services/notification_service.py`, `tests/test_notifications.py`, `tests/test_scanner.py` if regression needed.
**Consumes:** Task 1 storage interfaces; existing Reply/Button and scanner formatters.
- [x] Write regression tests: repeated reductions, rises outside eligible sample, repeated previously sent price, restart/absence, failed send, expiry/overflow, UTF-16 and limits.
- [x] Run RED: `PYTHONPATH=/tmp/opencode/gifts-deps python3 -m pytest tests/test_notifications.py tests/test_scanner.py -q`.
- [x] Observe matched samples before candidate selection; enqueue snapshot without losing event time; common drain claims, rechecks and sends; include queue status and age.
- [x] Run GREEN with same command and full suite; commit implementation/tests.

### Task 3: Retry-After and final verification
**Files:** `bot/sources/thermos.py`, `tests/test_thermos.py`, `README.md`, `docs/PROGRESS.md`.
**Produces:** HTTP-date support with injectable wall clock; documentation and completed PR 2.
- [x] Add slow-response HTTP-date, past/malformed date, capped future-date tests and run RED.
- [x] Parse HTTP-date with stdlib email.utils, convert at response receipt, retain numeric path and 300s bound.
- [x] Run GREEN: `PYTHONPATH=/tmp/opencode/gifts-deps python3 -m pytest tests/ -q`.
- [x] Run compileall, node --check webapp/app.js, bash -n start.sh, git diff --check (all exit 0).
- [x] Independent whole-branch review, fix Important/Critical via RED→GREEN; update progress, commit, attempt push/PR. If no auth, make verified full-history bundle outside /tmp.

## Execution outcome

Implementation tasks were consolidated into `b39d373` after resuming their
previously uncommitted state; review regressions/fixes are in `72cb95a`.
Independent whole-branch review found four Important issues and one TTL/age
issue re-graded Important; all received failing-first regressions. Final
suite: 823 passed in 30.37s, syntax/diff checks exit 0. No deferred minors.
Push failed without GitHub authorization; no PR exists yet. Recovery bundle
is outside `/tmp`; no work on PR 3 before the owner merges PR 2.
