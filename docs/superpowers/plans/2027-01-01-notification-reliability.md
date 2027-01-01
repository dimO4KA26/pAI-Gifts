# Notification Reliability Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Finish remaining PR 3 reliability work without increasing source frequency.
**Architecture:** Keep fixed-delay single-worker polling and the existing SQLite outbox. Add OS startup exclusion, monotonic cycle measurements, explicit observation/check times and a shared HTTP cooldown.
**Tech Stack:** Python 3.11+, SQLite, existing httpx/aiogram/pytest; no new dependencies.
**Spec:** `docs/superpowers/specs/2027-01-01-notification-reliability-design.md`

## Global Constraints

- One bot/web process, SQLite, Python 3.11+, no new dependencies.
- Preserve 1000-event/24-hour outbox, generation acknowledgements and crash-repeat disclosure.
- Preserve pause-after-cycle semantics and minimum HTTP pause; no faster polling.
- Mini App unchanged; no real Telegram, secrets, personal sessions, paid APIs or trades.
- Keep stable checkout `/workspace/pAI-Gifts`; branch from merged PR #17.

## Review Focus

- Process crash must release OS lock without deleting the lock file (Task 1 subprocess test).
- Startup failure must release lock for a subsequent run (Task 1 integration test).
- A quota-blocked queue must retain its age after reopening SQLite (Task 2 restart test).
- Paused/skipped/error cycles must not invent successful observations (Task 2 timing tests).
- Exhausted retries and concurrent callers must not bypass Retry-After (Task 3 transport tests).

### Task 1: Single-process startup guard

**Files:** create `bot/process_lock.py`, `tests/test_process_lock.py`; modify `bot/main.py`, `tests/test_main_startup.py`.
**Interfaces:** `ProcessLock(path: Path)` context manager; `ProcessAlreadyRunning(RuntimeError)`. Main locks `data/bot.db.lock` before constructing storage/source/polling and releases on every exit.

- [ ] Add tests for same-path exclusion, distinct paths, normal/exception release and subprocess termination release, keeping the lock file.
- [ ] Run RED: `PYTHONPATH=/tmp/opencode/gifts-deps python3 -m pytest tests/test_process_lock.py -q` (missing module).
- [ ] Implement OS file locking with flock on POSIX/msvcrt on Windows; fail closed on unexpected OS errors.
- [ ] Add main integration regression: while locked return 1, print readable message, never open storage/run polling; run again after a failing startup.
- [ ] Run GREEN: process lock + main startup/no-token tests; commit by explicit paths.

### Task 2: Observable timing and delayed queue age

**Files:** modify `bot/services/notification_service.py`, `tests/test_notifications.py`.
**Interfaces:** optional `cycle_clock: Callable[[], float]`; NotificationStatus adds optional `last_cycle_seconds`, `last_start_interval_seconds` and `oldest_pending_age_seconds`, plus `interval_seconds: float`. No web API changes required.

- [ ] Add tests with fake monotonic/wall clocks: 7-second cycle, 67-second start interval; paused and overlapping calls do not overwrite measurements; failures record duration without last-success; persisted queue age survives restart.
- [ ] Add alert regression asserting observation timestamp precedes slow formatting and GET timestamp precedes send, while UTF-16 remains <=4096.
- [ ] Run RED: notifications tests (missing fields/timestamps).
- [ ] Measure only acquired active cycles; publish duration in finally under state lock; render timing and oldest-age in status. Add observation/GET UTC times to send suffix within existing size reserve.
- [ ] Run GREEN: notifications + web API compatibility tests; commit explicit paths.

### Task 3: Shared Retry-After and publication

**Files:** modify `bot/sources/thermos.py`, `tests/test_thermos.py`, `.env.example`, `README.md`, `docs/PROGRESS.md`.
**Interfaces:** existing source API unchanged; private global monotonic cooldown and whole-call serialization reuse existing request lock.

- [ ] RED: numeric/date cooldown after last allowed attempt must delay another endpoint; concurrent caller must wait after a slow request and honor response cooldown; stop interrupts wait.
- [ ] Implement shared deadline, captured when response arrives even when retries exhausted; serialize HTTP retry sequences and rate waits without blocking interrupt().
- [ ] GREEN: Thermos tests, full suite; retain all existing Retry-After cap/date/slow-response regressions.
- [ ] Document actual timing, lock scope, one Oracle service/working directory, no uvicorn/gunicorn workers, unknown cache freshness and unchanged crash window. Update progress.
- [ ] Run full pytest, compileall, node --check, bash -n, range diff --check; obtain independent read-only whole-branch review and fix Important issues test-first.
- [ ] Commit, push only feature branch, create PR against main, verify PR head/tree and refresh a verified full-history recovery bundle. Do not merge or start PR 4.
