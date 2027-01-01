# Candidate ranking Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add two-level listing comparisons and exact-NFT local context to scan messages without hiding distinctive finds or implying profit.

**Architecture:** Pure comparison and shared sorting key; optional context on ScanHit. Local SQLite history adapter and bounded shared text blocks. Existing scanner filters, outbox/FIFO/GET, and web payload schema remain intact.

**Tech Stack:** Python 3.11, dataclasses, Decimal, existing SQLite/pytest; no new dependencies.

**Spec:** `docs/superpowers/specs/2027-01-01-candidate-ranking-design.md`, approved with `/workspace/5.txt`.

## Global Constraints

- Stable checkout `/workspace/pAI-Gifts`, branch `pr5-candidate-ranking`, base `59fadee`; preserve ignored ledgers and bundles PR 1–4.
- No new HTTP requests at alert delivery, infrastructure, dependencies, paid services, secrets, personal account, wallets or trades.
- Two levels: known model+backdrop+symbol first, known model+backdrop only if exact absent. Show alternative market and scope up to 100 loaded lots.
- User filters remain AND; requested monochrome ranks curated > icon > fallback; score precedes discount, no history-derived liquidity bonus.
- Prices int/Decimal; never net estimate in PR5; always «маржа неизвестна».
- Existing FIFO, first indexing, generations, claims, 24h TTL and delivery limits remain unchanged.
- Mini App UI unchanged; API sorting uses shared key without new JSON fields. News radar and personal trade journal follow separately.

## Review Focus

- Missing symbol must permit model+backdrop fallback, but missing model/backdrop must never create a fictitious match (Task 1).
- Duplicate NFT under different IDs or a more expensive complete copy must not inflate reference price/count (Task 1).
- Curated monochrome without a pair must stay above a discounted fallback under explicit monochrome (Task 2).
- Restart/changed GET-price must retain the original comparison snapshot and FIFO, not recalculate profit or lose disclaimer (Task 3).
- Long emoji attributes and labels must not exceed 4096 UTF-16 units or strip mandatory caveats/history provenance (Task 3).

## Files and interfaces

- New `bot/services/candidate_ranking.py`: `ListingComparison(alternative: Lot, level: str, count: int, discount_percent: Decimal)`, `compare_listing(lot: Lot, sample: tuple[Lot, ...]) -> Optional[ListingComparison]`, `candidate_sort_key(hit) -> tuple`. No storage/network dependencies.
- New `bot/services/candidate_history.py`: `LocalHistory` immutable context and `read_local_history(storage, address: Optional[str], *, now: int) -> LocalHistory`; no network, catch local read failures.
- New `bot/services/candidate_formatting.py`: bounded block formatting with source/dates/markets/scope and mandatory margin-unknown; common UTF-16 helpers in existing formatting.py.
- Modify scanner_service.py: optional comparison/history/observed_at/scope/requested_priority fields on ScanHit, optional now_provider constructor, enrichment after filters and shared sort; retain defaults for existing callers.
- Modify web/api.py sorting only; notification_service.py sender text budget and accurate generic margin caveat only.
- Tests: new `tests/test_candidate_ranking.py`, `tests/test_candidate_context.py`, `tests/test_candidate_messages.py`; extend tests/test_scanner.py, tests/test_web_scan.py, tests/test_notifications.py for integration.

### Task 1: Pure two-level comparison and sort

- [ ] Write failing tests in `tests/test_candidate_ranking.py` using make_lot/replace: exact alternative at 10 TON wins over different-symbol 9 TON; missing-symbol fallback; unknown model/backdrop => None; cross-market label context; copies by gift_key/address excluded; cheapest incomplete copy not replaced by expensive complete one; count unique alternatives; equal/negative gaps; 1 nano and deterministic ties.
- [ ] Run `PYTHONPATH=/tmp/opencode/gifts-deps python3 -m pytest tests/test_candidate_ranking.py -q` and record RED (missing module/API).
- [ ] Implement comparison on positive-int prices, deterministic cheapest-copy dedup before matching. Normalize address/name. Sort key: requested mono quality desc, score desc, positive gap desc, price asc, collection/market/id asc. Exact level count excludes fallback alternatives.
- [ ] Run target tests GREEN; commit module/tests by explicit paths.

### Task 2: Scanner and local history integration

- [ ] Write failing `tests/test_candidate_context.py`: real temporary SQLite history address-only, missing/invalid address, raw/friendly equivalence, future/expired exclusion, local read failure, checkpoint unknown/partial, old history with no active collector. Verify no network and no score bonus.
- [ ] Add scanner regressions: alternative above budget across pages; catalog mono without comparison precedes discounted icon/fallback; explicit nice/rare filters retain findings; no storage still scans; observed_lots preserved and clocks injected once.
- [ ] Run context/scanner tests and record RED for missing contexts/fields.
- [ ] Implement LocalHistory with status/count/min/median/max/first/latest/markets/checkpoint note, reusing analyze_sales without changing replay. Attach cached contexts per normalized address and same scan time. Add optional fields and shared key to scanner, preserving old filters.
- [ ] Replace API aggregate sort with candidate_sort_key; add one/multi-collection endpoint regression preserving response keys and curated priority.
- [ ] Run context/ranking/scanner/web scan tests GREEN and commit explicit paths.

### Task 3: Useful bounded messages and durable snapshots

- [ ] Write failing tests `tests/test_candidate_messages.py`: exact/fallback labels; both markets; «на 20% дешевле альтернативы» for 8 vs 10; no pair distinct from zero; 30d history dates/source/unknowns; no fictitious net; tiny positive gap display; output within UTF-16 including huge emoji names and matching shown buttons.
- [ ] Add notification regression with saved scan rule: baseline no alerts, queue original 8vs10 comparison with history, close/reopen, GET drops to7, retry then deliver old snapshot with explicit GET7, FIFO and existing TTL intact; old payload readable. Assert extra history HTTP calls absent and <=4096 UTF-16 with reserved prefix/suffix.
- [ ] Run new tests RED; implement shared blocks and utf16_length/clip_utf16 helpers; bound optional labels individually, keep comparison/history/caveats atomic; fit /scan whole candidate blocks with matching buttons. Scan alert body <=3000 UTF-16 to leave space for outbox suffix.
- [ ] Keep existing floor/reason provenance. Mark local-only source snapshot, margin unknown, collection/model demand unknown. Remove contradictory generic «без истории продаж» from delivery suffix: generic text says history (if present) is reference only, costs unknown. Existing filter disclaimers unchanged.
- [ ] Run new tests plus notifications/scanner/router/static regressions GREEN; commit explicit paths.

### Task 4: Verify, review, publish, recover

- [ ] Update README, docs/API_TONCENTER.md and docs/PROGRESS.md with actual ranking semantics, local-only history, limits/FIFO, 5.txt changes, and next radar/journal scope.
- [ ] Run full `PYTHONPATH=/tmp/opencode/gifts-deps python3 -m pytest tests/ -q --tb=short`, `python3 -m compileall -q bot tests`, `node --check webapp/app.js`, `bash -n start.sh`, `git diff --check 59fadee` and record actual output.
- [ ] Independent whole-branch read-only review against approved spec/5.txt; reproduce any Important with RED→GREEN before fix. No deployment/live claims from offline tests.
- [ ] Final checks, commit/push only pr5-candidate-ranking; create/update PR with known limits and review evidence. No merge without new owner authorization.
- [ ] Create `/workspace/pAI-Gifts-pr5.bundle`, verify and independently clone/compare HEAD; write PR body/recovery instructions alongside bundle, preserve older bundles. Report commits/files/tests/limits/PR.

## Execution and self-review

Inline/native execution follows existing AGENTS owner workflow (no intermediate owner permissions for ordinary code); fresh independent whole-branch review before publication. Stable checkout preference preserved instead of new worktree; weaker filesystem isolation is disclosed. Spec coverage maps comparison→1, priorities/history/API→2, messages/snapshots/limits→3, docs/review/recovery→4. Signatures above are the cross-task contract. No unresolved product questions; tests pin all five review-focus cases.
