# ADR-0056 — AgriAI engine: request bounds, isolated simulation, one readiness/execution truth, honest replay

- **Status:** Proposed. Package AI-N01, carrier C-AI-SCIENCE. Merge and deployment stay on HOLD;
  acceptance is the owner's.
- **Date:** 2026-12-23
- **Base:** `main` at `c7701008`.
- **Scope:** `services/agriai-engine/` (`main.py`, `request_guard.py`, `replay.py`,
  `wofost_adapter.py`, `profit_planner.py`, and the typed errors of `agronomic_adapters.py`,
  `agronomic_context.py`, `evidence_bundle.py` and `pcse_inputs.py`); the three limits in
  `docker-compose.v9.yml` and `.env.example`; the replay hash in
  `runtime-verification/functional_probes/agriai-engine.json`;
  tests in `tests_v9/test_agriai_engine_hardening_adr0056.py` and one stub in
  `tests_v9/test_edge_agriai_entrypoint_contracts.py`.
- **Origin:** branch `claude/agriai-hardening-20261223`, PR #2020. Revised on 2026-12-23 after an
  independent review of `e49bf377`; the passages marked *(review)* record what it found.

## Context

The findings below were verified on `main` at `c7701008`:

| ID | Finding |
|---|---|
| AGR-01 | `candidates: list[CandidateIn]` and every free-form `dict[str, Any]` input (`crop`, `costs`, `weather`, `soil`, `agromanagement`, `agronomic_context`, `inputs`, evidence `value`) had no size or depth limit. The `ValueError` paths in `agronomic_adapters.py`, `agronomic_context.py` and `evidence_bundle.py` had no mapping, so they returned 500. |
| AGR-02 | `_candidates_to_plan` ran every simulation synchronously inside `async def` handlers. One PCSE season blocked the event loop for every request, and nothing limited the time it took. |
| AGR-03 | `/readyz` in production required PCSE importable, enabled and `SIM_PCSE_INTEGRATION_VERIFIED`, while `simulate()` checked only `SIM_PCSE_ENABLED`. With the flag on and verification off, production returned 503 on `/readyz` and still served unverified PCSE output. |
| AGR-04 | `main.VERSION = "10.0.0"` while `replay.ENGINE_VERSION = "agriai-engine/9.1.0"`: `/healthz` reported one version and the replay hashes used another. |
| AGR-05 | `/v1/replay/verify` hashed inputs the caller supplied and compared the result with a hash the caller supplied. That cannot prove the engine produced an earlier response, yet the name and the `verified` field read as if it could. |

AgriAI's only authentication is a shared service token (`X-Agent-Token`). It has no tenant, user or
field identity.

## Decision

### 1. Bounds (AGR-01)

**Whole request, before FastAPI touches the body** *(review)*. The per-field bounds below did not
bound a request: 200 evidence items of about 19 000 values each, or 48 MB in a field no model
declares, were all inside them. FastAPI also read, parsed and validated the whole body on the event
loop before the handler checked the token. `request_guard.py` is a route class that every route with
a body uses, in this order:

1. The service token, from the header alone. A wrong or missing token is a 401 (an unset
   `SAHOOL_AGENT_TOKEN` a 503) and no byte of the body is read by the application.
2. The body, counted as it arrives. `Content-Length` only allows an earlier refusal; a missing or
   false one, or chunked encoding, changes nothing. Over the cap is
   `413 {"error": "request_body_too_large"}`. Reading shares the request deadline (408).
3. In the input thread: JSON parsing, a count of **every** value in the request including unknown
   fields (`422 {"error": "request_too_many_values"}`), then the model validation. FastAPI receives
   the validated model.

| Constant (`request_guard.py`) | Value | Why |
|---|---|---|
| `MAX_REQUEST_BODY_BYTES` | 1 MiB | The supervisor is the only caller in the repository. Its longest season (366 days, 7 keys a day) stays under a tenth of this. The densest request the field bounds and the 731-day horizon still make sense of (12 keys a day, sent both directly and inside the agronomic context, with 20 candidates) is about 460 KB, under half. |
| `MAX_REQUEST_VALUES` | 25 000 | The same two requests carry under 4 000 and about 19 300 values, so the margins are about 6 and 1.3. |
| `MAX_REQUEST_DEPTH` | 32 | Well under the JSON parser's own recursion limit. |

Unknown fields are still ignored, as before, but they are now counted. Context normalisation,
evidence and replay hashing, planning and response rendering also run in the input thread. It is one
thread on purpose: this is pure Python, so a second would not add speed, and one bounds how many
transient copies exist at once. Its work is under the request deadline (504 `request_timeout`).

Measured with a real `uvicorn` 0.30.6 (Python 3.12.3, uvloop, httptools), one request, `/healthz`
polled every 10 ms from another process, on a shared 4-core machine; the figures are indicative:

| Request | Before (`e49bf377`): longest `/healthz`, peak RSS | After |
|---|---|---|
| 200 evidence items × ~19 000 floats (19.9 MB) | 12.1 s, 536 MB | 413, 0.006 s, 56 MB |
| 200 × ~19 000 empty objects (11.4 MB) | 10.9 s, 879 MB | 413, 0.010 s, 55 MB |
| 48 MB in an unknown field | 3.9 s, 1249 MB | 413, 0.017 s, 56 MB |
| Largest accepted (1 MiB, 24 938 values, 20 candidates) | not applicable | 200, 0.068 s, 62 MB |
| 1 MiB of empty objects in an unknown field | not measured | 422, 0.078 s, 83 MB |

There is no cap on how many requests may be in flight. Sixteen simultaneous largest-accepted
requests kept `/healthz` under 0.3 s and peaked at 114 MB, and all answered 200. Sixteen of the 1 MiB
empty-object requests, all refused, held `/healthz` for 0.4 s in one run and 1.3 s in another and
peaked at 141 MB, because the C JSON parser does not release the interpreter lock.

**Each field.** Named constants in `main.py`, enforced by Pydantic, so a breach is a 422 that names
the bound:

| Constant | Value | Why |
|---|---|---|
| `MAX_CANDIDATES` | 20 | The crops a farmer compares for one field in one season. The only caller in the repository (`crop_model_skill.py`) sends one candidate. Every candidate is one full simulation, so the cap also limits a request's work. |
| `MAX_EVIDENCE_ITEMS` | 200 | Evidence items per request. |
| `MAX_PAYLOAD_DEPTH` | 12 | The deepest agronomic context in the contract today is about 5 levels. |
| `MAX_CONTAINER_ITEMS` | 1000 | Entries in one dict or list. A daily series at the maximum horizon fits. |
| `MAX_PAYLOAD_NODES` | 20 000 | Values in one field: 731 days × 12 variables, plus a margin. |
| `MAX_STRING_CHARS` / `MAX_NAME_CHARS` | 4096 / 128 | String values and keys / names, identifiers and hashes. |
| `MAX_SIMULATION_DAYS` | 731 | Two seasons, leap year included. WOFOST simulates one campaign, so a longer request is not an agronomic one. |

The walker (`_check_json_bounds`) uses an explicit stack, not recursion, and also rejects
non-finite numbers. Python's JSON parser accepts `NaN`, and a `NaN` used to reach the canonical
hashing step and fail there with a 500. *(review)* It also rejects integers beyond the range of a
float (`number_out_of_range`; a 400-digit `gdd` was a 500) and text that cannot be encoded as UTF-8
(`text_not_utf8`; a lone surrogate in a cost name was a 503 `non_finite_output`).

The horizon is checked on the engine inputs **after** the agronomic context is normalised, so it
covers both the direct fields and `agronomic_context.weather_snapshot`. A breach returns
`422 {"error": "simulation_horizon_exceeded", "reason": <which field>, "max_days": 731}`. The
checked fields are `weather.daily`, `agromanagement.max_duration_days` and the span from
`planting_date` to `harvest_date`. *(review)* A duration sent as numeric text and a date padded with
spaces are read too; both used to skip the check. Text that is not a number or a date is left to the
engine: PCSE refuses it by name, and the deterministic fallback does not use these fields.

A request validation error no longer echoes `input` back. FastAPI's default handler returned the
whole oversized payload in the 422, and a `NaN` in it made the error response itself fail with a
500. The handler returns `type`, `loc` and `msg` for at most 20 errors, plus `truncated_errors`.

### 2. Typed 422 for every ValueError path (AGR-01)

The stages that process caller input are wrapped in `_caller_input_stage(stage)`: agronomic
context validation and normalisation, evidence bundle and confidence, and replay inputs. A
`ValueError` from these stages becomes
`422 {"error": "inputs_invalid", "stage": ..., "reason": <the typed code>}`. A `TypeError` or
`AttributeError` there, which means a malformed shape such as a string where a snapshot dict is
expected, becomes the same 422 with `reason = "malformed_<stage>"` and no internal exception text.
*(review)* A `ValueError` whose text does not start with a typed code, such as Python's
`could not convert string to float`, becomes `invalid_<stage>`. The review also found three inputs
outside any stage: a malformed `vegetation_snapshot.indices` on `/v1/recommend`, timestamps with no
UTC instant (`timestamp_out_of_range`), and the oversized integers above. All are 422 now.

The wrapper is applied to these stages only. It is not a global `ValueError` handler, because that
would label an engine fault as the caller's error. The simulation keeps its mappings:
`SimulationInputError` → 422 `simulation_inputs_invalid`, `RuntimeError` → 503
`simulation_unavailable`. A non-finite number in the engine's own output → 503
`simulation_output_invalid`, checked on each simulation before planning *(review: `/v1/plan` used to
report an infinite yield as a missing input, and `/v1/recommend` as the caller's error)*. A finite
price or cost that overflows the profit arithmetic is the caller's: 422 `economics_out_of_range`.

### 3. Isolation (AGR-02)

- Each simulation runs in a dedicated `ThreadPoolExecutor` whose worker count equals
  `MAX_CONCURRENT_SIMULATIONS` (`AGRIAI_MAX_CONCURRENT_SIMULATIONS`, default 2, range 1–16). Since
  PCSE is pure Python, threads keep the event loop responsive but do not add CPU.
- A `threading.BoundedSemaphore` of the same size guards the executor. A slot is taken before
  submission and released by the future's done callback, that is **when the thread ends**, not when
  the request stops waiting. A thread cannot be cancelled, so an abandoned simulation keeps its
  slot and the engine never runs more simulations than the limit.
- Each simulation's time limit is `min(AGRIAI_SIMULATION_TIMEOUT_S (default 10 s),
  time left before the request deadline)`. The request deadline is `AGRIAI_REQUEST_DEADLINE_S`
  (default 18 s, counted from the moment the token is accepted), just under the supervisor's 20 s
  HTTP client timeout, so the supervisor receives a named reason rather than a dropped connection.
- A timeout returns `504 {"error": "simulation_timeout", "reason":
  "simulation_timeout_exceeded" | "request_deadline_exceeded"}`. The whole request fails, so no
  partial plan and no recommendation is ever returned.
- If no slot frees up before the deadline, the response is `503 {"error":
  "simulation_capacity_exhausted"}` with `Retry-After: 1`.
- Candidates in one request run one after another, so one request holds at most one slot.
- An invalid or out-of-range limit in the environment, or a fractional number of slots, fails at
  startup. It is never silently replaced by a default. An empty value means the default. The three
  limits are declared in `docker-compose.v9.yml` and `.env.example`.
- **Known limit:** a simulation that never ends keeps its slot until the process restarts. When every
  slot is held that way each simulation request answers 503 `simulation_capacity_exhausted`, while
  `/readyz` stays 200: it describes which engine would run, not how many slots are free.
- *(review)* The first PCSE import swaps the process's `stdout` and logging configuration and
  restores them. Two first requests at once used to interleave there and leave `stdout` as a
  `StringIO` with loggers disabled. The import now runs once under a lock; a request that waited for
  an import that failed gets that failure and does not repeat it.

### 4. One readiness/execution truth (AGR-03)

`wofost_adapter.execution_mode()` is the only rule. `simulate()` applies it and `/readyz` reports
it through `scientific_path_status()`:

| `SIM_PCSE_ENABLED` | Environment | pcse importable | Integration verified | Mode | `/readyz` |
|---|---|---|---|---|---|
| on | any | no | any | `unavailable` (`simulation_unavailable:pcse_unavailable`) | 503 |
| on | any | yes | yes | `pcse_verified` | 200 |
| on | production | yes | no | `unavailable` (`agriai_production_simulation_unavailable:pcse_integration_unverified`) | 503 |
| on | development | yes | no | `pcse_unverified_development` | 200 |
| off | production | any | any | `unavailable` (`agriai_production_simulation_unavailable:sim_pcse_disabled`) | 503 |
| off | development | any | any | `deterministic_fallback_development` | 200 |

The rule: **production executes only what `/readyz` calls scientifically ready.** Development may
still run uncalibrated PCSE or the deterministic fallback, but labels it.

- `/readyz` returns `execution_mode` and `execution_refusal`.
- Every response that carries an engine-derived number states `execution_mode`,
  `integration_verified` and `provenance` *(review: `/v1/plan` and `/v1/recommend` dropped them)*:
  `/v1/simulate` at the top level; `/v1/plan` at the top level and on every item of `ranked` and
  `insufficient`; `/v1/recommend` at the top level, on `plan`, on its items and on `recommendation`.
- A label that covers several candidates is that of the weakest one
  (`wofost_adapter.weakest_execution`): the deterministic fallback, then unverified PCSE, then
  verified PCSE, with an unknown label below all of them. `integration_verified` is true only if it
  is true for every candidate. The recommended crop takes the same label, since choosing it compared
  all of them.
- `/v1/replay/verify` runs no simulation, so it says `execution_mode: "not_executed"`,
  `integration_verified: false` and `provenance: null` whatever labels the supplied inputs contain.
  A plan with no candidates says the same.
- `ready` is false whenever `simulate()` would refuse. This also means development with the flag
  on and pcse missing now reports 503 rather than 200, because every simulation would fail.

A test runs all 16 combinations and checks `/readyz` against every POST endpoint: the three that
simulate refuse with the same reason or carry the same mode on every block above, and replay stays
`not_executed`.

One limit remains. `pcse_available()` does not import pcse, so the first real import failure is
seen only by the request that triggers it. That request returns 503
`simulation_unavailable:pcse_import_failed`, and from then on `/readyz` follows.

### 5. One version source (AGR-04)

`replay.SERVICE_VERSION = "10.0.0"` is the only literal:

- `main.VERSION = rp.SERVICE_VERSION`
- `replay.ENGINE_VERSION = f"agriai-engine/{SERVICE_VERSION}"`

A test pins the equality, and also that `/healthz`, the app version and the response
`engine_version` all agree. Replay hashes issued under the old `agriai-engine/9.1.0` label no
longer verify unless the caller passes that version explicitly. That is the intended behaviour:
the version is part of the hashed content.

### 6. Replay honesty (AGR-05): option (b)

The engine has no output store, and this ADR does not add one, so option (a) is not available.

- `/v1/replay/verify` keeps its path, because the route inventories and the versioning guard pin
  it. Its response now says what it is: `"check": "input_hash_recomputation"` and
  `"proves_prior_output": false`, together with the `engine_version` used and the
  `current_engine_version`.
- The functional probe for this endpoint pins a hash that includes the version. The version change in
  §5 would have failed it, so its hash is updated and a test now ties the two *(review follow-up)*.
- `/v1/simulate`, `/v1/plan` and `/v1/recommend` now return `engine_version` and `output_hash`.
  `output_hash` is the canonical sha256 of the response body without the `output_hash` field
  (`replay.compute_output_hash`). A caller that keeps a response can recompute it later and see
  whether the stored copy was altered.
- This still does not prove that the engine produced the response: there is no signature and no
  store. Proof of authorship would need a signing key or a ledger owned by the caller, and that is
  a decision for the owner, not for this ADR.

### 7. Authorization boundary (no change here)

AgriAI is an **internal compute primitive**:

- It takes no tenant, user or field identity and reads no farm data.
- It computes what the caller sends.
- It may be called only by a component that has already authorized the request for the farm and
  field in question. In this repository that component is the supervisor
  (`services/supervisor-agent/skills/crop_model_skill.py`), which calls the container directly at
  `AGRIAI_ENGINE_URL/v1/...` with the service token.

The permissions carrier (C-F180-06) owns identity, and this ADR does not change authentication.

The gateway route `/api/agriai/` (`nginx/nginx.v9.conf`, the `location /api/agriai/` block) does
not fit this boundary:

- It injects the service token for any user with a valid JWT from a private network.
- The engine then computes for that user without any farm or field authorization.

No caller in `frontend/`, `mobile/`, `services/`, `bots/` or `agents/` uses `/api/agriai/`; the
supervisor bypasses the gateway. In `nginx/nginx.unified.conf` the same route injects no token, so
the engine answers 401 there. **Proposed** for the owner or the bridge to decide, and not done
here: remove the `/api/agriai/` prefix block from both gateway configurations, and keep only the
unauthenticated `= /api/agriai/healthz` liveness alias. Removing it touches
`scripts/ci/v9_feature_transfer_gate.py`, the gateway tests (`test_e2e_findings_regressions.py`,
`test_gateway_deeptest_health_aliases_and_auth_outage.py`, `test_frontend_gateway_v9_api_parity.py`)
and the generated gateway inventories.

## Alternatives considered

- **A global `ValueError` exception handler.** Rejected: an engine bug that raises `ValueError`
  would be reported to the caller as the caller's 422.
- **`asyncio.to_thread` on the default executor with an `asyncio.Semaphore`.** Rejected:
  - The default executor is shared with everything else.
  - An `asyncio.Semaphore` released on timeout frees the slot while the thread keeps running, so
    abandoned simulations accumulate beyond the bound.
  - The semaphore is also bound to one event loop.
- **Running a request's candidates concurrently.** Rejected: one large plan could take every slot
  and starve the other callers.
- **Renaming `/v1/replay/verify`.** Rejected for now: it churns the route inventories, the
  versioning allowlist and the gateway rewrite, while option (b) is honest with no path change.
- **Refusing unverified PCSE in development too.** Rejected: the offline PCSE integration tests
  (`tests_v9/test_wofost_pcse_offline_integration.py`) run it on purpose. The output is labelled
  `pcse_unverified_development` instead.
- **A cap in the gateway (`client_max_body_size`).** Not sufficient: the supervisor calls the
  container directly, so the service has to hold its own limit.
- **An ASGI middleware for the token and byte cap.** Tried first. FastAPI would still parse and
  validate on the event loop behind it, which still cost 1.3 s of `/healthz` wait with sixteen
  simultaneous requests near the caps. The route class hands FastAPI a model that is already
  validated.
- **Rejecting unknown fields.** Not done: it would refuse callers that are accepted today. Counting
  them removes the cost, which was the defect.

## Consequences

- A request over 1 MiB gets a 413, and one over 25 000 values a 422. A wrong token gets its 401
  before anything else about the request is judged.
- Callers that sent more than 20 candidates, payloads deeper than 12 levels, or more than 731
  days now get a 422 that names the bound.
- A slow simulation returns a 504 with a reason rather than holding the request open.
- Production with `SIM_PCSE_ENABLED=1` and no `SIM_PCSE_INTEGRATION_VERIFIED=1` now refuses to
  simulate (503), matching its `/readyz`.
- New response fields: `execution_mode`, `integration_verified`, `engine_version`, `output_hash`, and
  `provenance` on plans and recommendations. The labels are part of `replay_hash`.
  `/v1/replay/verify` gains the same three labels, `check`, `proves_prior_output`, `engine_version`
  and `current_engine_version`. No field was removed. The numbers did not change: 450 random requests on
  the fallback and 40 on PCSE 6.0.13 (seeded) returned the same status and the same values as
  `e49bf377`, apart from the added labels and the two hashes that cover them.
- **Not done:** WOFOST calibration (AGR-06, SIM-GOLDEN-01). It is scientific work that needs local
  field and harvest data, and these changes do not touch it. Every PCSE output stays
  `pcse_wofost_uncalibrated`.

## Field-scoped gateway contract

The v9 gateway accepts AgriAI scenario requests from `127.0.0.1` or RFC 1918 private
IPv4 networks and forwards them to the supervisor. For
`POST /api/agriai/simulate` and `POST /api/agriai/plan`, send one `field_id` and one
`farm_id` as query parameters, a user access token, and a bounded JSON scenario. The supervisor
has the Platform verify the delegated user and resolve the stored farm that owns the field.
The user needs field-view and recommendation-request permission, plus the active grant on that
farm. The tenant owner keeps tenant-wide farm access. This check also applies while the global
farm-scope rollout flag is off. A non-owner without verifiable farm grants cannot run a scenario.

The response contains the authorized `scope`, `basis: "caller_scenario"`,
`actionable: false`, and the engine's `result`, including its original output hash. The input
allowlist permits scenario parameters for each operation. Owner context and evidence fields are
kept on trusted internal paths. When `AGRIAI_STRICT_CONTEXT` requires owner context, the
engine returns its normal 422 response for these scenario requests. The engine's recommendation
and stateless hash verification
routes remain internal. The v9 liveness alias remains private and carries no service token.
The legacy unified gateway does not expose AgriAI.
