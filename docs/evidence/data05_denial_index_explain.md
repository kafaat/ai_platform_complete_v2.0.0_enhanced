# DATA-05 — denial read index: EXPLAIN (ANALYZE, BUFFERS) before and after v294

**What this is:** a local measurement on **synthetic** data. It is not a production measurement:
no production p95, no production row distribution and no production planner settings were read.

## Setup

- PostgreSQL 15 (`postgres:15` container), default settings (`random_page_cost = 4`).
- `audit_log` as built by v9 + v87: the five single-column indexes, `ENABLE` + `FORCE ROW LEVEL
  SECURITY` and the v87 `audit_log_policy`.
- Queries run as a `NOSUPERUSER NOBYPASSRLS` role with `app.current_tenant` set (RLS active).
- 2,000,000 rows over about 23 days. Tenant A owns 60% of rows, tenant B 0.5%, 200 other
  tenants share the rest. 5% of rows are `denial:*` (four kinds); the rest are login events.
- Table 170 MB. The new partial index is 4.9 MB.
- Each query was run twice; the second (warm) run is reported.

Queries are the ones in `services/sahool-platform/core/tenant_audit.py`:

- **page:** `WHERE tenant_id = $1 AND action LIKE 'denial:%' ORDER BY created_at DESC, id DESC LIMIT 200`
- **summary:** `SELECT action, count(*), max(created_at) ... GROUP BY action` for the same filter.

## Result

| Query | Tenant | Before: plan | Before: buffers | After: plan | After: buffers |
|---|---|---|---|---|---|
| page | B (0.5%) | bitmap on `idx_audit_tenant` + top-N sort | 8,132 | ordered index scan on the new index, no sort | 201 |
| summary (all time) | B (0.5%) | bitmap on `idx_audit_tenant` | 8,129 | index scan on the new index | 533 |
| page | A (60%) | bitmap on `idx_audit_tenant` + top-N sort | 22,714 | bitmap on the new index + top-N sort | 21,740 |
| page, `random_page_cost = 1.1` | A (60%) | — | — | ordered index scan on the new index, no sort | 76 |
| summary (all time) | A (60%) | bitmap on `idx_audit_tenant` | 22,700 | bitmap on the new index, sort spills to disk (2.4 MB) | 21,737 |
| summary, 1-day window | A (60%) | — | — | index scan on the new index | 945 |

The 200 ids returned, in order, are identical before and after for both tenants (md5 of the
ordered id list: A `181fba0b383ee2ffaf61f0c3eb7ea487`, B `7a7fe198462931a1d1064d175fd620fd`).

## What it shows

- For a tenant that is a small share of a long mixed log, the page read drops from 8,132 to
  201 buffers and the sort disappears.
- For the dominant tenant with **default** planner costs, the page read does **not** improve
  (22,714 to 21,740 buffers). The planner estimates 89 matching rows where 60,029 exist — the
  RLS policy qualifier is not estimable and the `LIKE` selectivity is underestimated — so it
  expects fewer rows than the limit and prefers bitmap + sort over walking the index in order.
  With `random_page_cost = 1.1` (a common SSD setting) the same query reads 76 buffers. The
  repository sets no `random_page_cost`; this change does not set one either.
- The index does not bound the all-time summary for a large tenant. The reader therefore now
  counts a stated window (`SAHOOL_DENIAL_SUMMARY_WINDOW_DAYS`, default 30) and returns
  `window_days` with the counts. A 30-day window covers this whole synthetic log; the 1-day row
  shows the bound a window gives.

## Not measured

- Production data volume, tenant skew, planner settings and latency percentiles.
- Write cost of the index under production insert rate (it indexes denial rows only).
- Whether any of the older single-column `audit_log` indexes is unused and could be dropped.

The reproduction SQL is the setup above; the CI witness that the index exists on the migrated
schema and serves the page order is
`tests_v9/test_v294_season_ledger_guard_and_denial_index_live_pg.py`.
