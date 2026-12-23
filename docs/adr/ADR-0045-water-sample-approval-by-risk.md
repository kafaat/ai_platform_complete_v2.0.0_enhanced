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

No new route, table or migration. The table stays append-only. The items below describe the
code as it is at the review of 9a111992; where that review or an earlier one changed a rule, the
item states the present rule and names the review.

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
5. A correction names `corrects_sample_id` (a decision-grade sample of the same source with the
   same `sampled_at`, with no live correction) and is always two-person. Once approved, the
   corrected sample no longer counts, for as long as the correction itself is not rejected
   (item 21).
6. **Preventive stop.** The reader reports `pending_hazard_present` when a certified result
   above the limit, not yet approved and not rejected, has no salinity evidence that was both
   sampled after it and written after it. Both served gate callers (daily MPC route, runtime
   orchestrator) pass it, and the gate adds `WATER_QUALITY_HAZARD_PENDING_APPROVAL`. Before this
   change an out-of-limit `measured` sample was invisible to the gate, which kept clearing on the
   older in-limit sample. A correction that raises EC above the limit therefore blocks at once;
   one that lowers it takes effect only after the second approval. A reader row without the
   column fails closed.
7. **Unvalidated readings (owner, 2026-12-23, answer to this ADR's open question).** An
   `estimated` or `measured` reading above the limit that is not a pending certified result also
   stops use of the source: the reader reports `unvalidated_hazard_present` until salinity
   evidence taken at the same time or later is written after the reading, and the gate adds
   `WATER_QUALITY_UNVALIDATED_HAZARD`. One specialist gives that evidence. It is not "lifting a
   ban": the two-person rule applies only to blocks made by a specialist's result, so
   `WQ_SOURCE_STATE_SQL` does not count unvalidated readings. A reader row without this column
   also fails closed. The stop waits for nothing: such a reading is written without classifying
   the source and without taking its lock (item 18), and no missing identity refuses it.

8. **Salinity evidence is a decision-grade sample that carries EC** (independent review of
   #2003, finding 1). Before this, one specialist could lift a two-person block in two posts: a
   certified sample with pH only became the latest decision-grade sample, the writer's block
   state read its missing EC as "not above the limit", and the same specialist's next in-limit
   EC result was then routine. A decision-grade sample without EC is still recorded and stays
   decision-grade for its own parameters: it is read as the latest sample, its ions feed the
   blend summary, and with a configured limit the gate blocks on its missing EC
   (`WATER_QUALITY_EC_REQUIRED`). It neither lifts a salinity block nor validates a reading.

9. **Time and order rules** (owner's review, WQ-04 and WQ-05). The latest evidence is the one
   with the newest `sampled_at`, never the one inserted last, so a result recorded late with an
   older `sampled_at` does not become the latest evidence; above the limit it still blocks on its
   own (items 6 and 13). Whether evidence clears a hazard also depends on write order (item 15).
   Ties are resolved toward the block: among samples with EC at the same `sampled_at` the highest
   EC is the latest evidence, and a pending certified result at the same time as the latest
   evidence still blocks. An unvalidated reading is validated by evidence taken at the same time
   or later (the owner's "until a specialist validates it"). Only EC has an approved limit in the
   schema, so no other parameter can make or lift a block.
10. **Acceptance tests** (live, PostgreSQL 16, NOBYPASSRLS role, through the route), in
    `tests_v9/test_water_quality_writer_live_pg.py`: WQ-01 the review's sequence; WQ-02 an
    EC-less sample after a pending or unvalidated warning; WQ-03 a second approval without
    `DECISION_APPROVE`; WQ-04 the same-time boundary; WQ-05 late rows with older times; WQ-06
    the lock race between two specialists; WQ-07 the block reaching the daily MPC route and the
    runtime orchestrator's salinity proof. Manual irrigation is outside this change: it joins
    after DECISION-01.

11. **Results dated ahead** (re-review of #2003, F1). The writer accepts `sampled_at` up to
    `WQ_SAMPLED_AT_SKEW` (5 minutes) ahead of its clock. The writer's state counts every
    specialist's result dated after its clock (item 18), so a hazard dated inside that window is
    part of the block state and an in-limit result dated after it is a lift needing two
    specialists. The reader evaluates at its own instant; a hazard dated ahead takes effect when
    its time arrives, and nothing written in the meantime can lift it alone. An approved
    above-limit result dated ahead of the latest evidence is the coming validated block, not a
    late result, so it cannot be rejected (item 19).
12. **One evidence order** (re-review, M4). The writer and the reader take the latest salinity
    evidence from the same query in the order `WQ_EVIDENCE_ORDER_SQL` (newest `sampled_at`, then
    highest EC). The sample the reader selects also takes a missing EC first, then the highest
    EC, at equal times. A two-person in-limit result taken at the same time as a validated block
    does not lift it; a newer result or a two-person correction of the blocking sample does.
13. **Late approved results** (re-review, note a). Ordering by `sampled_at` alone let an
    above-limit lab result, sampled before a newer one-person in-limit result but approved after
    it, never block. An approved result above the limit, other than the latest evidence, blocks
    (`WATER_QUALITY_LATE_RESULT_UNRECONCILED`) until salinity evidence is written after it. That
    evidence is classified while the block stands, so it needs two specialists. Late pending
    results and late unvalidated readings block too, under items 6 and 7.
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
    hazard written after it, it never clears that hazard. A late pending result
    (sampled before the newest evidence but written after it) blocks at once, as a preventive
    stop.
16. **The writer is never looser than the reader** (N1, rule b). If a specialist's result blocks
    the source at the writer's clock or at any later instant, an in-limit result is a
    `lifts_salinity_block` (item 18).
17. **Write order** (N2). `created_at` is the transaction start (v170 `DEFAULT NOW()`), so a
    transaction that started earlier but wrote later looked older. The writer stamps
    `evidence.recorded_at` with `clock_timestamp()` at insert, and the hazards compare
    `COALESCE(recorded_at, created_at)` (`wq_recorded_sql`). Decision-grade rows, approvals and
    rejections are stamped under the per-source advisory lock. An unvalidated reading is stamped
    without it (item 18), so a reading inserted while a specialist's in-limit result is being
    written, and stamped before it, counts as written before that result and is validated by it,
    exactly as if it had been committed a moment earlier. No migration: rows from before the stamp
    fall back to `created_at`, which is exact for them only when no two writes interleaved. A
    dedicated column with a sequence would be the stronger form and needs a migration; it is left
    to the owner.

18. **The writer's clock and its cost** (fourth review of #2003, N-a and N-b; review of 9a111992,
    N2 and N3). The route's `now` is taken before the pool wait and the lock, so it can be stale
    (or a caller's clock can run ahead). The writer reads `clock_timestamp()` under the lock and
    starts from the earlier of the two clocks. The source is blocked at some instant from there on
    exactly when it is blocked at the start or holds a sample dated later that blocks at its own
    time (above-limit evidence, or an above-limit result awaiting approval), so one query answers
    it and there is no list of instants. Only a decision-grade request is classified. The state
    query reads the source's samples once, in one definition the reader and the writer share
    (`wq_source_state_sql`), and its work grows in proportion to the number of samples; a live test
    counts the rows its plan reads. An unvalidated reading runs two statements (is the source
    visible, insert), takes no lock and does not depend on what the source holds.
19. **Rejecting a late result** (owner decision 3, 2026-12-23). Two independent specialists can
    reject a late above-limit result through the same route, with
    `{"rejects_sample_id": ..., "reason": ...}` and nothing else (`DECISION_APPROVE` required;
    reason 1 to 500 characters). Late means an approved above-limit result that is not the
    latest salinity evidence and is not dated after it, or a pending certified one sampled before
    it; the latest evidence itself (a validated block) is not late (409), nor is an unvalidated
    reading. The first
    request is a pending rejection and the block stays; a second, different user (same
    `user_id` under any role: 403) confirms it. Each request is a new row (`estimated`, no
    observation, so never evidence nor hazard) with the reason; the rejected row is never
    modified. Once confirmed, only that result stops counting (not evidence, not a hazard, not a
    correction, not approvable: approving again a pending result that was rejected, or whose
    approval was, is 409); every other hazard on the source stays, and a hazard the rejected
    result had cleared blocks again. Repeats
    and concurrent confirmations return the one confirmation, under the per-source lock.
    **Identity seam:** the specialists are identified by `actor_id`, the route's `user_id`
    (`routers/irrigation.py`, the `actor_id=` argument of `record_water_quality`); the
    permissions carrier replaces it with the signed approver identity (owner decision 1).
20. **Abuse monitoring of the preventive stop** (owner decision 2). The stop is never prevented
    or delayed. A recorder with at least `WQ_STOP_REVIEW_MIN_COUNT` (3) unvalidated above-limit
    readings on one source, written within `WQ_STOP_REVIEW_WINDOW_HOURS` (24) and since cleared by
    a specialist's in-limit result, is under review by a specialist and the owner. The count is of
    readings, not of episodes: one in-limit result that clears three readings counts three. The
    window is over the write time (`recorded_at`), so readings dated more than 24 hours back count
    as well; before the review of 9a111992 it was over `sampled_at` and backdating by 25 hours
    escaped it. Readings without a recorder name nobody. The reader returns the ids
    (`stop_review_recorders`). The daily MPC route puts only the count (`stop_review_count`) in its
    source verdicts, which enter the decision, and returns the ids by source beside it only to a
    caller who may approve samples (`DECISION_APPROVE`); an answer blocked later for another
    reason carries neither. The list never adds a blocking reason and never
    removes one.
21. **A rejected correction corrects nothing** (review of 9a111992, B1). Two specialists reject
    only the result they name. When it was a correction, the sample it corrected was never
    rejected: it counts again, blocks again if it is above the limit, and can be corrected again.
    Before this, the original stayed suppressed and the gate cleared though nobody had rejected
    it. In a chain (O corrected by C1, corrected by C2) rejecting C2 brings C1 back and leaves O
    corrected; rejecting C1 brings O back whether or not C2 stands. Nothing clears automatically:
    a result that counts again is treated as written when its correction was rejected, so evidence
    written while it was corrected away, which was judged against the correction, does not clear
    it; new evidence needs two specialists.
22. **One spelling per id** (review of 9a111992, B2). The advisory lock hashed the path string,
    so an upper-case or undashed spelling of the same source id took another lock. The route and
    the writer put the source id in its canonical form, the lock key does the same with the tenant
    and the source, and the comparisons of people (approver, recorder, first rejecter) ignore the
    spelling of a UUID. An approval, a rejection and a one-person decision-grade result without an
    identity are refused (403 `water_quality_specialist_identity_required`). A NUL character in
    `laboratory`, `report_ref` or `reason` is 422 (`water_quality_text_has_nul`).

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
- Only a late result can be rejected. A pending result that is not older than the latest
  evidence, and a validated block that is the latest evidence, are superseded by a newer
  two-person result or a two-person correction.
- The approver identity is the route's `user_id` until the permissions carrier supplies the signed
  one.
- Write order is a time stamp, not a sequence (item 17).
- Manual irrigation does not pass through this gate yet.
- No user interface records or approves samples (WAT-11-WATER-QUALITY-ENTRY-UI).
