# Shared battery R5 — scoped qualification, HOLD
Source base: `c45259fc2db341e4d774dddc8cdb163b5c0b6f92` (main).
Prior carrier: merged #2297 at `3284464a11ce922a5175bbff8808c5b83d99acb6`; #2273 closed unmerged. Open #2302, #2301, #2300, #2299, #2298 and #2283 were checked for source-path overlap, none found at review time.

**Result**: local scoped tests only. **Evidence status**: PARTIAL. **Decision**: HOLD. Real BMS and Farm180 acceptance: BLOCKED_INPUT. No merge, release, deployment, operational command, staged/production migration application or ACL expansion.

| Gap | Candidate & evidence | Remaining gate |
|---|---|---|
| EN-R5-01 | Exactly five fixed owner operations inventoried under pending non-installable metadata | Owner ACL/catalog proof without new table permissions, active registration not performed |
| EN-R5-02 | Guard pins operation SQL, callers, ordered arguments and strict denial; mutation tests | Full-repository guard and generated outputs |
| EN-R5-03 | Existing strict denial preserved | Isolated real PG restricted-role ordinary and strict positive path, contention, tenant isolation, idempotency; no authorization to expand ACL |
| EN-R5-04 | Separate explicit `shared_battery_recommendation` certification scope and digest-bound proof; solver rechecks; no operational schedule persistence; standard scope required for execution | No qualified persisted gate producer observed; complete runtime imports, live gate revocation/expiry test and consumer qualification |
| EN-R5-05 | Synthetic approved-demand projection on canonical planner; independent simulation schema and digest, no authoritative plan replay or write | Governed immutable demand-set producer, approval provenance/completeness and owner authorization |
| EN-R5-06 | Synthetic whole-interval metered micro-kWh projection; no release/recharge executed; no v352 edit | Owner-approved immutable settlement/measurement contract and attribution/epoch policy; live DB evidence |
| EN-R5-07 | Same owner/project boundaries maintained; sequential shared load scheduling simulation | Cross-project battery identity and access/reservation authority, no relaxation |
| EN-R5-08 | PV-first plus battery: bounded synthetic scenario; no recharge or grid/generator validation | Source-specific generator/grid transfer, start topology, certified mixed source observations |
| EN-R5-09 | 10 intents, 48h and multiple pumps sequential in separate non-reservable simulation; 200k exact-state cap | Production performance, simultaneous load topology and live reservation contract; original 8/24 limits preserved |
| EN-R5-10 | BLOCKED_INPUT per owner | Actual BMS read/approved evidence, identity and TTL |
| EN-R5-11 | Scoped independent reviewer checked numerical logic and privilege separation; raised and corrected synthetic replay + recommendation scope concerns | Formal lab receipt, exact final remote head CI and full A9 |
| EN-R5-12 | BLOCKED_INPUT | Approved Farm180 field/season, measurement and acceptance source |

Architecture: keep `energy-microgrid-capability/1.2.0` conservative zero-discharge compatibility unchanged. Positive shared battery budgets remain governed by 1.3.0 owner/BMS evidence and the single existing MPC. No parallel operational energy engine. Treat AC discharge as one battery horizon resource (micro-kWh rounded conservatively), not per hour or pivot. Read independently certified gate and owner-held receipt, re-check freshness, identity and digests, never infer dispatch rights from a hold. A recommendation-only proof is explicit and expires at the earlier bound. No new owner privilege is granted; pending operation list is not installable. No auto-release on expiry, refresh or predicted unused energy. Future settlement must define immutable hold+meter IDs, full measured interval, AC attribution, observation epoch and overrun/revocation policy without double-crediting refreshed BMS energy.

Numerical witnesses (synthetic, not commissioning):
- 53 kW combined load for 50 minutes: 44.166667 kWh rounded up, not hydraulic-only 31.5 kWh.
- Two pivots each with this interval: 88.333334 kWh total; an unreserved hour remains denied.
- PV 37.72 kW and load 53 kW for 1 h: 15.28 kWh battery; budget 30 kWh permits one such interval, 30.56 permits two.
- Synthetic measured settlement: 6.000001 kWh held; 0.400001 measured, 2.6 hypothetical unused, 3.0 unresolved; actual release 0.
- Bounded reference optimization: 10 requests/48 hours, sweep 5/25/100 kWh against exhaustive oracle; state limit fails closed.
- Owner scope, gate digest, expiry including end of runtime, non-operational state, stale/changed hold and malformed evidence must deny an operational path.

No certified real BMS sample, PG credential, field consent or authorized physical actuation is part of this evidence. The prior carrier CI is historical evidence and cannot qualify this candidate. The local subset is not a full checkout; generated outputs must be reproduced by canonical scripts, never edited manually.

Shared battery callers must set `horizon_hours` explicitly to 1–24 hours covered by the held windows. The general 48-hour default is rejected for this path. An empty scope grants no execution.


### Carrier review of EN-R5-04

Shared battery recommendations remain on HOLD. The legacy v177 commissioning gate
has no qualified issuer for the bound certificate. The v186 certificate writer
uses a different contract. The runtime rejects the shared eligibility flag even
on a visible, unexpired gate. The pure planner and simulated qualification paths
remain available. Before activation, bind a qualified owner to both gate reads
and verify tenant, field, season, equipment, graph, scope, validity, revocation
and supersession under the operational role. No new grants or runtime writers
are introduced by this carrier.
