# TON Center descending collection correction

User request `4.txt` supersedes windowed ascending ingestion. Project AGENTS.md
delegates ordinary implementation decisions without intermediate approvals.

## Approach

Use only public `/api/v3/actions?action_type=nft_purchase&sort=desc&limit=100`
and optional opaque cursor. Windowed asc/desc and unbounded asc time out;
neither a provider substitution nor retrying those routes solves this request.
Keep existing Python/httpx, single worker, SQLite, default-off configuration.

Keep `start_utime`/`end_utime` as **local** inclusive filtering arguments, never
HTTP parameters. Validate the complete page before returning any sales. Return
raw page min/max `trace_end_utime`, including skipped actions. Only finalized,
strict successful purchases in TON are saved; no marketplace inference.

## Progress invariants

- Extend existing `SalesCheckpoint` with nullable `watermark`: last fully read
  range upper bound. Keep window_start/window_end as frozen local scan bounds.
- New scan: last watermark minus 600s overlap (initial depth 24h), end now-300s.
  The delay defers very recent/unfinalized observations; no completeness claim.
- Walk descending with hard `max_pages` (default 1, configurable constructor
  integer 1..10). Use nonwaiting source readiness, including between pages:
  page budget is an upper bound, not a demand to block alert delivery.
- Commit each valid page, its continuation and watermark in one transaction.
  Partial scan preserves old watermark and exact frozen bounds/cursor on restart.
- Complete when no cursor remains or **all** raw page times are strictly below
  window_start. Equality remains eligible and is followed across pages to avoid
  dropping distinct same-second purchases. Mixed newer/in-range/older pages
  must not terminate early. On completion advance watermark to frozen end.
- Restart each completed scan at the newest page, so newer events omitted above
  the frozen end are eligible next scan. Clock rollback cannot lower watermark.
- Clock rollback hides relative-future saved observations at read time, never
  physically deletes them; clock recovery restores visibility without replay.
- Legacy rows (NULL watermark) discard the incompatible ascending cursor and
  replay from latest descending to the old window_start, retaining all sales.
  Never treat legacy partial end as completed coverage.
- Repeated/missing full-page cursor is a parse error, never successful progress.
  Failure/defer preserves last safe page; stop discards an in-flight page.

Keep 1 request/s gate, body cap 4 MB, timeout 15s, no redirects/API keys,
shared Retry-After and immediate background deferral. Retain 30d/10000 rows,
composite dedup, exact-NFT analysis and unknown expenses. Feed is sorted by LT;
time-based stopping assumes its trace-time locality, not proof of completeness.
Late indexing beyond overlap, cursor expiry and sustained catch-up are limits.

## Verification

TDD tests: HTTP params; client bounds with mixed times; raw skipped times;
same-time boundary across pages; max_pages/reopen continuation; failure after
one committed page; malformed page rollback; migration; repeated cursor;
cooldown/stop. Re-run source/storage/service/integration/analysis and full suite.
Live two-page request and source/parser plus SQLite smoke, no Telegram/accounts.
Push only pr4-onchain-sales, keep Draft, update docs/PR/recovery bundle, no merge.
