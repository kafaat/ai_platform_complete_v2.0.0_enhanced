# Shared battery energy — qualification candidate (not commissioned)

Decision: **HOLD**. This branch is a recommendation/simulation candidate, not an
operational release, dispatch authorization, external laboratory receipt, or migration
approval. Real field/BMS acceptance is **BLOCKED_INPUT** (no authorized device identity,
read connection or independent source receipt). No physical device commands are allowed.

## Contract and architecture

The 1.2.0 product from #2260 / #2241 (incorporated via #2268) is the comparison baseline.
Version 1.2.0 remains valid for standard sources with explicit zero battery energy
and zero discharge in every envelope. Shared positive battery energy requires
version 1.3.0 with current owner evidence and cannot be authorized by a 1.2.0
payload. Historical graphs without a battery evidence block must be republished
from a qualified owner energy product before they can be consumed.
`available_discharge_energy_kwh` is a finite owner-certified *AC delivered-energy*
budget at a specific observation, not kW, a per-hour quantity, nameplate capacity,
or an authorization. Floor the available budget and ceil the demand to micro-kWh.
The reserve is the larger of the minimum and emergency SoC; enforce the owner's
effective DC capacity, measured SoC, efficiency, usable capacity, maximum age,
discharge power, temperature, health and inverter continuous/start limits.

Owner chain: existing v174 battery row + certified evidence -> reproducible canonical
energy/load/observation digests -> bounded joint recommendation -> existing owner
reservation module -> v352 append-only ledger on the same battery row -> scoped,
read-only graph/MPC adapter -> recommendation-only output. Do not copy the ledger
or add a competing BMS table or public dispatch endpoint. Recheck the latest
observation, owner load set and grant after upstream reads. The original graph remains
blocked for operational consumers; do not generate or bypass commissioning authority.

The exact reference scheduler accepts at most 8 complete owner requests, 24
whole-hour windows, one shared pump and one exclusive project, and the battery-only
source case. One event per hour, certified durations/rest, aggregate pump and drive
power/start kVA, no forecast recharge credit. It maximizes completed requests in
priority order then minimizes energy. For example, two 80 kWh loads cannot spend a
100 kWh budget; two 40 kWh loads can fit if the source, timing and rest permit.
The initial greedy hourly envelope is conservative, not a simultaneous grant.
The reference plan must bind every request including those not selected.

The existing physical owner row is serialized with transaction locks. The ledger
accepts one complete reproduced plan at a time; it does not mint a budget on
idempotency replay, expiry, refresh, or another project/field/season. All historical
holds remain charged; without a measured settlement and retention policy this
deliberately sacrifices capacity rather than assume it was unused. The identity
digest is owner-declared; external physical identity authenticity remains unproven.

## Qualification gates (all required for operational release)

1. Exact main/head, documented overlap review, source and replay digests.
2. Unit/negative tests for finite amounts/units/timezone, SoC/reserve, owner scope,
   current load and evidence digests, stale readings, rounding, peak and continuous
   power, combined load, priority, rest, expiry and malformed grants.
3. Disposable real PostgreSQL: migration apply/reapply/guarded rollback, restricted
   roles/RLS, lock/concurrency/duplicate/idempotency and refresh. CI must fail on an
   explicitly required missing certification DSN. No staging apply.
4. Integration: authenticated owner ingestion, complete approved request set from a
   durable owner source, physical battery identity and freshness, valid read-only
   MPC recommendation through a legitimate independent commissioning/safety gate,
   evidence-bound persisted schedule/readback. A synthetic gate fixture is not proof
   that the real producer can issue a gate for the shared blocked graph.
5. Native CI on the exact candidate; independent A9 review of the final source and
   actual evidence; external lab receipt and authorized field BMS admission.
6. Owner-approved measured settlement/reconciliation policy and multi-project,
   multi-pump or mixed-source design before widening scope. No automatic release.

The decision and evidence statuses are separate. A local arithmetic or simulated
pass is PASS_SCOPED; a real missing input is BLOCKED_INPUT, not zero and not PASS.

## Candidate evidence and known blockers (2026-12-30)

- Baseline main: `58fccd2626ac0aa757365da3ba272f17d2dd3ff9`. The local
  checkout is a source-matched subset, not the entire monorepo.
- 301/301 core regression/arithmetic tests passed in the subset and clean replay.
  This includes tiny fractional inverter limits, rehashed altered load profiles,
  and a short owner BMS validity window. Positive two-pivot fixtures explicitly
  declare a synthetic longer validity; this is not a field TTL recommendation.
- The BMS source-extraction unit harness passed 31 cases; actual module collection
  here is blocked by missing repository dependencies. Reservation helper harness
  and fixture arithmetic are not substitutes for restricted-role PostgreSQL.
- Strict `SAHOOL_OWNER_CALLS=required` needs reviewed fixed routine bindings and
  minimum owner permissions. The existing v7 cutover's 33-table/127-operation
  inventory is not expanded. BMS-backed observation and shared holds refuse
  strict mode before accessing the database until those routines are qualified.
- The actual commissioning producer rejects a shared graph that is non-operational.
  A separate, non-executing recommendation safety proof is needed; no executable
  gate is manufactured. The existing owner reservation method has no approved
  demand-set ingestion call site. A qualified end-to-end recommendation is pending.
- A9 independent local review: PASS_SCOPED arithmetic, overall HOLD. A native CI
  run and lab receipt must be read back on the exact candidate before qualification.
