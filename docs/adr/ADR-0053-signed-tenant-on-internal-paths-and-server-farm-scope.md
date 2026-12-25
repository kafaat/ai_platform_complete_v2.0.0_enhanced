# ADR-0053 — Internal paths prove their tenant with the W0-05 signed assertion, and farm scope comes from the server

- **Status:** Accepted as direction (owner decision, 23 December 2026, option 1 for F180-N06);
  implemented in source on branch `claude/signed-tenant-and-farm-scope-20261223`, not merged,
  not deployed. Merge and deployment are held by the owner.
- **Date:** 2026-12-23
- **Scope:** `shared/security/gateway_deps.py` (the receiver), `services/ai_agronomist/main.py`,
  `services/knowledge-graph/main.py`, `services/rag-retrieval/main.py`,
  `shared/knowledge/georag_evidence.py` (a caller), `nginx/nginx.v9.conf` (the graph location),
  `services/sahool-platform/api/farm_scope.py`, `api/routers/regional_bulletin.py`,
  `api/routers/simple_farm_book.py`.
- **Gaps:** INTERNAL-SERVICES-TRUST-CLIENT-X-TENANT-ID-WITHOUT-TOKEN-01 (DT-08 / AI-18) and
  FARM-SCOPE-NO-SERVER-GRANT-01. Package F180-N06, permissions carrier C-F180-06 (with F180-N04,
  DATA-01 and #1999).

## Context

1. **Tenant from a header.** The advisor (`ai-agronomist` `/v1/query`, `/v1/chat`,
   `/v1/explain`, `/v1/recommend` and the four `/v1/approvals/*` routes), the knowledge graph
   (`GET /v1/edges`, `POST /graphql`) and rag-retrieval (`POST /v1/search` and `/v1/ingest` for
   service callers) took the tenant from `X-Tenant-Id` alone, or from `X-Tenant-Id` behind the
   shared `SAHOOL_AGENT_TOKEN` that about twenty services hold. The gateway clears and re-injects
   the header from the JWT, so the risk was any container on the internal network acting for
   any tenant.
2. **Farm scope from its absence.** `regional_bulletin._farm_scope` read `farm_ids_access`
   through `core.authorization.farm_restriction`, whose unhydrated contract is "empty means every
   farm of the tenant". `get_current_user` never fills the list; only `api.farm_scope.load_farm_scope`
   does, and only while `SAHOOL_FARM_SCOPE_ENFORCE` is on (default off). So every user without a
   hydrated scope aggregated over every farm. The farm book's write and receipt checks
   (`_may_write_on_farm`, `_may_link_receipt`) had the same reading, and the write check ran
   before any connection, i.e. always on the unhydrated user.

## Decision

### 1. One receiver, the W0-05 one, on every affected path

The platform's W0-05 receiver (`AssertionChannel`, `verify_request_tenant`, `request_path` in
`services/sahool-platform/api/service_token_auth.py`) is lifted unchanged in behaviour into
`shared.security.gateway_deps` so services outside the platform can use it. No new crypto and no
new header: `X-Tenant-Assertion` from `shared.security.service_tenant_assertion` (HMAC over
caller, tenant, method, raw path and `X-Request-Id`, 60 s, nonce), `X-Service-Name` against the
hop's allowlist. One key per receiving hop:

| Hop | Key (rotation via `_PREVIOUS_KEY`) | Allowed callers (default) | Nonce store |
|---|---|---|---|
| → ai-agronomist | `AI_AGRONOMIST_TENANT_ASSERTION_KEY` | none (no service caller today) | `AI_AGRONOMIST_TENANT_ASSERTION_REDIS_URL` |
| → knowledge-graph | `KNOWLEDGE_GRAPH_TENANT_ASSERTION_KEY` | `ai_agronomist` | `KNOWLEDGE_GRAPH_TENANT_ASSERTION_REDIS_URL` |
| → rag-retrieval | `RAG_RETRIEVAL_TENANT_ASSERTION_KEY` | `ai_agronomist`, `local-ai-rag`, `sahool-platform` | `RAG_RETRIEVAL_TENANT_ASSERTION_REDIS_URL` |

Codes are W0-05's: hop key not configured 503 (`<hop>_tenant_assertion_unavailable`); no
assertion 401 (`tenant_assertion_required`); caller outside the allowlist, missing tenant,
assertion for another tenant, method, path or request id, expired or replayed 403. A body tenant
other than the asserted one stays 403 `tenant_mismatch` (the handlers' existing
`resolve_trusted_tenant`).

**Gateway users.** The advisor and graph are also reached through nginx. There the tenant comes
from the user's access token, verified in the service with `shared.security.access_tokens`
(the rag-retrieval `/v1/search` precedent), and `X-Tenant-Id` may only echo it (403
`tenant_mismatch`; an invalid token 401 `access_token_invalid`). nginx already forwarded
`Authorization` to the advisor; the graph location now forwards it too.

**Roll-out** follows the staging of field-management `_require_tenant` and decision-service
`_verify_worker_identity`: in development with the hop key unset, a header-only request keeps
working (and a user token that cannot be verified falls back to it); once the key is set, or
always in production, a header-only request is 401. **Default:** development permissive,
production enforced.

### 2. Farm scope comes from the server

`api.farm_scope.require_server_farm_scope(conn, user)` hydrates the user's scope inside
`tenant_connection` whatever `SAHOOL_FARM_SCOPE_ENFORCE` says, from the existing
`farm_access_grants` table (v287, keyed by the JWT `sub`, under RLS), with the repository's own
semantics: the owner keeps every farm of the tenant (as `load_farm_scope` and
`sc_farm_visible`), any other role (admin included) gets exactly its active grants, no grant
means no farm, and without v287 a non-owner's request is refused (503
`farm_scope_unavailable`) instead of widened. It does not set `app.enforce_farm_scope`: the RLS
switch stays with the operator flag. The regional bulletin and the farm book now decide farms
only on such a scope; an absent scope is a refusal, never "every farm".

### 3. The approver's identity is signed (B3, owner decision 2026-12-23, option 1)

The advisor's approval routes took the approver from `X-User-Id` / `X-User-Role`: a viewer's
token with a forged `X-User-Role: owner` approved, and `refuse_self_approval` compared the
requester with a header. `shared.security.gateway_deps.verified_approver(request, tenant=...)`
now returns `VerifiedIdentity(user_id, role, tenant_id, signed)` from the access token the auth
service signed (`sub`, `role`, `tenant_id`, the same verifier as above). This reuses the most and
is already signed; the gateway edge attestation (`require_attested_reviewer`) was not chosen
because it carries no tenant, maps roles to `season-reviewer` only, and needs a per-route
`auth_request` and canonical path in nginx.

* The identity is bound to the route's tenant (an assertion for tenant A with a user of tenant B
  is 403 `approver_tenant_mismatch`) and to the gateway's `X-Tenant-Id`.
* Headers never decide: when a signed identity exists, an `X-User-Id` or `X-User-Role` that
  contradicts it is 403 `approver_identity_mismatch`; one that agrees is redundant.
* Production without a signed identity is 401 `verified_approver_required`; development keeps
  the gateway headers (no signature to prefer), as before.
* `refuse_self_approval` compares the stored `requested_by` with the signed `sub`, and the
  requester stamped on a new approval (`/v1/query` and peers) is the signed `sub`
  (`verified_user_id`), never a header in production.
* What it does not bind: the decision. A token proves who acts, in which tenant and with which
  role; the decision is bound server-side by the stored approval (id, tenant, input hash) and
  the audit row names the signed user. A token is valid until it expires; revocation is
  checked by the gateway's `auth_request`, not here.

**Where the carrier calls it.** Platform routes already verify the JWT themselves
(`platform_runtime.get_current_user` returns a `UserSchema` from the signed token), so for them
`verified_approver` is the same identity; the hooks are:

* #2011 `services/sahool-platform/api/routers/decision_review.py::_approver_identity` (its HOOK
  names this function) and `services/decision-service/main.py` review route, which today reads
  `X-Reviewed-By` (`reviewed_by = (x_reviewed_by or "").strip()`): the decision service is a
  non-platform service, so it calls `verified_approver(request, tenant=tenant)` and takes
  `user_id` from it instead of the header.
* #2003 `services/sahool-platform/api/routers/irrigation.py::record_water_quality_sample`
  (`actor_id=str(user.user_id)` passed to `record_water_quality` / `_approve`): `user` is the
  platform's verified JWT user; no header is read, so the change is a comment and a test that a
  forged `X-User-Id` does not change `decision_grade_approved_by`.
* #2004 `services/sahool-platform/api/routers/irrigation_engineering.py` manual transitions and
  confirm (`str(user.user_id)` as `actor_id`): same as #2003.
* #2006 `services/soil-service/routers/p5_certification.py::approve_sensor_calibration` takes
  `approved_by=payload.get("approved_by")` from the body behind `X-Agent-Token`: this one needs
  it — `approved_by = verified_approver(request, tenant=tenant_id).user_id` (soil-service is not
  the platform), with the body value refused when it differs.

### 4. Every reader of a farm scope

Besides the bulletin and the farm book's writes, the readers that read an absent scope as every
farm are fixed:

* `core/recommendation_bridge.py::authorize_and_deliver` and
  `core/internal_orchestrator.py::orchestrate_recommendation` refuse a farm when the user's
  scope was not loaded from the server (`deny_unloaded_farm_scope`; an empty or absent
  `farm_id` is not farm-scoped), and the two recommendation routes load the scope
  (`require_server_farm_scope`) before the core decides.
* `api/routers/simple_farm_book.py` reads (entries, monthly, balances, export) filter on the
  server scope (`_farm_scoped`): the owner every entry, others the farm-less entries and their
  granted farms' entries.

## Alternatives

- **A service token per caller instead of the assertion.** Rejected by the owner (option 2): a
  second scheme beside W0-05, and a token does not bind the tenant or the request.
- **Gateway-minted assertions (auth `auth_request` signs per route).** Not chosen now: it needs
  a canonical path per nginx location and auth changes; the verified user token gives the same
  proof with existing components. Can follow if services must stop holding the JWT verifier.
- **Flip `farm_restriction`'s unhydrated contract in `core.authorization`.** Every domain caller
  of `authorize` would change at once (and the file belongs to the F180-N04 work). Listed for
  the carrier instead; the two readers that act on a farm scope are fixed here.
- **Hydrate in `tenant_connection` for every request.** Same blast radius as above; the flag's
  preconditions (#1579) are owner decisions.

## Consequences

- A container holding only `SAHOOL_AGENT_TOKEN` can no longer name a tenant on these twelve
  paths once the hop key is set (or in production).
- In production the services need the hop keys, a nonce store and the access-token verifier
  (`JWT_PUBLIC_KEY`) before this is deployed; otherwise service calls answer 503 and gateway
  calls to the advisor and graph answer 503. The compose file is owned by #1999, so those
  variables are listed for the carrier.
- Non-owner users without grants see no farm in the regional bulletin and cannot write farm-book
  entries on a farm until grants exist (`scripts/ops/farm_access_backfill.py`).
- New requirements: `PyJWT[crypto]==2.15.0` (advisor, graph) and `redis==5.3.1` (graph,
  rag-retrieval), checked with `pip-audit -r` (no known vulnerabilities).

## Left for the carrier (files owned by open pull requests)

- `services/ai_agronomist/ai_evidence_runtime.py` (#2007/#2008): the graph call (`GET
  /v1/edges`) and the rag call (`POST /v1/search`) must send
  `tenant_assertion_headers(key=os.getenv("KNOWLEDGE_GRAPH_TENANT_ASSERTION_KEY"|"RAG_RETRIEVAL_TENANT_ASSERTION_KEY"), service="ai_agronomist", tenant_id=tenant_id, method=..., path="/v1/edges"|"/v1/search")`
  as it already does for the platform (`_platform_tenant_headers`).
- `services/local-ai-rag/main.py` (#2007/#2008): the same for `/v1/ingest` and `/v1/search`, as
  `local-ai-rag`.
- `docker-compose.v9.yml`, `.env.example` (#1999): the three hop keys (and `_KEY_ID`) on each
  receiver and its callers, the three `_REDIS_URL` nonce stores, and `JWT_PUBLIC_KEY` on
  `sahool-ai-agronomist` and `sahool-knowledge-graph`.
- `services/sahool-platform/api/service_token_auth.py` (#1999): import `AssertionChannel`,
  `verify_request_tenant`, `request_path` and `verify_channel_tenant` from
  `shared.security.gateway_deps` instead of keeping its own copy (same behaviour; its
  `_claim_once` is the channel's `PLATFORM_TENANT_ASSERTION_REDIS_URL`).
- `services/sahool-platform/core/authorization.py` (#2011, lines 393-395 on main): replace the
  unhydrated branch so an absent scope is no farm:

  ```python
  def farm_restriction(user: UserSchema) -> frozenset[str] | None:
      if user.farm_scope_loaded:
          return None if user.farm_access_all else frozenset(user.farm_ids_access)
      return frozenset()  # F180-N06: not loaded from the server = no farm (was: every farm)
  ```

  and flip `tests_v9/test_farm_access_scope.py::test_legacy_unhydrated_user_keeps_every_farm_of_its_tenant`
  to expect `frozenset()`, a refused `authorize(..., farm_id=...)` and `farm_access == []`. Every
  caller that acts on a farm loads the scope first (sections 2 and 4).
- The four approval paths listed in section 3 call `verified_approver`.

## Carrier wiring (C-F180-06, 2026-12-23)

The section above is done in the carrier, with two differences from its text, both found while
wiring:

1. **The approver's token has its own header on the decision-service hop.** `Authorization`
   there is the service credential (`_service_token_guard` compares it with
   `DECISION_SERVICE_AUTH_TOKEN`), so it cannot carry the user. The platform forwards the user's
   access token in `X-Approver-Authorization`, and `verified_approver(..., token_header=...)`
   verifies it with the same verifier. `X-Reviewed-By` may only repeat the signed user; one that
   contradicts it is 403. `DECISION_REQUIRE_SIGNED_APPROVER` (on in compose and Helm, and implied by
   production) makes a review without it 401. It is a switch of its own because
   decision-service does not receive `SAHOOL_ENV` in compose, and passing it would change
   unrelated behaviour (startup authentication, worker assertions).
2. **The platform keeps one nonce store for its two channels.** `api/service_token_auth.py` uses the
   shared receiver, but not its default store lookup: `EDGE_SYNC` has no store of its own, so the
   default would answer 503 on `/v1/edge/sync` in production. Both channels consume nonces in
   `PLATFORM_TENANT_ASSERTION_REDIS_URL`, as before.

Also wired: the Helm chart (it deploys the same services with `SAHOOL_ENV=production` and passed none
of these keys), one Redis ACL user per new receiver (`sahool-knowledge-graph` db 7,
`sahool-rag-retrieval` db 8), and the three operator probes that search rag-retrieval directly.
The advisor's own hop key stays optional: it has no service caller, and gateway users prove their
tenant with their access token.

**Not covered:** `POST /v1/learning/activation-requests/{id}/review` in decision-service still takes
its reviewer from `X-Reviewed-By`; the owner decision covers decision approvals.

**Before deployment** (each is a refusal if missed, never a widening): the two hop keys and two Redis
passwords; `JWT_PUBLIC_KEY` reachable by the advisor, the graph and decision-service; v313, v314, v315
and v317 applied; and farm grants filled in (`scripts/ops/farm_access_backfill.py`), since a non-owner
without a grant reaches no farm **on the converted paths**: the regional bulletin, the farm book and
the two recommendation routes.

**The other paths follow `SAHOOL_FARM_SCOPE_ENFORCE`, which is off by default.** With it off a manager
without a grant still lists every farm and field of the tenant and can create a weather task on a farm
they were not granted, as before this ADR.

## Carrier wiring (C-F180-02, 2026-12-23)

Building and approving a probe calibration (`soil-service`, SM-03) take the person from their
access token in `Authorization`; that header is free on this hop, where the service credential is
`X-Agent-Token`. `built_by` and `approved_by` in the body may only repeat the signed person (else
403). `SOIL_REQUIRE_SIGNED_APPROVER` (on in compose and Helm, implied by production) makes a request
without one 401. The record says how each person was known, and a signed approver never approves a
candidate whose builder was only declared: the two could be one person.

## Follow-up to the carrier's independent review (2026-12-23)

- **Who checks the farm scope of a task.** Tasks are written by their owner, field-management-service.
  In the carrier alone, with `SAHOOL_FARM_SCOPE_ENFORCE` on, that service enforced no farm scope, so a
  manager could have a task created on a field with no farm (through the platform) or on any farm (through
  the owner's public routes). Every path now, all on the rule of v287 (`sc_field_writable`):

  | Path that creates or changes a task | Check before the first write |
  |---|---|
  | `POST /api/v1/weather/tasks/from-operation-plan` | platform, `refuse_unwritable_field` |
  | `POST /api/v1/work-orders/from-recommendation` with `create_field_task` | platform, the same check, on the work order and again on its task |
  | `PATCH /api/v1/tasks/{id}` | platform, `_refuse_invisible_task` (visible and writable, else 404) |
  | `/api/v1/field-tasks/...` pin assignment, accept, reassign, finding | field-management-service, `fm_gateway.refuse_unwritable_field`, in a transaction that has the scope on |
  | field-management-service `/internal/field-tasks/tasks` (create, change) | none of its own: its only caller is the platform, which checked above |
  | `POST /internal/field-tasks/scouting` (from vegetation-analysis-service) | **none**: a service asks, no user is named; tenant-wide |

  The answer is 403 `farm_access_denied` on a field with no farm, and 404 for a farm the caller was not
  granted. The field's row is locked from the check until the write is done, so it cannot move to another
  farm in between; a grant revoked in that moment still counts. The platform holds that lock while the
  task's owner answers, so with the switch on an edit of the field waits for that answer (at most the
  platform's 15 s limit on the call, more when other requests for the field follow at once). A request for
  a task waits at most 2 s for an edit that is still open, then answers the same 503 as below.
- **Before `SAHOOL_FARM_SCOPE_ENFORCE` is switched on** (the owner's decision; off by default). All of:
  1. this follow-up is deployed in **both** sahool-platform and field-management-service, and the switch
     has one value in both: `SAHOOL_FARM_SCOPE_ENFORCE` in compose, `global.farmScopeEnforce` in Helm;
  2. v287 is applied (without it the switch does nothing but log) and the grants are filled in, for
     field workers too: assigning an inspection does not check that the assignee has a grant, and one
     without it cannot accept or report. `scripts/ops/farm_access_diff.py` exits 0;
  3. fields, tasks and ledger entries with no farm have one, or it is accepted that only the owner
     writes on them;
  4. the modules that set the tenant themselves, listed in `services/sahool-platform/api/farm_scope.py`, and the
     service-to-service scouting path above are moved under the scope or declared tenant-wide. So are **all**
     manual irrigation routes, and decisions: recording, reviewing and approving them, and their review
     queue. With the switch on, a manager granted farm A alone could do these on farm B. Their tables have no
     farm policy, or the answer comes from decision-service, which applies none. The full list belongs to the
     follow-up that puts them under the scope, and the switch stays off until that follow-up is deployed;
  5. the six preconditions of #1579 hold (legacy farm-less rows, no automatic grants, backfill as the
     migration owner, colliding grant keys, the non-composite foreign key, the owner-only bypass);
  6. every item under "Not covered, open before the switch goes on" below is closed or accepted by the
     owner. Four that were named here are closed in the code: a sync that dropped another user's waiting
     edit ("The offline journal" below), the valve and schedule routes ("Valves, schedules and commissioning"
     below), the remote-sensing workspace and the dead-letter routes ("The readers without a farm of their
     own" below). `remote-sensing-workspace-bff` and sahool-platform are deployed together before the switch
     goes on: when either is older, the workspace shows every field of the tenant, as before, and says
     nothing about it;
  7. nothing shows a user the answers of actuator-service as they come. `GET /v1/openings/unconfirmed-closes`,
     `GET /v1/commands` and `GET /v1/commands/{command_id}` take a user's token and answer for the whole tenant:
     that service knows no farm. Nothing in this repository calls them today, neither the platform nor a
     screen, so there is no reader to filter yet. `/api/actuator/` is not in `nginx.v9.conf`; the light and
     unified files open it to private addresses only. The first reader is a platform route that leaves out
     the rows the caller may not see (`visible_rows`): an unconfirmed close names its `field_id`; a command
     names only its `device_id`, so its field is read from `iot_devices`, or the service adds it.

  A condition of its own, with the switch on or off: **nothing may consume `task` execution requests until
  the consumer takes the field from the decision.** decision-service compares the field of an `equipment`
  request with its decision's, but not that of a `task`. Nothing claims `task` requests today.

  To go back: switch it off in both services before v287 is taken down, and restart them.
- **A field the server cannot find is refused for non-owners only.** On the two recommendation routes a
  non-owner who names an unknown field, or another tenant's, gets 404. The tenant's owner gets 200, and
  the recommendation is stored in the owner's own tenant under that `field_id`; nothing of the other
  tenant is read or written.
- **One decision record per weather task, and it is the task's own.** The id is derived from the
  tenant, the request, the user and the decision itself, so the same request on the same forecast is one
  record, and a newer forecast never answers with an older record. A decision is recorded only while the
  request has no task (requests with one key take turns). The task's owner keeps the decision id the task was
  created from and returns it to a replay, which answers with that record. An id that already names
  another record is refused (409 `decision_id_conflict`; decision-service's own 409 in strict mode).
- **Equal requests take turns, for a bounded time, also with `SAHOOL_FARM_SCOPE_ENFORCE` off.** The first
  request of a key holds its lock, and a database connection, until the task's owner has answered. An equal
  one waits for it at most 2 s (`LOCK_WAIT_S` in `api/idempotency.py`), then answers 503 `write_in_progress` with
  `Retry-After` and writes nothing; its retry gets the first one's task, or creates it if that one
  failed. Once the task exists its replays do not wait for one another. Measured with 20 equal requests and an owner that takes 1.5 s: 32.9 s before
  the bound, 3.4 s after.
- **Limits of the decision record.** A task created before this release, or by a field-management-service
  older than it, carries no decision id: its replay answers `weather_decision_id: null` with no reason, and
  records nothing. Decision-service commits before the task is created, so an attempt whose task fails leaves a
  decision without a task there (or in its mirror). If the owner created the task but its answer was lost,
  the platform's row was rolled back: a retry on the same forecast records it again, and one on a newer
  forecast answers `weather_decision_id: null`. If that answer was lost by a timeout and the owner is still
  working when the retry comes, the retry's own decision can stay without a task.
- **Key rotation in Helm.** Each receiver can take its hop's previous key
  (`global.optionalSecretRefs`, empty by default), as in compose.

## Decisions, their review and manual irrigation follow the farm grants (2026-12-24)

Measured by a reviewer on the carrier (#2038, `d0eea6ed3`) with `SAHOOL_FARM_SCOPE_ENFORCE` on: a manager
granted only farm A could, on farm B of the same tenant, record a decision, see it in the review queue,
approve it, plan it, and create, start, stop, confirm and verify its manual irrigation. The tables of
decisions and of manual irrigation carry tenant RLS only, and decision-service writes and reads with a
connection of its own. The owner's decision F180-N06 covers them too.

One rule, asked of the row's field in `api/farm_scope.py` with the checks this ADR already has:

- a **read** follows the v287 policy on `fields`: a list leaves the row out before its limit and its count,
  one row that is not visible answers the route's own "not found";
- a **write** follows `refuse_unwritable_field` (same lock of the field row, same `sc_field_writable`) before
  its first row: 404, the route's own, for a farm that was not granted, 403 `farm_access_denied` for a field
  with no farm. When decision-service is the writer, the field is asked right before the call and nothing is
  held during it (see below);
- a row whose field cannot be resolved is the owner's; the owner keeps every farm; with the switch off
  nothing is asked, locked or changed.

The decision tables are moving to decision-service, and the platform's reads of them are frozen
(S5-EXEC-01: 25 reads, 6 writes). The scope adds no reader: the question about `decision_record` and
`outcome_record` is asked in `api/routers/decision_record.py`, the one about `dispatch_decisions` in
`api/routers/decision_dispatch.py`, the one about `recommendation_outcomes` in
`api/learning_feedback.py`, which read those tables before it, and `api/farm_scope.py` and the other
routers use what they ask. When a table moves, its question changes in one place.

| Route | With the switch on |
|---|---|
| `GET /api/v1/irrigation/engineering/manual-executions` | list |
| `POST .../manual-executions` (reserves nothing yet) | write, on the plan's field |
| `POST .../manual-executions/{id}/transition` (approve books the well reservation, start, stop, cancel) | write, before the reservation |
| `POST .../manual-executions/{id}/confirm` (settles the reservation), `/verify`, `/reconcile` | write, also on a replayed booking |
| `GET /api/v1/decisions/review-queue` | list, from decision-service's longest page (200); `truncated: true` when that page was full |
| `GET /api/v1/decisions/{id}/agronomic-evidence` | one row |
| `POST /api/v1/decisions/{id}/review` (approve, reject), `/execution-plan` | write; not found before its kind or the specialty it needs is told; a plan also asks for the `field_id` in its `constraints` |
| `POST /api/v1/execution-plans/{id}/authorize-dispatch` | write; the plan of another decision is not found |
| `POST /api/v1/dispatch-authorizations/{id}/execute` (first call and replay) | write; the same for an authorization; also asks for the `field_id` in its `command_payload`, of a task too; the water check before it is not asked about a field that is not visible |
| `POST /api/v1/execution-requests/{id}/verify-outcome`, `POST /api/v1/outcomes/{id}/learning-attribution` | write; the same for a request |
| `POST /api/v1/decision/record`, `POST /api/v1/outcome/record` (both stores) | write; a reused key of the other farm is 409 and names nothing; an outcome of a decision that is not stored (an advisory one) is on the field it names |
| `GET /api/v1/decision/records`, `/decision/{id}/lineage`, `/field/{id}/lineage`, `/decision/{id}/explain` | list or one row (both stores) |
| `POST /api/v1/decision/dispatch/execute`, `/dispatch/consume`, `POST /api/v1/decision/ledger` | write; the queue consumer takes only rows it may write |
| `GET /api/v1/decision/dispatch/decisions`, `/dispatch/queue`, `/decision/ledger`, `/decision/impact`, `/decision/economics` | list; totals from the rows left |
| `GET /api/v1/decision/learning`, `GET /api/v1/learning/calibration-dataset` | list; totals recomputed, no fingerprint of a cut set |
| `GET /api/v1/learning/summary`, `/execution/feedback`, `/operations/summary`, `/fields/{id}/agronomic-replay`, `/fields/{id}/decision-confidence` | list; totals from the rows left |
| `GET /api/v1/events/{type}/{id}`, `GET /api/v1/lineage/{type}/{id}` | answered as an unknown entity's: a field, a farm, a decision, its outcome, its dispatch or a manual run by its stored row, a lineage chain (`lineage_link`) only when every reference in its events is visible, any other entity by the `field_id` its events carry; the lineage also by the commands that name the id |
| `GET /api/v1/fields/{id}/history` | list |
| `POST /api/v1/lineage/link`, `GET /api/v1/lineage/{lineage_id}` (`FEATURE_UNIFIED_LINEAGE`) | each reference by its row; one with no row in the platform's tables is the owner's to link and to read |
| `POST /api/v1/outcome/measure` | only runs that are visible are evidence |
| `POST /api/v1/fields/{id}/irrigation-recommendation`, `/irrigation/mpc/recommendation`, `POST /api/v1/crop-twin/decision-candidate` | write, when they submit a decision |
| `POST /api/v1/weather/recommendations/from-operation-plan` | write |
| `GET /api/v1/recommendations/{rec_id}` | one row, by the recommendation's field; then the server's grant on the field's farm and on the farm it was issued for, **with the flag off too** (403 `recommendation_farm_unavailable`). One whose field was deleted is the owner's |
| `GET /api/v1/commands/{id}` | found for its sender, and by the `field_id` in its payload; one that names none is the sender's and the owner's |
| `POST /api/v1/recommendations/outcomes` (both stores, first call and replay) | write, on the field the outcome names; the stored recommendation it names, and the outcome already kept for that recommendation, are visible, else 404 `recommendation not found`. The server's grant on the field is asked **with the flag off too** (403) |
| `GET /api/v1/learning/activation-status`, `/learning/prediction-calibration` | list; totals from the rows left (with a region, cultivar, model and cutoff: already through `fields`) |
| `GET /api/v1/irrigation/valves`, `/irrigation/schedules`, and their counts in `/operations/summary` | list; a valve's `flow_test`, `flow_test_waiting` and `field_soak` each by its own field |
| `POST /api/v1/irrigation/valves`, `/valves/{id}/state`, `POST /api/v1/irrigation/schedules`, `DELETE .../schedules/{id}` (first call and replay) | write, on the valve's or schedule's field; a schedule that names a valve is on the valve's |
| `POST /api/v1/irrigation/engineering/commissioning/certificates`: a flow test, a soak, an approval, a withdrawal (first call and replay) | write; before anything about the valve or the record is told |
| the same route with a system's certificate; `GET .../commissioning/systems/{id}/current`, `POST .../commissioning/authorize` | write, also on the fields of the system's older certificates, which a new one retires (409, as for a version that is taken); one row, and no older certificate in place of a hidden one |
| `GET /api/v1/alerts`, `/indicators/dashboard`, `/reports/farm-summary`, `/policy-learning/threshold-suggestions`, and the alerts, devices and last activity in `/operations/summary` | list; counts from the rows left |
| `PATCH /api/v1/alerts/{id}/acknowledge`, `POST /api/v1/alerts`, `POST /api/v1/weather/alerts/notify` | write |
| `GET /api/v1/devices`, `/devices/fleet-health`, `/devices/twin`, `/devices/{id}/telemetry`; `POST /api/v1/devices`, `/devices/{id}/telemetry` | list; write, on the device's field |
| `GET /api/v1/documents`, `/documents/{id}`, `POST /api/v1/documents`; `GET /api/v1/onboarding/responses`, `POST` the same | list, one row, write; an answer that names no field is also its author's |
| `GET /api/v1/harvest-lots`, `/{id}/traceability`; `POST /api/v1/harvest-lots`, `/{id}/custody-events`, `POST /api/v1/fields/{id}/seasons/{id}/harvest-reconciliation` | list, one row, write, by the server's grants **with the flag off too** (404 for a lot, 403 `harvest_farm_not_authorized` for a field or a season). On, another farm's field or season is a 404 too, and a lot of a field that is on no farm is the owner's |
| `GET /api/v1/farm-ledger/operations`, `/farm-ledger/summary` | list; an operation that names no field follows its `farm_id`, and with neither it is the owner's |
| `GET /api/v1/agro/kc-timeseries/{field_id}`, `/compare`, `POST /api/v1/agro/kc-timeseries`, `GET /api/v1/fields/{id}/rotations` | list, write |
| `PATCH /api/v1/fields/{id}/boundary/review`, `POST .../boundary/score`, `.../boundary/clean`; `GET /api/v1/fields/{id}/boundary-graph` | write; a neighbour on another farm is left out |
| `GET /api/v1/fields/{id}/evidence-graph/latest`, `/timeline`, `/nodes`, `GET /api/v1/evidence-graph/analytics`, `POST /api/v1/field-intelligence/analyze` | list; write, asked before the analysis |
| `PATCH` and `DELETE /api/v1/drawing-features/{id}`, `POST /api/v1/drawing-features` | write; a drawing that names no field is its author's and the owner's; without a field, the overlap check counts visible zones only |
| under `/api/v1/gis/cloud-native`: the raster reads (`/stac/search`, collections, `/mosaicjson`, `/scene-ranking`, the plans, `/rasters/{id}/...`); `POST /locks`, `/editing-sessions`, `/editing-sessions/undo-redo` | list, one row; write |
| `POST /api/v1/automation/imagery/register-field` | already a write; its `total_tracked` counts visible fields |
| `GET /api/v1/fields/{id}/unified-timeline`, `/evidence/map`, `/fields/{id}/twin`, `/fields/{id}/input-traceability`, `/fields/{id}/seasons/{id}/state` | already through `fields` or `seasons` (v287) |

**Nothing is held while decision-service answers.** An earlier version kept the field's row locked, with its
connection, until the service had answered. The service's client may itself read the platform's database (to
verify an advice receipt), so requests that each held a connection and waited for another used up the pool:
six candidates with a receipt on a pool of four never finished, and unrelated reads waited with them. Now the
field is locked, asked and released, then the service is called. A farm move or a revoked grant that commits
between the check and the service's commit therefore does not stop that one write: it leaves what the same
write made a moment before the move leaves. The next step the user takes (plan, authorize, execute, verify,
attribute, and the manual run) asks again and answers 404. After `/execute` no such step stands before the work
itself: a move during that call leaves a queued request that a worker can claim and carry out, and only
`/verify-outcome` then answers 404. The answer is not turned into a 404 afterwards, because the row is
written. One case leaves a half: a manual plan stored by the service while its field moves is refused as a
source of a manual run (404); the same request repeated by someone who may write the field completes it.

### The readers without a farm of their own

- **Failed events are the owner's.** `GET /api/v1/admin/events/dead-letter`,
  `GET /api/v1/admin/outbox/dead-letter` and their three requeue routes answer 403
  `dead_letter_owner_only` to everyone else while the switch is on. An event cannot always be tied to a farm:
  some name no field (equipment, inventory), some name it one level down. Showing a manager the events that
  can be tied would call the rest absent, and requeue-all would act on them all. So a manager is refused also
  for an event of his own farm, and is told why. `platform_admin`, who reads these lists today to watch the
  queue, is refused too: that role has no farm. Accepting that, or giving it a list without ids, is the owner's
  choice.
- **The remote-sensing workspace asks the platform.** `remote-sensing-workspace-bff` has no database and no
  switch of its own. `GET /api/v1/auth/me`, which it already asks who the caller is, says
  `farm_scope_enforced: true` when the caller's farms limit what they may see (switch on, not the owner). The
  service then reads `GET /api/v1/fields/{field_id}` with the caller's own token, before any other service.
  200 with that very field: it goes on. 404: `workspace_field_not_found`, the same for another farm's field and
  one that does not exist. 401 or 403: refused. Anything else (an error, no answer in time, an answer that is not
  that field): 503 `workspace_field_scope_unavailable`, and nothing is shown. With the switch off the key is
  absent and nothing more is asked. The alternative, the same environment switch in this service, was not
  taken: two values that differ would show other farms and say nothing.

### A row that names no field

An alert, a device, a document, a raster scene or a ledger operation may have a `field_id` of NULL. With the
switch on such a row **is the owner's**: nobody else sees it, it is in nobody else's counts, and adding one or
changing one is refused (403 `farm_access_denied` for a new row, 404 for a stored one). Nothing says which farm it
is about, so showing it could tell of a farm the caller was not given, and a count that no list explains would do
the same. Three rows say more than their field does, and that is used: a ledger operation its `farm_id`, a
schedule its valve, a drawing or an onboarding answer its author. This is not the rule for a **field** with no
farm (condition 3): such a field, and what is on it, is seen by every manager and written by the owner.

### Valves, schedules and commissioning

A valve and a schedule are on their field's farm; a schedule without a field is on its valve's, and what
names no field is the owner's. The commissioning records of ADR-0060 let water flow without a person, so
they follow the same rule: the irrigation specialty is given for the tenant, and does not open another farm.
A valve's newest test may date from a field the valve has left. When the caller may not see that field, the
list shows no test: an older one does not take its place, as after a withdrawal. The same move can leave a
schedule on the farm the valve came from. The two still clash, so the 409 stays, without the id of a schedule
the caller may not see; and a schedule whose valve is now on such a farm is listed with `valve_id: null`.

A flow test takes the field's row before the valve's, the order in which deleting a field takes them (its
foreign key clears the valve's). The other way round the two waited for each other and the recorder got a 500.

**With the switch on or off**, `POST /api/v1/irrigation/valves` now refuses a field that is not the tenant's
(404, as a schedule does). Before, the foreign key accepted a field of another tenant (measured), and a field that
does not exist was a 500.

**Not covered, open before the switch goes on:**

- `POST /api/v1/irrigation/valves` refuses a `device_id` that is not the tenant's (404, with the switch on or
  off), but accepts a device of another farm of the same tenant. actuator-service refuses a command for a
  device of another field, so this does not open that valve;

- history routes hide an entity by its row or by the `field_id` in its events; an entity whose events name no
  field (equipment, inventory, an irrigation valve's state changes when its creation is not recorded) is
  tenant-wide. So is `irrigation_execution_plan`: its events carry the `field_id` one level down, where it is
  not looked for;
- a plan and a request are asked for `field_id` only, in the body and its nested `payload`. A field named
  elsewhere (`target_id`, `target_zone_ids`, a note) is stored as written;
- `/api/vegetation/` and `/api/raster/` at the edge pass a field's anomalies, imagery and time series from services
  that check the tenant only: a user who knows a field's id reads them without the workspace;
- a 409 of decision-service that comes before it compares decisions (`authorization_not_executable`,
  `execution_plan_not_planned`, `execution_request_not_terminal`, a reused idempotency key) still tells a
  caller who knows another farm's plan, authorization or request id that it exists. So does an outcome that
  names a stored decision of another farm (404) beside one that is not stored (accepted). When the platform is
  the store, a decision that only decision-service holds counts as not stored: an outcome that names one of
  another farm is accepted (200), on the field the outcome itself names, which the caller may write;
- regional calibration evidence (`routers/calibration.py`): tenant-wide. One override per tenant and region is
  computed from it, so a part of the evidence would give each manager another value for everyone. Who may read
  and apply it is the owner's to decide;
- the offline journal reads only `field_id`. An operation that names a farm, a task or a decision instead is
  stored as it is; nothing reads the stored rows today;
- irrigation learning proposals (`GET /api/v1/learning/governed-proposals` and their review) name a field and are
  tenant-wide;
- an outcome of a recommendation that is stored on another farm is 404, beside one that is not stored
  (accepted). The `farm_id` an outcome states is stored as written;
- `GET /v1/openings/unconfirmed-closes`, `GET /v1/commands` and `GET /v1/commands/{command_id}` of
  actuator-service: tenant-wide, internal addresses only (condition 7 above);
- the review queue is cut by decision-service at 200 decisions of the tenant, before the farm is asked: with
  more than 200 pending on other farms a manager may not see all of his own, and the answer says `truncated`.
  The same holds for the records read from decision-service. The calibration dataset is cut at the caller's
  limit and does not say so;
- in strict mode the learning summary leaves an outcome that names no field to the owner;
- `POST /api/v1/irrigation-plan` names no field: its decision is stored and only the owner sees it;
- **sharing keys** (`GET` and `POST /api/v1/sharing/keys`, `POST /api/v1/sharing/keys/{key_id}/revoke`):
  tenant-wide. A key may name the fields it is for, and those are neither checked nor filtered: any user lists
  the keys of another farm's fields, and who may invite users issues and revokes them;
- **a season's money**, by a `season_id` that is not looked up: `POST /api/v1/farm-ledger/budgets` when it names a
  season project (another farm's season is a 404), `GET /api/v1/farm-ledger/budgets/{season_id}`, `/variance/{season_id}`, `/erp-projection/{season_id}`,
  `/inventory-projection/{season_id}` (`/profitability/{season_id}` and `/economic-state/{season_id}` ask the
  season's farm, with the flag off too). And
  `POST /api/v1/farm-ledger/operations` and `/revenues`, when they name only a production unit or a season
  project: a named field or farm is checked, those are not. Closing them needs a season's farm and what a budget of a
  season on two farms means;
- `POST /api/v1/pest-escalation/run` answers with the recorded economics, area and water of the field it is
  given, and does not ask its farm;
- `GET /api/v1/automation/imagery/status`: every tracked field of the tenant, with its id, its bounds and its last
  index. It is read from memory, not from a table;
- `POST /api/v1/fields/boundary-graph/rebuild` rebuilds the neighbours of the whole tenant and returns how many;
- `DELETE /api/v1/gis/cloud-native/locks/{field_id}` removes only the caller's own lock, and does not ask the farm;
  `POST /api/v1/gis/cloud-native/cog-registry` registers a scene through raster-service, which checks the
  tenant only;
- the calibration routes above are, by name: `GET /api/v1/calibration/overrides/all`,
  `GET /api/v1/calibration/{region}/evidence/persisted`,
  `POST .../evidence/review`, `/adapt-from-evidence` and `/adapt-from-evidence/apply`;
- **equipment** (`/api/v1/equipment` and its count in `/operations/summary`): the table has no field, so it is the
  tenant's. The same holds for equipment maintenance, `/inventory/items` and `/inventory/expiring`,
  `/analytics/costs`, `/farm-book/parties` (names and telephone numbers), `/erp/reconciliations` and
  `/admin/security/denials` (user ids);
- **records on a field with no farm.** The field's own row is the owner's to write, but these ask only whether
  the field is visible, so any manager writes on it: seasons, activities, scouting pins, rotations, alert
  evaluation (one field, and `POST /api/v1/automation/alerts/run`), yield estimates and yield maps, prescriptions,
  diagnoses, lab samples and results, weather history, the water ledger, the farm ledger, season
  simulation and the edge sync. No farm is told to anyone by it. Condition 3 closes it: give the field a farm;
- **closing a valve needs the grants to answer.** `create_authorized_execution_request`
  (`POST /api/v1/dispatch-authorizations/{id}/execute`) asks for the farm of a close as of an opening. When the platform's
  database is down, a non-owner's close is refused with 503. Letting a close pass without the question is the
  owner's to decide (noted by the lab on #2053; it came with #2042).

**How this list was made, and what it cannot show.** The tables are those with a `field_id` or `farm_id` column
in the migrated schema (about 200). The routes and the statements they reach were read from the code: about 630
routes, 222 of which touch such a table. 110 of them call none of the farm helpers; all but 24 of those go through `fields`,
which has a farm policy. Those 24, and every statement without a filter in the other 112, were read one by one.
A table that is tied to a field only through another id (a season, a device, a task), a value kept in memory, and
what a route passes on from another service are outside that method: the ones known are named here, others may exist.

**Tenant-wide on purpose:** model evaluation, promotion, activation and rollback (one model per tenant).
`GET /learning/activation-status` is not one of them, in spite of its name: it returns counts of recorded
outcomes, which change when another farm records one, so they are cut. It is shown, and nothing in the code acts on it.
**Service-to-service, no user named:** `GET /internal/fields/{id}/state`, `POST /internal/market/sales-listings`,
the routes under `/v1/phase9`, `/v1/phase10` and `/v1/phase11` (a service token), the outbox relay and
the phase workers, the reservation lifecycle worker, and decision-service's own routes behind the service key.
So is the sweep that settles automatic irrigation (`run_settlement_sweep` in
`api/irrigation_closed_loop_runtime.py`, off by default): it goes through `tenant_connection` as
`system-scheduler` with the role of the tenant's owner, so the switch does not limit it, and it must not. It
books the water of every farm of the tenant.

**Deploy decision-service with the platform.** An outcome's farm is asked through a new optional filter,
`GET /v1/decisions?outcome_id=`, which names the filter back. A decision-service without it is not believed:
with the switch on, a non-owner's learning attribution, and a repeated outcome record in strict mode,
answer 503. The learning summary in strict mode needs the decisions' `field_id` in the service's answer:
without it a non-owner gets 503, not a summary of zero decisions. The other routes do not need it.

### The offline journal

With the switch on (`POST /api/v1/sync`, `POST /api/v1/observations`, 25 December 2026):

- the farms are asked before anything is queued. An operation that names a field the caller may not see, or a
  `field.update` of one they may not write, is answered `forbidden` in `op_status` and is not stored; a field that
  does not exist gets the same answer. An edit taken in earlier, and sent again after its author lost the farm, is
  refused too, and that request leaves it waiting. An observation in the older form is 404. When the farms cannot be asked, the
  answer is 503 and nothing is taken in, so the client keeps its operations;
- a waiting edit of a field is carried out only in a request of the person who made it. Under another manager's
  farms it touched no row and was closed as a `conflict`; under the owner's it would have passed a farm its author
  had lost meanwhile. Until its author syncs again it waits. The other operations are records, stored in the name of
  whoever made them, and any request of the tenant still carries them, as far as it has room: a request takes its
  caller's own operations first;
- `GET /api/v1/sync/status` and `GET /api/v1/queue/status` count the caller's own operations; the owner sees all.

Whatever the switch says, **an operation id stands for one operation**: its author, its kind and its content. The id
was the only thing compared, so a second operation under a used id was answered with the first one's result and was
never carried out. Content is compared as jsonb keeps it: numbers by value, `1` apart from `true`. Now:

- an id that already names another operation is answered `op_id_taken`, with the count in the answer's `op_id_taken`
  and the reason in `reason_ar`. That operation is not carried out and not kept; the client sends it again under a
  new id. Its status says nothing of how the other operation ended. The counts of the answer are those of the
  tenant's whole queue, as before, so they may include that operation when this request is the one that carries it
  out. The rest of the batch goes on;
- the ids are compared with what is stored before anything is queued, and once more after the insert, which finds an
  id taken in between or by another tenant. If they cannot be read the answer is 503. The first time nothing is taken
  in; the second time the operations wait in the queue, and those with an id are safe to send again;
- the author's own repetition is still answered `synced`, also after a restart and after the queue row was cleaned
  up. It used to be carried out a second time then;
- a batch that uses one id for two operations is refused (400) before any of it is queued.

With `FEATURE_DELTA_SYNC` on, an operation sent again under a new id must carry a new `created_at` too: the cursor
drops, without a word, whatever is older than it.

What stays open, and is settled before a client uses `POST /api/v1/sync` (none in this repository does today):

- an edit without `base_version` that waited for its author is written over a newer one a colleague made meanwhile.
  With `base_version` it is a `conflict`, so clients must send it;
- an edit whose author lost the farm is kept only by the request that sends it again. Their next request without it
  closes it as a `conflict`, and it is not carried out when the farm is given back: it is sent under a new id then;
- a request that is full of its caller's own operations carries nobody else's. A colleague's record can wait as long
  as such requests keep coming; it is in the process's memory alone, so a restart loses it;
- a request that carries other people's records names their `op_id` and outcome in its answer;
- the queue holds 1000 operations a tenant. Edits whose author never syncs again fill it, and then everyone is
  answered `queue_full` until the process restarts;
- a `field_id` the database cannot read (a NUL character) refuses its whole batch with 503.

With the switch off nothing else changes, except that a batch with an unreadable operation is refused (400) before any
of it is queued, that a waiting edit sent again by someone whose role no longer allows it is refused instead of carried
out, and that `GET /api/v1/queue/status` no longer fails while an edit of a field is waiting.
