# ADR-0043 — Three dual-writer tables get one writer each

- **Status:** Proposed. The `audit_log` option was chosen by the owner (option A, 2026-12-22); the
  rest is an engineering decision recorded in the triage as `decision_owner: engineering`.
- **Date:** 2026-12-22
- **Scope:** `notification_delivery`, `market_sales_listings`, `audit_log`. The fourth dual-writer
  table, `field_tasks`, is the DATA-01 cutover programme and is not changed here.
- **Origin:** branch `claude/notification-delivery-single-writer-20261222`.

## Context

`docs/architecture/db_writer_ownership_triage.json` listed four tables with two writers. Running
the writer as the table owner's database role is not a fix: service ownership in the contract is
not table ownership, grants or RLS. Each case also had coupling that a write-only move would break:
a row lock held across a provider call, a lot lock shared with the custody sale, and RLS set in the
same transaction as the insert.

## Decision

| Table | Owner | Second writer | Decision |
|---|---|---|---|
| `notification_delivery` | sahool-platform | notification agent | The agent claims, sends and reports through one platform route (`/internal/notifications/delivery/attempts`). A claim token and expiry (v313) replace the row lock, so delivery stays at-least-once. |
| `market_sales_listings` | sahool-platform | market MCP server | The whole creation transaction (lot `FOR UPDATE`, remainder, insert) moves to the platform route `/internal/market/sales-listings`. The MCP server validates its tool arguments and calls it. |
| `audit_log` | sahool-platform | auth | Option A: auth appends to its own `auth_audit_log` (v314), with the same columns, RLS, FORCE and append-only trigger. `audit_log_all` (security_invoker view) reads both. History stays where it was written. |

Both platform routes need `SAHOOL_AGENT_TOKEN` and a tenant assertion on the platform-internal
channel, whose default callers now include `notification-agent` and `market-mcp`. The tenant
comes only from the assertion: a body tenant that differs is 403, an assertion signed for another
path is 403, and the service token without an assertion is 401
(`tests_v9/test_internal_tenant_assertion_w0_05.py`, over HTTP with real signed assertions).

The allowlist is per channel, not per route: `PLATFORM_INTERNAL_ALLOWED_CALLERS` (default
`ai_agronomist`, `supervisor-agent`, `notification-agent`, `market-mcp`) admits each of these
callers to every route that verifies a platform-internal assertion, so `market-mcp` could sign for
the delivery route and `notification-agent` for the listing route. The assertion still binds the
tenant, method and path, and each caller holds the shared key. Narrowing it to one route per
caller is a design change and is not made here; the two new defaults are pinned by tests so that
removing either fails.

## Alternatives

- **A documented interim bridge** (`mirror` + `status: interim-bridge`): keeps two writers, so it
  is an exception, not a fix.
- **`audit_log` as a declared shared append-only log** (option B): no update conflict, but two
  services keep write authority over one table. Not chosen.
- **Routing auth's audit rows through the platform over HTTP:** authentication would depend on the
  platform being up. Not chosen.
- **Two notification routes (claim, report):** the platform domain-route budget (623) is a ratchet
  that is not raised; one route costs one entry.

## Consequences

- `db_writer_ownership_guard`: 65 → 63 violations, baseline lowered. Three entries go
  (`audit_log::auth`, `market_sales_listings::mcp_servers`, `notification_delivery::agents`) and
  one comes in: `notification_delivery::shared`, because the claim and report statements
  (`CLAIM_SQL`, `REPORT_SQL`) live in `shared/notification_delivery_state.py`. Only the platform
  router imports them at run time, but the guard attributes a file to its top-level directory, not
  to its importer, and has no way to do otherwise. The entry is a measured attribution, not a
  second writer; it is baselined rather than hidden.
- Platform domain routes: 622 of 623.
- Readers of auth events must read `auth_audit_log` or `audit_log_all`; the platform's denial
  reads are unaffected (only the platform writes denials).
- **Deploy order:** migration v314 must be applied before the auth code that writes
  `auth_audit_log` ships. Without the table, every audit insert fails; `audit_log()` logs the
  error ("audit_log row LOST"), counts it in `sahool_auth_audit_write_failures_total` and
  returns false, so authentication keeps working but its audit
  rows are lost until v314 is applied. v313 (claim columns) likewise precedes the platform's
  attempt route and the agent that calls it.
- CI runs `tests_v9/test_auth_audit_log_live_pg.py` in its own step as the restricted role, with
  `AUTH_AUDIT_LOG_CERTIFICATION_REQUIRED=1` turning a skip (or an app role that bypasses RLS)
  into a failure; before, the module skipped in CI.
- A malformed claim or report payload on the attempt route is 422, as a malformed body is.
- Measured on PostgreSQL 16 with every migration applied, as a NOBYPASSRLS role: the live tests
  named in each commit, including concurrent-claim and concurrent-listing races.
