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
- `services/sahool-platform/core/authorization.py` (F180-N04): `farm_restriction` for an
  unhydrated user should return an empty set (no farm), not `None`, once every caller hydrates
  through `require_server_farm_scope`.
