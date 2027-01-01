# TON Center Descending Collection Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace timing-out windowed HTTP with bounded restart-safe descending ingestion.
**Architecture:** Source validates raw pages and filters locally; SQLite saves
page/cursor/frozen bounds/completed watermark atomically; existing worker defers
when source is not due. Preserve stable checkout and PR branch per user workflow.
**Tech Stack:** Python 3.11+, existing httpx/SQLite/pytest; no new dependencies.
**Spec:** `docs/superpowers/specs/2027-01-01-toncenter-desc-design.md`.

## Global Constraints

- Work only on pr4-onchain-sales; no main push/merge, no new worker or accounts.
- Preserve strict purchase validation, 1 req/s, 4 MB cap, 15s timeout, no redirects.
- Keep exact-NFT analysis, composite dedup, retention 30 days / 10000 records.

## Review Focus

- Mixed-time pages and unsupported currencies must not falsely complete range.
- Same-second boundary spread across pages must not lose distinct identities.
- max_pages or cooldown must retain tail and last safe checkpoint after reopen.
- Legacy ascending cursor must never resume with descending order.
- Malformed pages/storage failure must not advance completed watermark.

## Tasks (inline execution, no intermediate owner permissions per AGENTS.md)

### Task 1: Source local filtering
Files: `bot/sources/{toncenter,models,base}.py`, `tests/test_toncenter.py`.
- [x] Add RED tests for descending params, inclusive local bounds, raw min/max,
  invalid times even on skipped actions; retain strict purchase/HTTP tests.
- [x] Run source tests RED; implement SalesPage oldest_utime/newest_utime and
  local-only range contract; run source tests GREEN.

### Task 2: Atomic progress and collector
Files: `bot/storage/database.py`, `bot/services/sales_service.py`,
`tests/test_sales_{storage,service,integration}.py`.
- [x] Add RED tests: migration, watermark rollback/reopen, max_pages=2 partial
  catch-up, mixed times and equal boundary, retry/defer after safe page.
- [x] Run targeted tests RED; add nullable watermark column with explicit insert
  column list, validate it and preserve sale+checkpoint transaction.
- [x] Implement bounded loop, frozen range, raw-time stop, monotonic completed
  watermark, legacy replay, nonwaiting readiness, per-page return count.
- [x] Run source/storage/service/integration/analysis GREEN; commit explicit files.

### Task 3: Live verification and publication
Files: `README.md`, `docs/{API_TONCENTER,PROGRESS}.md`, existing spec/plan notes;
external PR/recovery text and bundle under `/workspace`.
- [x] Live 1–2 pages, then exercise real adapter + temporary SQLite and report
  HTTP status/timing/counts and limits without publishing raw identities.
- [x] Update stale timeout notices, status wording, design/plan outcome.
- [x] Full pytest; compileall; node --check; bash -n; git diff --check.
- [x] Review change; commit/push only PR branch; update Draft PR #19.
- [x] Refresh bundle, verify and independently clone/compare HEAD; short report.

## Verification outcome

Implementation `3713055`, preceding Important fixes `e6ad474` already pushed.
Source RED7→GREEN, progress API RED36→GREEN, targeted115passed. Raw2pages200,
adapter+SQLite2pages200,187stored,cursorpartial/watermark0. Independent review
dc237e4..3713055: Critical0 Important1 Minor0,961passed62.79s. Clockrollback
deletion fixed in one pass: persistent failed-fetch/reopen/recovery regression
RED1→GREEN15 withstorage, full962passed28.33s; compileall/node/bash/rangediff exit0.
No re-review after fix. Draft remains, full24hcatchup/production unverified.
Fix `8cb5ef2` pushed; Draft PR body updated via REST (ghpr edit deprecated API).
Bundle verify+independent clone matched8cb5ef2; refresh after final doc commit.
