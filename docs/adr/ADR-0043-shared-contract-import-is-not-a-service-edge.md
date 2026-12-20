# ADR-0043 — Importing a `shared.*` contract is not a dependency on the service with that name

- **Status:** Proposed. It changes how the architecture graph draws edges, so it needs the owner's
  acceptance.
- **Date:** 2026-12-20
- **Scope:** `scripts/ci/architecture_graph.py` (`python_edges`, new `_is_shared`) and
  `tests_v9/test_architecture_shared_contract_edges.py`.
- **Origin:** branch `claude/w4-f01-f09-20261220` (the W4 F01–F09 draft PR).

## Context

The graph scanner draws an edge from service A to service B when a Python import in A has a part
equal to B's name, or to B's name without `_service`. So `from shared.contracts.soil import
validate_soil_use` in decision-service matched `soil` and drew decision-service → soil-service.
That import names the soil contract package in `shared/`. It calls nothing in soil-service.

Measured on `main` 5371de01, excluding `shared.*` imports removes exactly 12 edges and adds none.
All 12 point to soil-service and come only from `shared.contracts.soil`:

- agriai-engine: `agronomic_context.py`;
- decision-service: `agronomic_context/point_in_time.py`, `main.py`, `persistence.py`;
- platform: seven files;
- weather-service: `operations.py`.

W4 F01 adds a real call from soil-service to decision-service (`execution_authority.py` reads
`DECISION_SERVICE_URL` to ask for the owner's approval). Together with the false edges, the
static and integration closure checks reported a cycle (`architecture:no_cycles`, `cycles=1`)
that does not exist at runtime.

## Decision

`python_edges` ignores imports of `shared` and `shared.*`. Everything else stays as it was:

- importing a service's own module still draws an edge;
- naming a service's `*_URL` or `*_HOST` still draws an edge;
- the `no_cycles` closure check is unchanged.

After the change, the code-reference edges left pointing into soil-service (5 on `main`, all
from platform) each name `soil_service` or `SOIL_SERVICE_URL` / `SOIL_SERVICE_HOST`. A test
asserts this on the generated graph.

## Alternatives

1. **Reverse F01's direction,** so decision-service pushes approvals to soil-service. Rejected
   for now: it redesigns F01 to satisfy a false edge, and the real dependency graph has no cycle.
2. **Add a cycle exception to the closure check.** Rejected: it would hide a future real cycle
   between the same two services.
3. **Move decision-service's soil validation behind another name.** Rejected: that rewords code to
   pass a check. The contract import is correct as it is.

## Consequences

- The graph, the closure reports and the release fingerprints regenerate. They lose the 12 false
  edges and gain W4's one real edge.
- **Not covered:** a service that reaches another only through a `shared.*` wrapper calling it
  over HTTP. The scanner does not read `shared/` itself. Before this change such a wrapper drew
  an edge only if its import path happened to contain the target's name (for example
  `shared/.../soil/...`); after it, the edge is not drawn. No such wrapper exists today: none of
  the `shared/contracts/soil/` modules makes a network call or reads a `*_URL`.
- **Numbering:** ADR-0042 is held for the pending v308 (R32) decision.
