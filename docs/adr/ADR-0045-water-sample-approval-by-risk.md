# ADR-0045 — Water quality results are approved by risk: one specialist for routine, two for high risk

- **Status:** Accepted by the owner as DECISION-02 (2026-12-23). The implementation below is
  proposed with its branch and needs the owner's acceptance before merge.
- **Date:** 2026-12-23
- **Scope:** the WAT-11 writer `POST /api/v1/irrigation/water-sources/{source_id}/quality-samples`
  (`services/sahool-platform/api/routers/irrigation.py`, rules in
  `services/sahool-platform/api/canonical_well_capability.py`), the source binding reader
  `ACTIVE_BINDINGS_SQL` (`api/irrigation_source_binding.py`) and the salinity gate
  `evaluate_water_salinity_gate`.
- **Origin:** branch `claude/water-sample-two-person-20261223`, stacked on the WAT-11 writer
  (PR #2001).

## Decision (owner)

| Operation | Approvers |
|---|---|
| Recording a sample | one authorized person |
| A periodic result within the approved limits | one qualified specialist |
| A result outside the approved limits | two specialists |
| Changing the water source's usability | two specialists |
| Correcting an approved result | two specialists |
| Lifting a ban on a water source | two specialists |
| Allowing an exception to a restriction | two specialists |

The second approver must not be the same person under another account or role. A preventive
stop on detecting a hazard never waits for the second approval: two approvals are needed to
decide high-risk results, above all to allow use again.

## What the schema holds, and how each row maps

- **Approved limits:** the only one is `irrigation_water_sources.maximum_allowed_ec_ds_m` (v170).
  The gate blocks when the decision-grade EC is above it, so "outside the limits" is EC above
  it. A source without a limit has no limits to leave and the gate does not use its EC, so its
  results stay routine. SAR, chloride, boron and pH have no approved limit in the schema.
- **Usability, ban and exception:** no table or column records them. The only state that stops
  use of a source today is the salinity gate's block. "Lifting a ban" is therefore an in-limit
  decision-grade result on a source the gate blocks for salinity (its decision-grade EC above the
  limit, or a pending result above it). No new table was added; an explicit usability state, ban
  and exception remain open (below).
- **Specialist:** a caller holding `DECISION_APPROVE` (owner, manager, agronomist today).
- **Independence:** a different `user_id`. The same user under another role has the same id and
  is refused, as is the user who recorded the pending sample.

## Mechanism

No new route, table or migration. The table stays append-only.

1. A decision-grade request (`field_validated` or `certified`) is classified under a per-source
   advisory transaction lock (`water_quality_lock_key`) against the source's state read by
   `WQ_SOURCE_STATE_SQL`. Risk reasons: `result_outside_approved_limits`,
   `lifts_salinity_block`, `corrects_approved_result`.
2. Without a reason, the row is decision-grade at once (today's behaviour).
3. With a reason, the row is stored as `measured` with evidence `pending_second_approval`,
   `proposed_quality`, `first_approver` and `risk_reasons`. The reader does not select it.
4. A second specialist sends only `{"approves_sample_id": ...}` to the same route. The approval
   carries no values: the second specialist approves what the first certified, and the row is
   copied in SQL, so no value is re-typed or re-parsed. Refused: values in the approval (422),
   a sample of another tenant (invisible under RLS) or another source (404), a sample that is not
   pending (409), and the first approver or the recorder (403). A repeated approval returns the
   same decision-grade row (`already_approved: true`); the lock makes concurrent approvals
   return one row.
5. A correction names `corrects_sample_id` (a decision-grade, not yet corrected sample of the
   same source with the same `sampled_at`) and is always two-person. Once approved, the reader
   skips the corrected sample (`WQ_ELIGIBLE_SAMPLE_SQL`).
6. **Preventive stop.** The reader reports `pending_hazard_present` when a pending result above
   the limit, not older than the selected decision-grade sample and not yet approved, exists.
   Both served gate callers (daily MPC route, runtime orchestrator) pass it, and the gate adds
   `WATER_QUALITY_HAZARD_PENDING_APPROVAL`. Before this change a newer out-of-limit `measured`
   sample was invisible to the gate, which kept clearing on the older in-limit sample. A
   correction that raises EC above the limit therefore blocks at once; one that lowers it takes
   effect only after the second approval. A reader row without the column fails closed.
7. **Unvalidated readings (owner, 2026-12-23, answer to this ADR's open question).** An
   `estimated` or `measured` reading above the limit that is not a pending certified result also
   stops use of the source: the reader reports `unvalidated_hazard_present` when such a reading is
   strictly newer than the selected decision-grade sample, and the gate adds
   `WATER_QUALITY_UNVALIDATED_HAZARD`. One specialist validates it with a decision-grade result
   taken at the same time or later. That result is not "lifting a ban": the two-person rule
   applies only to blocks made by a specialist's result (a decision-grade EC above the limit or a
   pending certified one), so `WQ_SOURCE_STATE_SQL` does not count unvalidated readings. A reader
   row without this column also fails closed.

8. **Salinity evidence is a decision-grade sample that carries EC** (independent review of
   #2003, finding 1). Before this, one specialist could lift a two-person block in two posts: a
   certified sample with pH only became the latest decision-grade sample, the writer's block
   state read its missing EC as "not above the limit", and the same specialist's next in-limit
   EC result was then routine. Now `WQ_SOURCE_STATE_SQL` and the hazard bounds in
   `ACTIVE_BINDINGS_SQL` (`latest_ec`) use only the latest decision-grade sample whose EC is not
   NULL (`WQ_SALINITY_EVIDENCE_SQL`). A decision-grade sample without EC is still recorded and
   stays decision-grade for its own parameters: it is read as the latest sample, its ions feed
   the blend summary, and with a configured limit the gate blocks on its missing EC
   (`WATER_QUALITY_EC_REQUIRED`). It neither lifts a salinity block nor validates an
   unvalidated reading. The validation boundary is inclusive, as item 7 says: a decision-grade
   result with EC taken at the same time as the reading, or later, validates it.

9. **Time and order rules** (owner's review, WQ-04 and WQ-05). Evidence is ordered by
   `sampled_at`, never by insertion order: a result recorded late with an older `sampled_at`
   neither becomes the latest evidence nor changes the writer's block state, so it cannot drop
   a block (an in-limit one is still classified `lifts_salinity_block`). Ties are resolved
   toward the block: among decision-grade samples with EC at the same `sampled_at`, the reader
   and the writer both take the highest EC; a pending certified result at the same time as the
   latest evidence still blocks (`>=`); an unvalidated reading is validated by a decision-grade
   result with EC taken at the same time or later (`>`, the owner's "until a specialist
   validates it"). Only EC has an approved limit in the schema, so no other parameter can make
   or lift a block, and the EC-less defect has no counterpart there.
10. **Acceptance tests** (live, PostgreSQL 16, NOBYPASSRLS role, through the route), in
    `tests_v9/test_water_quality_writer_live_pg.py`: WQ-01 the review's sequence; WQ-02 an
    EC-less sample after a pending or unvalidated warning; WQ-03 a second approval without
    `DECISION_APPROVE`; WQ-04 the same-time boundary; WQ-05 late rows with older times; WQ-06
    the lock race between two specialists; WQ-07 the block reaching the daily MPC route and the
    runtime orchestrator's salinity proof. Manual irrigation is outside this change: it joins
    after DECISION-01.

11. **Classification horizon** (re-review of #2003, F1). The writer accepts `sampled_at` up to
    `WQ_SAMPLED_AT_SKEW` (5 minutes) ahead of its clock, so it classifies at
    `max(now + WQ_SAMPLED_AT_SKEW, sampled_at)`: a hazard dated inside that window is part of
    the block state, and an in-limit result dated after it is a lift needing two specialists.
    The reader evaluates at its own instant; a future-dated hazard takes effect when its time
    arrives (at most 5 minutes), and nothing written in the meantime can lift it alone.
12. **One evidence order** (re-review, M4). The writer's block state and the reader's salinity
    evidence share `WQ_EVIDENCE_ORDER_SQL` (newest `sampled_at`, then highest EC); the reader's
    selected sample also takes the highest EC at equal times. A two-person in-limit result taken
    at the same time as a validated block does not lift it; a newer result or a two-person
    correction of the blocking sample does.
13. **Late approved results** (re-review, note a). Ordering by `sampled_at` alone let an
    above-limit lab result, sampled before a newer one-person in-limit result but approved after
    it, never block. Now an approved result above the limit that was recorded after the latest
    salinity evidence, although sampled no later than it, blocks
    (`WATER_QUALITY_LATE_RESULT_UNRECONCILED`, `wq_late_hazard_sql`, in the writer's state and
    the reader) until a decision-grade EC result recorded after it reconciles it. That result is
    classified while the block stands, so it needs two specialists. Only approved (decision-
    grade) late results count: a late pending or unvalidated result sampled before the newest
    evidence does not describe the current water and does not block.
14. **EC-less corrections** (re-review, note b). A two-person correction that replaces a
    blocking sample with one that has no EC removes the salinity block (the evidence it rested
    on is corrected away by two people); the gate then blocks on the missing EC
    (`WATER_QUALITY_EC_REQUIRED`), which is a data gap, not a salinity block, and one
    specialist's in-limit EC result clears it. This is a stated limit for the owner.

15. **Only evidence written after a hazard clears it** (third re-review of #2003, N1). A
    specialist could place an in-limit sample a few minutes ahead (F), and then a hazard
    written after F but dated before it, or that specialist's next in-limit result, was judged
    against F. The rule is now the same for all three hazards, in the writer and the reader:
    salinity evidence (decision-grade, EC present, not corrected away, dated by the evaluation
    instant) clears a hazard only if it was **written after** it. A pending certified result is
    cleared by such evidence dated after it, an unvalidated reading by such evidence dated at
    the same time or after it, and an approved result above the limit other than the latest
    evidence by any such evidence (two specialists, since it was classified while the block
    stood). Future-dated evidence counts only from its time, and since it was written before any
    hazard written after it, it never clears that hazard. This replaces items 6, 7 and 13's
    "not older than the selected sample" bounds; a late pending result (sampled before the
    newest evidence but written after it) now blocks at once, as a preventive stop.
16. **The writer is never looser than the reader** (N1, rule b). The writer classifies a new
    sample against the block state at now, at the horizon (item 11), and at every sample of the
    source dated between them; any hazard at any of those instants makes an in-limit result a
    `lifts_salinity_block`.
17. **Write order** (N2). `created_at` is the transaction start (v170 `DEFAULT NOW()`), so a
    transaction that started earlier but wrote later looked older. The writer now stamps
    `evidence.recorded_at` with `clock_timestamp()` at insert, under the per-source advisory
    lock, and the hazards compare `COALESCE(recorded_at, created_at)` (`wq_recorded_sql`). No
    migration: rows from before the stamp fall back to `created_at`, which is exact for them
    only when no two writes interleaved. A dedicated column with a sequence would be the
    stronger form and needs a migration; it is left to the owner.

18. **The writer's clock and its instants** (fourth review of #2003, N-a and N-b). The route's
    `now` is taken before the pool wait and the lock, so it can be stale (or a caller's clock
    can run ahead). The writer reads `clock_timestamp()` under the lock and starts from the
    earlier of the two clocks. The block state changes only where a decision-grade or pending
    certified row is dated, so it checks the start and every such instant after it, with no
    upper bound; that covers every `sampled_at` the writer accepts and any row beyond. Readings
    that are not decision-grade do not enter the writer's state, so they add no instants: 4000
    of them in the window cost about 0.01 to 0.05 s per write, against 11 s before. A flood of
    decision-grade rows still adds instants; it needs `DECISION_APPROVE`. The reader's
    unvalidated-reading check and the abuse monitor (item 20) gather the salinity evidence once
    and match the readings against it, so the reader reads such a flood in about 0.05 s.
19. **Rejecting a late result** (owner decision 3, 2026-12-23). Two independent specialists can
    reject a late above-limit result through the same route, with
    `{"rejects_sample_id": ..., "reason": ...}` and nothing else (`DECISION_APPROVE` required;
    reason 1 to 500 characters). Late means an approved above-limit result that is not the
    latest salinity evidence, or a pending certified one sampled before it; the latest evidence
    itself (a validated block) is not late (409), nor is an unvalidated reading. The first
    request is a pending rejection and the block stays; a second, different user (same
    `user_id` under any role: 403) confirms it. Each request is a new row (`estimated`, no
    observation, so never evidence nor hazard) with the reason; the rejected row is never
    modified. Once confirmed, only that result stops counting (`wq_not_rejected_sql`: not
    evidence, not a hazard, not approvable); every other hazard on the source stays. Repeats
    and concurrent confirmations return the one confirmation, under the per-source lock.
    **Identity seam:** the specialists are identified by `actor_id`, the route's `user_id`
    (`routers/irrigation.py`, the `actor_id=` argument of `record_water_quality`); the
    permissions carrier replaces it with the signed approver identity (owner decision 1).
20. **Abuse monitoring of the preventive stop** (owner decision 2). The stop is never prevented
    or delayed. A recorder whose unvalidated above-limit readings on one source, dated within
    `WQ_STOP_REVIEW_WINDOW_HOURS` (24), were cleared by a specialist's in-limit result at least
    `WQ_STOP_REVIEW_MIN_COUNT` (3) times is listed in the reader's `stop_review_recorders` and the
    gate's verdict (also in the daily MPC route's source verdicts) for review by a specialist
    and the owner. The list never adds a blocking reason.

## Alternatives considered

- **A separate approvals table or a `pending` quality value.** Rejected: both need a migration
  (the v170 CHECK has no pending value), and a new table is a second store for one fact.
- **A second route for approvals.** Rejected: the platform's domain-route budget is full.
- **The second specialist re-enters the values.** Rejected for now: a mismatch would need its
  own resolution path, and the approval is of the first specialist's certified result. It can be
  added later as a stricter check without changing the stored shape.
- **Block only on pending certified results, not on unvalidated readings.** Considered first,
  because any `IRRIGATION_MANAGE` caller can record a reading. The owner chose to block (item 7):
  a block is never a permission, and one specialist clears it.
- **Make clearing an unvalidated reading a two-person lift.** Rejected: the owner's decision says
  a specialist validates it, and the reading carries no specialist's approval to overturn.

## Remaining scope of DECISION-02

- An explicit water-source usability state, ban and exception (with their two-person lift) do
  not exist in the schema; only the salinity block exists and is covered.
- Limits other than EC (SAR, chloride, boron, pH) are not configured anywhere, so results on them
  are not classified.
- Two accounts of one person cannot be told apart: there is no identity link between accounts.
- A pending result cannot be rejected explicitly; it is superseded by a newer two-person result.
- No user interface records or approves samples (WAT-11-WATER-QUALITY-ENTRY-UI).
