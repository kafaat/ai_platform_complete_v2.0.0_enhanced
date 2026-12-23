# ADR-0056 — AgriAI engine: request bounds, isolated simulation, one readiness/execution truth, honest replay

- **Status:** Proposed. Package AI-N01, carrier C-AI-SCIENCE. Merge and deployment stay on HOLD;
  acceptance is the owner's.
- **Date:** 2026-12-23
- **Base:** `main` at `c7701008`.
- **Scope:** `services/agriai-engine/main.py`, `replay.py`, `wofost_adapter.py`;
  tests in `tests_v9/test_agriai_engine_hardening_adr0056.py` and one stub in
  `tests_v9/test_edge_agriai_entrypoint_contracts.py`.
- **Origin:** local branch `claude/agriai-hardening-20261223` (no PR yet).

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

Named constants in `main.py`, enforced by Pydantic, so a breach is a 422 that names the bound:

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
hashing step and fail there with a 500.

The horizon is checked on the engine inputs **after** the agronomic context is normalised, so it
covers both the direct fields and `agronomic_context.weather_snapshot`. A breach returns
`422 {"error": "simulation_horizon_exceeded", "reason": <which field>, "max_days": 731}`. The
checked fields are `weather.daily`, `agromanagement.max_duration_days` and the span from
`planting_date` to `harvest_date`.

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

The wrapper is applied to these stages only. It is not a global `ValueError` handler, because that
would label an engine fault as the caller's error. The simulation keeps its mappings:
`SimulationInputError` → 422 `simulation_inputs_invalid`, `RuntimeError` → 503
`simulation_unavailable`. A non-finite number in the engine's own output → 503
`simulation_output_invalid`.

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
  (default 18 s), just under the supervisor's 20 s HTTP client timeout, so the supervisor receives
  a named reason rather than a dropped connection.
- A timeout returns `504 {"error": "simulation_timeout", "reason":
  "simulation_timeout_exceeded" | "request_deadline_exceeded"}`. The whole request fails, so no
  partial plan and no recommendation is ever returned.
- If no slot frees up before the deadline, the response is `503 {"error":
  "simulation_capacity_exhausted"}` with `Retry-After: 1`.
- Candidates in one request run one after another, so one request holds at most one slot.
- An invalid or out-of-range limit in the environment fails at startup. It is never silently
  replaced by a default.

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
- Every simulation response carries `execution_mode` and `integration_verified`.
- `ready` is false whenever `simulate()` would refuse. This also means development with the flag
  on and pcse missing now reports 503 rather than 200, because every simulation would fail.

A test runs all 16 combinations and checks that `/readyz` and `/v1/simulate` agree.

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

## Consequences

- Callers that sent more than 20 candidates, payloads deeper than 12 levels, or more than 731
  days now get a 422 that names the bound.
- A slow simulation returns a 504 with a reason rather than holding the request open.
- Production with `SIM_PCSE_ENABLED=1` and no `SIM_PCSE_INTEGRATION_VERIFIED=1` now refuses to
  simulate (503), matching its `/readyz`.
- New response fields: `execution_mode`, `integration_verified`, `engine_version` and
  `output_hash`. `/v1/replay/verify` gains `check`, `proves_prior_output`, `engine_version` and
  `current_engine_version`. No field was removed.
- **Not done:** WOFOST calibration (AGR-06, SIM-GOLDEN-01). It is scientific work that needs local
  field and harvest data, and these changes do not touch it. Every PCSE output stays
  `pcse_wofost_uncalibrated`.
