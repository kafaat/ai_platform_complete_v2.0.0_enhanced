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
code as it is after the review of 402994ad; where that review or an earlier one changed a rule, the
item states the present rule and names the review.

1. A decision-grade request (`field_validated` or `certified`) that is not above the limit is
   classified under a per-source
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
   return one row. An approval that could lift a block is also refused when a hazard was written
   after the first certification (item 23).
5. A correction names `corrects_sample_id` (a decision-grade sample of the same source with the
   same `sampled_at`, with no live correction) and is always two-person. Once approved, the
   corrected sample no longer counts, for as long as the correction itself is not rejected
   (item 21).
6. **Preventive stop.** The reader reports `pending_hazard_present` when a certified result
   above the limit, not yet approved and not rejected, has no two-person salinity evidence that
   was both sampled after it and written after it. Both served gate callers (daily MPC route,
   runtime orchestrator) pass it, and the gate adds `WATER_QUALITY_HAZARD_PENDING_APPROVAL`. Before this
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
   also fails closed. The stop waits for nothing: such a reading, and a certified result above
   the limit, is written without classifying the source and without taking its lock (item 18),
   counts from the moment it is written (item 11), and no missing identity refuses it.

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

11. **Results dated ahead and slow clocks** (re-review of #2003, F1; review of 402994ad, F2).
    The writer accepts `sampled_at` up to `WQ_SAMPLED_AT_SKEW` (5 minutes) ahead of its clock. A
    sample above the limit counts from the moment it is written, whatever time it is dated and
    whatever the reader's clock says; before the review of 402994ad it waited for its time, and
    a reader one minute behind missed a stop written now. Every other sample counts from its
    `sampled_at`, so in-limit evidence dated ahead clears nothing before its time. An approved
    above-limit result dated ahead is reported as `late_hazard_present`, because the selected
    sample does not show it yet; when its time comes it is the selected sample. While it is the
    latest evidence it cannot be rejected (item 19).
12. **One evidence order** (re-review, M4). The writer and the reader take the latest salinity
    evidence from the same query in the order `WQ_EVIDENCE_ORDER_SQL` (newest `sampled_at`, then
    highest EC). The sample the reader selects also takes a missing EC first, then the highest
    EC, at equal times. A two-person in-limit result taken at the same time as a validated block
    does not lift it; a newer result or a two-person correction of the blocking sample does.
13. **Late approved results** (re-review, note a). `late_hazard_present` means an approved
    above-limit result that blocks and that the selected sample does not show. Ordering by
    `sampled_at` alone let an above-limit lab result, sampled before a newer one-person in-limit result but approved after
    it, never block. An approved result above the limit, other than the latest evidence, blocks
    (`WATER_QUALITY_LATE_RESULT_UNRECONCILED`) until salinity evidence is written after it. That
    evidence is classified while the block stands, so it needs two specialists. Late pending
    results and late unvalidated readings block too, under items 6 and 7.
14. **A correction keeps an EC** (review of 402994ad, F3). A missing measurement is not the
    absence of a hazard. A correction without EC of a sample that has one is refused, when it is
    certified and when it is approved (422 `water_quality_correction_needs_ec`). Before this, two
    people approving a pH-only correction of a late EC 5 took the gate to clear. A row of that
    kind that exists already does not remove the EC it left out: above the limit that EC keeps
    blocking until it is corrected with an EC, and within the limit it no longer clears anything.

15. **Only evidence written after a hazard clears it** (third re-review of #2003, N1). A
    specialist could place an in-limit sample a few minutes ahead (F), and then a hazard
    written after F but dated before it, or that specialist's next in-limit result, was judged
    against F. The rule is now the same for all three hazards, in the writer and the reader:
    salinity evidence (decision-grade, EC present, not corrected away, dated by the evaluation
    instant) clears a hazard only if it was **written after** it. A pending certified result is
    cleared by such evidence dated after it, an unvalidated reading by such evidence dated at
    the same time or after it, and an approved result above the limit other than the latest
    evidence by any such evidence (two specialists, since it was classified while the block
    stood). What two people approved counts as written when the first of them certified it
    (item 23). Future-dated evidence counts only from its time, and since it was written before any
    hazard written after it, it never clears that hazard. A late pending result
    (sampled before the newest evidence but written after it) blocks at once, as a preventive
    stop.
16. **The writer is never looser than the reader** (N1, rule b). If a specialist's result blocks
    the source at the writer's clock, an in-limit result is a `lifts_salinity_block`. Hazards
    count whatever their date, and as time passes only samples that make no hazard are added, so
    a source not blocked at that instant is not blocked later by what is already written.
17. **Write order** (N2; review of 402994ad). `created_at` is the transaction start (v170
    `DEFAULT NOW()`), so a transaction that started earlier but wrote later looked older. The
    writer stamps `evidence.recorded_at` at insert, and the hazards compare
    `COALESCE(recorded_at, created_at)` (`wq_recorded_sql`). The stamp is `clock_timestamp()`,
    or one microsecond after the source's last stamp when that is later, so evidence stamped by a
    clock that ran ahead and was set back does not clear a hazard written after it. Decision
    rows, approvals and rejections are stamped under the per-source advisory lock; a stop is
    stamped without it (item 18). So a stop stamped before a specialist's in-limit result but
    committed while that result was being classified counts as written before it. An unvalidated
    reading is then validated by it, as if it had been committed a moment earlier. A certified
    stop is not: only two-person evidence clears it (item 6), and the remaining case is a first
    certification written in the same milliseconds as the stop. No migration: rows from before
    the stamp fall back to `created_at`, which is exact for them only when no two writes
    interleaved. A dedicated column with a sequence would be the stronger form and needs a
    migration; it is left to the owner.

18. **The writer's clock, its lock and its cost** (fourth review of #2003, N-a and N-b; reviews
    of 9a111992 and 402994ad). The route's `now` is taken before the pool wait and the lock, so
    it can be stale (or a caller's clock can run ahead). The writer reads `clock_timestamp()`
    under the lock and starts from the earlier of the two clocks. A result above the limit is a
    stop, whoever sends it: an unvalidated reading runs two statements (the source and its
    limit, insert), a certified result the same plus one read of the sample it corrects, if any.
    Neither takes the lock nor classifies the source. The insert reads the source's last stamp,
    so a stop costs one pass over the source's samples (measured: about 0.03 s at 4,000 and
    0.15 s at 100,000). A decision takes the lock and reads the state in one query that the
    reader and the writer share (`wq_source_state_sql`). For readings, evidence, approvals and
    chains of rejected corrections its time grew about in proportion to the samples up to the
    sizes measured (48,000 to 100,000 rows, one to two seconds); that is a measurement, not a
    bound.
19. **Rejecting a late result** (owner decision 3, 2026-12-23). Two independent specialists can
    reject a late above-limit result through the same route, with
    `{"rejects_sample_id": ..., "reason": ...}` and nothing else (`DECISION_APPROVE` required;
    reason 1 to 500 characters). Late means an approved above-limit result that is not the
    latest salinity evidence, or a pending certified one sampled before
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
23. **Two people clear only what both knew** (review of 402994ad, F1). An approval was stamped
    with the second specialist's time, so a leftover pending result (a double post, say) let one
    person clear a hazard written after its first certification. As evidence, an approved result
    now counts as written at its first certification. The approval is refused (409
    `water_quality_certified_before_newer_hazard`) when a hazard that still blocks was written
    after that, because it would answer "certified" and lift nothing: the result is certified
    and approved again. An approval of a result above the limit is never refused for this. The
    same holds for the other decisions of two people: a correction is checked again at its
    approval (409 when the sample has been corrected since, or stands again because a correction
    of it was rejected since), and a first rejection from before the result was put back in force
    is not one of the two. Because any reading above the limit is a hazard, readings sent in
    between make two specialists certify again; the block stays meanwhile.
24. **A hazard is never dropped** (review of 402994ad). A certified result above the limit that
    names a correction which cannot apply (the sample is already corrected, unknown, not
    approved, or has another `sampled_at`) is stored on its own, blocks, and the answer carries
    `correction_not_applied` with the reason. The same at its approval. Requests that are not
    valid samples are still refused: no laboratory or report, ions that contradict the SAR, a time
    more than 5 minutes ahead, a caller without `DECISION_APPROVE`.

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
- A stop takes no lock, but it needs a database connection like any request: decisions waiting for
  the lock of a source hold theirs, and enough of them can use up the pool.
- Manual irrigation does not pass through this gate yet.
- No user interface records or approves samples (WAT-11-WATER-QUALITY-ENTRY-UI).
