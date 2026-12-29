# ADR-0055 — Advice enters a governed decision only with a persisted, verified audit receipt

- **Status:** Accepted by the owner on 23 December 2026:
  «أعتمد القرارين ADR-0054 وADR-0055 وأفوض بدمج #2027 بعد دخول #2020 إلى main والتحقق الفعلي من جميع شروط القبول وتحديث الأدلة».
  It changes the decision-service write boundary and the Platform event writer, so it is
  `sensitive` and the merge was the owner's to authorize. Not deployed; deployment stays on HOLD.
- **Date:** 2026-12-23
- **Package:** Decision Integrity (P0), approved by the owner on 2026-12-23.
- **Scope:** `shared/ai/advice_audit_receipt.py` (new),
  `services/sahool-platform/api/routers/internal_service.py`,
  `services/sahool-platform/api/decision_service_client.py`,
  `services/sahool-platform/api/event_catalog.py`, the platform routers `decision_record.py`,
  `decision_dispatch.py`, `agro_intelligence.py`, `irrigation_plan.py` and `crop_twin.py` (with
  `crop_decision_bridge.py`), `services/decision-service/main.py`,
  `services/ai_agronomist/advisor_request.py`, `services/ai_agronomist/approval_receipts.py`
  (new) and the advisor's approval endpoints.
- **Migration:** none. The receipt is the existing `events` row; the stamp lives inside
  `decision_value` (or the dispatch `command`), which the decision digest already covers.
- **Origin:** branch `claude/decision-audit-integrity-20261223`.

## Context

The owner's policy for the advisor:

- General chat and read-only advice may answer when the audit event could not be persisted,
  as long as the audit status is shown.
- Advice that enters a governed decision, approval, irrigation, fertilization or execution
  workflow must have a persisted, verified audit receipt.
- This is enforced at the decision-service and domain-owner boundaries, not as a warning in the
  advisor's UI.

Measured on `main` (c7701008):

- `/internal/events/ai-advice` wrote an `AI_SUGGESTION` event and answered `persisted`, but it
  returned **no event id**. Nothing could cite it.
- No decision, dispatch, approval or execution field referred to advice. A record could name
  the advisor as its producer (`decision_provenance.producer_id`) with nothing checked.
- **An unkeyed advisor request** (no `Idempotency-Key`) ran with no gate. The runtime asks the
  owner for the read-only projection only when a gate exists
  (`ai_evidence_runtime.py:1464`), so an unkeyed call made the platform **write the
  `field_state` projection**. It could also store a new pending approval each time.
- The only thing collapsing a replayed advice event was `emit_event`'s same-day payload-hash
  dedup. #2013 removes that dedup for events without a command id.

## Decision

1. **The receipt is the event.** `/internal/events/ai-advice` now returns `receipt_id` (the
   `events.event_id`) and `deduplicated`. The advisor's `audit_event` already passes the owner's
   reply through, so the client sees the id it must cite.
2. **One event per advice.** The owner computes `advice_fingerprint`. It covers the tenant, the
   delegated caller, the field, the endpoint, the question, the evidence ids, the confidence, the
   imagery date, the digests of the model output, of the answer shown (`answer_digest`, sent by
   the advisor as a sha256 and never as text) and of the sampling plans, and the outcome of the
   owner's validation. The owner stores it in the payload.

   Under `pg_advisory_xact_lock` on that fingerprint, an event with the same fingerprint on the
   same UTC day is returned as the receipt and no second event is written. A different answer
   is a different advice and gets its own receipt, and so is the same answer validated
   differently later: a replay never returns an older verdict. The day bound also means that
   yesterday's event is not today's receipt.
   This works whether or not #2013 lands.
3. **Citation is declared, not guessed.** A record is advice-derived when it carries any of:
   - `advice_receipt_id`, or an `advice_audit_receipt` block;
   - the advisor's own reply, copied as it came: `audit_event.receipt_id`, or
     `advice_receipt.receipt_id` from a stored approval. `receipt_id` alone, anywhere else, is
     another service's word and is not read;
   - a `producer_id` or `created_by` naming the advisor (`ai_agronomist`,
     `sahool-ai-agronomist`, with or without `service:`);
   - an `ai_advice:<receipt>` evidence ref.

   Each counts at any depth and in any letter case or separator, and the **whole body** is
   searched: the carrier, every other declared field (`recommendation_id`, `action_type`,
   `region`, `crop`, `season_id` and the rest), and the keys the request model does not declare,
   also inside nested models (`KeepsUndeclaredKeys.beside`). Pydantic would drop those silently
   and store the record as if it cited nothing. Receipt ids are compared as UUIDs, so
   one id in two letter cases is one receipt. Two different receipts in one record are refused.
   So is a verification block anywhere but the carrier's top level, and a record that names a
   field other than the one it is recorded for. Records that cite no advice are not affected.

   **Prose is not a reference.** "AI-advice: add 10mm next week", "ai_advice: none" and
   "no_ai_advice:true" are ordinary text. After the marker `ai_advice:`, text is a reference when
   it is attached to the marker and is anything but one plain word, when it is a UUID in any form
   Python's `UUID()` reads, or when it is an id of 20 or more letters and digits after a space.
   In a text that has the marker, a UUID anywhere also counts. So a few phrases are still refused
   as `malformed_receipt_id` or `receipt_not_persisted`: "ai_advice:10mm" with no space, and
   prose with the marker that also names some other UUID. This is deliberate: an unresolved
   reference must not pass as prose.
4. **The search is linear and bounded.** It runs on the event loop that also serves a valve
   CLOSE, so it must not hold it. Each value is read once, only text is compared (an object is
   never turned into text), and there is no recursion. A body deeper than 100 levels, with more
   than 20,000 values, or with more than 500,000 characters of text (after folding) is refused
   with `body_too_large_to_check`, whether or not it cites advice, because an unfinished search
   proves nothing. A number cites nothing unless it stands under a key that names a receipt, so
   numbers, and lists of them such as a polygon's points, have their own bound of 1,000,000. The
   bytes of a photo sent as a base64 data URI are not text either. A route that searched the body and bound the receipt marks its payload
   (`AdviceChecked`), and the client does not search it or look it up again.
5. **The owner resolves the receipt before anything is stored.** `bind_advice_payload` runs in
   each route that writes a platform table, before the write, and the bound (stamped) value is
   what is stored, compared on replay and mirrored:
   - `POST /api/v1/decision/record` and `persist_decision_if_enabled` (`decision_record`);
   - `POST /api/v1/decision/dispatch/execute` (`dispatch_decisions`; its command is not stored,
     so the citation is kept in the `DISPATCH_DECISION_RECORDED` event and the mirrored command);
   - `POST /api/v1/work-orders/from-recommendation` (`work_orders`, in the order's payload);
   - `POST /api/v1/irrigation-plan` when `SAHOOL_AUTO_PERSIST_DECISIONS` stores the plan. A plan
     that cites advice is stored under its field with the receipt; other plans are stored as
     before. With the flag off nothing is stored, so the calculator checks nothing;
   - `POST /api/v1/crop-twin/decision-candidate` with `submit=true`: the stamp is stored beside
     the candidate.

   `decision_service_client.record_decision` and `record_dispatch_decision` run the same check on
   every payload a route has not already bound, which covers `submit_governed_candidate` and
   `submit_irrigation_candidate`. The client alone is **not** a chokepoint. In the default write
   mode, `platform_sor`, the platform inserts its own row first and its mirror swallows every
   error, so an earlier version of this change stored the decision it had just refused.

   The lookup runs under the tenant's RLS connection, with an explicit tenant predicate. It
   requires all of the following:
   - `event_type = 'ai.suggestion.generated'`;
   - `actor_id = 'service:ai_agronomist'`, `payload.runtime = 'ai_agronomist'` and a sha256
     `payload_hash`;
   - the same field in both the payload and the entity;
   - an owner validation that is `verified`, or absent (the answer made no model claims to
     validate). Advice the owner `blocked` is refused as `advice_not_verified`.

   It then writes the deterministic stamp (`sahool.advice_audit_receipt.v1`: event id, tenant,
   field, payload hash, occurred_at, validation status) over any client-supplied stamp. If the
   database cannot answer, the request fails closed with 503.
6. **decision-service refuses what skipped the owner.** `/v1/decisions/record`, after
   typed provenance is embedded, and `/v1/dispatch/decisions` refuse an advice-derived record in
   two cases:
   - it has no stamp;
   - its stamp is not the platform's, or names another receipt, tenant or field.

   The refusal is 422 and happens before persistence.

   Refusal codes:
   - `ADVICE_AUDIT_RECEIPT_REQUIRED`: `receipt_id_missing` or `owner_verification_missing`.
   - `ADVICE_AUDIT_RECEIPT_UNVERIFIED`: `receipt_not_persisted`, `field_mismatch`,
     `not_an_advice_receipt`, `advice_not_verified`, `malformed_receipt_id`,
     `ambiguous_receipt`, `unknown_receipt_position`, `body_too_large_to_check`,
     `not_owner_verified`, `receipt_mismatch`, `tenant_mismatch` or `tenant_missing`.
   - `ADVICE_AUDIT_RECEIPT_UNAVAILABLE` (503): `owner_lookup_unavailable`.

   Another tenant's receipt is reported as `receipt_not_persisted`, so the refusal does not
   reveal that it exists.
7. **Unkeyed advisor requests run behind a gate.** `run_advisor_request` passes
   `_UnkeyedGate` instead of `None`:
   - The runtime asks the owner for the read-only projection, so no `field_state` row is
     written on the advisor's behalf.
   - Tool audit records and the advice event pass; the owner deduplicates the advice event.
   - A pending approval is refused, so the tool loop reports it as `approval_not_persisted`. A
     pending approval enters a governed approval workflow, and that request must carry an
     `Idempotency-Key`.

   The supervisor's general advice (RAG-01, #2002) sends no tool calls and is unaffected.
8. **No persisted receipt, no stored approval.** Web and Flutter send keys, so the keyed request
   is the normal path, and there the tool loop used to store the approval before the advice event
   was recorded. The approval is now held in memory until the owner answers
   (`approval_receipts.HeldApprovals`):
   - With a persisted receipt for the same field, the approval is stored carrying
     `advice_receipt` (receipt id and field). The field is set once: a client cannot send it and
     no transition can change it.
   - Otherwise nothing is stored. The chat still answers with status 200. The tool call is
     `failed` with its reason (`advice_receipt_not_persisted`, `advice_receipt_unconfirmed`,
     `advice_receipt_field_mismatch`, `advice_receipt_field_required` or `advice_not_verified`),
     and `approvals_withheld` says how many, why, and whether asking again can succeed.
     The answer is kept under its key and replayed, so a retry needs a new `Idempotency-Key`
     (`retry_with`).

   Approve and resume (including the resume replay) ask the owner again. They read the stamp
   from the existing signed route `GET /internal/fields/{field_id}/state` with
   `advice_receipt_id`, for the approver, and check that it names this receipt, tenant and field.
   - An approval stored before this rule has no receipt and is refused: 409
     `ADVICE_AUDIT_RECEIPT_REQUIRED` / `approval_stored_without_receipt`. Denying it still works.
   - A receipt the owner refuses is 409 with the owner's reason.
   - An owner that cannot answer, or one that predates the lookup, is 503 with
     `retryable: true`, and the approval keeps its state.

   Scouting drafts are a person's request with their own seal, not advice, and are unaffected.
9. **Sampling plans follow the receipt.** The platform hands a turn's sampling plans to
   soil-service only when the advice event was persisted. A stored plan is what a later lab
   sample is accepted against, so it is part of a governed record. Otherwise the reply says
   `{"stored": 0, "withheld": "advice_receipt_not_persisted"}`.

## Alternatives considered

- **A receipt-reference column (v320) on `decision_records`.** Rejected for now. The stamp
  inside `decision_value` is covered by the decision digest a reviewer approves, needs no
  migration, and is visible to every reader. A column can be added later for indexing.
- **decision-service reads `events` itself.** Rejected. `events` belongs to the platform, and a
  cross-owner read would break `db_ownership.yml`.
- **A new Platform verification route that decision-service calls.** Rejected. It would spend
  route budget (617 of 623) and add a network hop on every decision. The platform is already the
  only caller that forwards decisions.
- **Send a request id from the advisor and dedup on it.** That would need `ai_evidence_runtime.py`
  (#2008/#2009) or `main.py` (#2016) to add the id to the event body. The owner-side
  fingerprint gives the same guarantee for replays without that coupling.
- **Refuse every unkeyed request.** Rejected. General chat must stay available.

## Consequences and limits

- **A receipt does not say that the decision follows the advice.** It proves that this advice was given for
  this tenant and field. It does not prove that the decision follows it: a decision for 999 mm can
  cite advice that said 12 mm. The reviewer sees both.
- **A receipt is not bound to the person who asked.** It is checked for the tenant and the field.
  A receipt from another user's question about the same field is accepted: a farm's manager may
  decide on advice that the agronomist asked for, and the caller's own right to record the
  decision is checked separately. The fingerprint does include the caller, so two people asking
  the same question get two receipts.
- **A receipt has no age limit unless the owner sets one** (`ADVICE_RECEIPT_MAX_AGE_SECONDS`, empty
  today). Until then advice from an earlier month still verifies.
- **Undeclared advice cannot be detected.** A caller that copies advice into a decision without
  naming the advisor or the receipt is recorded as any other decision. That includes an advisor
  reply whose `audit_event` holds no receipt and no event type (the audit call failed).
- **Deployment order:** the platform goes first. An advisor that is ahead of its platform receives
  no receipt it can verify, so it withholds approvals and answers approve and resume with 503. It
  never falls back to storing them unchecked.
- The decision-service check trusts a stamp sent under the shared decision-service token. A
  caller holding that token could forge a stamp; the platform cannot.

  Gap `ADVICE-RECEIPT-STAMP-UNSIGNED-01`. **The code for a signature is there and off:** the
  platform signs the nine fields of the stamp with Ed25519 (`owner_signature`), and
  decision-service and the advisor check it with the public key alone. Ed25519 rather than HMAC,
  so that no reader can sign. The gap stays open until the keys are set.
  - `ADVICE_RECEIPT_SIGNING_PRIVATE_KEY` (platform only), `ADVICE_RECEIPT_VERIFY_PUBLIC_KEY` (all
    three) and `ADVICE_RECEIPT_SIGNATURE_REQUIRED`. A reader that has the public key refuses an
    unsigned stamp even with the flag at 0; one that gets a signed stamp without the key answers
    503. Decisions that cite no advice are not affected.
  - **All three change together, while nobody records a decision that cites advice.** In between,
    a platform that keeps the decisions itself (`platform_sor`) stores the decision and answers
    200, and decision-service refuses the copy sent to it: 422 when only the readers have the key,
    503 when only the platform signs. The copy is then missing there. A platform that has the
    public key without the private one refuses before it stores anything.
  - **A signed body has one identity.** With the public key set, a decision or a dispatch that named
    no id gets one from the signed body itself, so a retry finds the stored row whatever its
    `Idempotency-Key` says, and a direct write under another id is refused
    (`receipt_decision_id_mismatch`). A stored signed dispatch is not written again: a replay
    answers with the state it has reached. A retry signed again with another key, while keys are
    being changed, answers 409 and writes nothing: the row under that id is the stored one.
    **This version must run before the keys are set.** A signed row written by an older version has a random id, and a retry of it would be a second row.
    No environment has the keys, so no such row exists and nothing looks for one.
  - **The stamp is sealed to one body.** When a decision or a dispatch command leaves for
    decision-service the platform signs the stamp again with the SHA-256 of the whole body
    (`body_sha256`). decision-service, once it has the public key, refuses a stamp that is not
    sealed or that is sealed for another body: a holder of the service token cannot move a stamp
    to another decision. The record it is about to store must also be the one that was sealed: a
    value changed inside decision-service after the body arrived is refused the same way, and only
    the move of a typed provenance into the decision value is expected. The platform itself still
    may cite one receipt in two decisions on a field. **This version is deployed while the keys are off**, the platform first. With the keys
    already set neither order works: a new decision-service refuses the older platform's unsealed
    stamp (`receipt_sealed_for_another_body`), an older one refuses the sealed stamp
    (`receipt_signature_invalid`).
  - **Keys change without a gap, in three steps.** (1) Every service, in any order: the new public
    key, with the old one in `ADVICE_RECEIPT_VERIFY_PREVIOUS_PUBLIC_KEY`. The platform goes on
    signing with the old private key, which it accepts beside either public key. (2) Once every
    reader has both, the platform gets the new private key. (3) The old public key is taken away.
    From then on a decision whose advice it signed takes none of the steps listed below.
  - **Age:** with `ADVICE_RECEIPT_MAX_AGE_SECONDS` set, the signature is required and advice older
    than the limit is refused, both when it is recorded and at each later step. An unreadable limit
    answers 503. The legacy settings are one number or a list by kind of
    operation (`irrigation=86400,soil=172800,pesticides=172800,other=604800`; the kinds are the
    specialties of ADR-0052, `other` is the general limit). Fertigation is water and fertilizer at
    once, so a name that starts with `fertigation` has the shorter limit of `irrigation` and `soil`;
    a key of its own (`fertigation=43200`) can shorten that and never lengthen it. This is a word for
    how long advice lasts only: who approves fertigation is still the specialty `soil`. An irrigation
    whose command or task says fertigation is held to both. The kind is read from the type of the
    decision, or from the operation it declares when its type is general. Where a record names two
    kinds, the shorter limit holds; where it names none, or one that the policy does not know, the
    shortest of the list. (decision-service files a decision sent without a type as
    `recommendation`, which is general.) The advisor's own approve and resume name no operation, so
    the shortest holds there. From the plan on, what is being done counts as well: advice behind a
    general decision is held to the age of irrigation when the plan is an irrigation or the command
    opens water, and to the shortest age when the policy does not know the plan's operation. A plan
    to stop adds no limit of its own when it is named `stop_irrigation`, `stop`, `close`,
    `close_valve` or `off`; under another name it is held like any plan. A task that names a
    command which is not a CLOSE is held to the age of irrigation. A device's CLOSE is asked nothing, nor is a
    person's task to stop (see the item on a plan to stop, below). Give a list only once
    all three services run a version that reads it: an older one answers 503 to it, and to the key
    `fertigation`. The owner approved these longest ages on 2026-12-26, and that they stay switched
    off: irrigation and fertigation 24 hours, fertilization and protection 48 hours, general
    operations 72 hours; the numbers in the list above are only an example of its form. The owner's
    table of the same day also recommends 7 days for planning; that figure was not part of the
    approval. They are maxima to calibrate downward: `irrigation=86400,soil=172800,pesticides=172800,other=259200`.
    There is no key for planning, because no decision is filed under that name. Nothing checks yet
    that a configured number stays under its maximum.
  - **Draft R3.6 on the isolated reconciliation branch only.** The explicit selector
    `r3.6` remains inactive by default. The draft includes a seven-day planning window
    which has no production approval under this ADR. Do not enable the profile until
    the owners reconcile that decision and the calibration evidence. The existing
    per-farm limit may only shorten the deployment window. A device CLOSE or a
    proven stop remains outside this start gate.
  - With this profile, field advice records a digest of field and geometry versions,
    active season and approved soil evidence at event creation. It participates in deduplication
    and is checked at each owner lookup. Missing legacy digests and changed evidence require
    fresh advice. A missing field or ambiguous active season also blocks verification.
    Decision-service rechecks signed age locally at the later stages below. It does not query
    the current field state there. Revalidation of changed dependencies after the final owner
    lookup remains an activation blocker.
  - A keyed decision retried across the switch carries another stamp than its first attempt, so
    the retry is answered 409.
- **Advice holds for the field it was given about.** The advice event keeps one SHA-256 of the
  field's material state (`field_material_digest`): its boundary, crop and irrigation type, and of
  its active season the id, crops, cultivar, sowing date, irrigation type and status, and the
  approved soil results the advisor reads. The platform compares it with the present state, so it
  does not matter when a change was made, by whom, or whether it left an event. A difference, or a
  field that is gone, is `field_changed_since_advice`: 422 when a decision that cites the advice is
  recorded, 409 when that decision is to be carried out or the advisor's own approval is approved or
  resumed. No setting switches this on, and it needs no signature keys.
  - It is the field **as the advisor read it**: the platform gives the digest with the state
    (`GET /internal/fields/{id}/state?ai_context=true`), taken before the rest of that answer, and
    the advisor hands it back with the advice. Without it, which is also when another service
    gave the advisor the field's state itself, the platform takes the field as it is when the
    advice is recorded.
  - It is part of what makes two advice events the same, so the same question asked again after a
    change gets a new receipt.
  - Not a change: the same boundary saved again, also from another corner (its coordinates are
    rounded to `1e-7` degree, about a centimetre); the same crops again; a planned season;
    notes, targets, a harvest and a simulated yield; a soil result that nobody approved yet, or that
    is approved again or published. A field that is changed back is the field the advice was about.
  - **Any newly approved soil analysis of the field voids the advice given before it, advice about
    irrigation too**, and so does a correction, from the moment it is entered, or a result withdrawn.
    Each result counts with its id, zone, analyte, method, unit, depths, sampling date and value, so a
    second measurement with the same number is a change. A sample older than one already approved for
    the same measurement is read by nobody and changes nothing. They are the rows of the advisor's
    own query (`lab_store._advisor_soil_rows`), however many: past 256 the advisor is shown none, and
    a change is still seen. If they cannot be read nothing is said about the field: 503 when it is
    compared, when the advisor asks for the field's state and when advice is recorded without a
    digest; water that already ran is recorded.
  - The text is compared as it is written. **Another letter case of a crop, and one more point on
    a straight edge of the boundary, void the advice** although the field is the same: advice is
    asked for again, never followed wrongly.
  - **Advice stored before this version has no digest** and is refused as
    `field_state_not_recorded_with_advice`: nobody can show that its field is the same. The answer
    says to ask for new advice.
  - decision-service does not see the field. Before an execution request that acts on cited advice
    it answers 409 with the reason `advice_field_state_unchecked`, the receipt and its field. The
    platform's client compares, and asks again with the receipt under `advice_field_unchanged`,
    signed like the word on a ledger row (method, path and query, tenant, one minute). If the
    platform cannot compare it answers 503 `advice_field_check_unavailable` and nothing is
    requested. A second request for what was already requested is told so, and nobody is asked.
  - **A person's irrigation opens no execution request**, so the plan says it: `advice_check` of
    `GET /v1/execution-plans/{id}` holds what decision-service refuses today (age, signature, a
    withdrawn key) or the same question. The platform refuses to create, approve and start a manual
    run on it, and so needs decision-service to answer at all three. A check that is there but
    cannot be read is `advice_field_check_unavailable` (503). **What was already irrigated is never
    refused for its advice**: it is recorded with the reason among its `plan_violations` (ADR-0046).
    A confirm still needs decision-service to give the plan: while it is down the answer is 409
    `APPROVED_PLAN_RECHECK_UNAVAILABLE`, to be sent again.
  - An older decision-service sends no `advice_check`. The platform then looks for the decision among
    the newest 200 of the field (`GET /v1/decisions`): one that is seen to cite advice waits
    (503); one that is not found, or a list the service refuses to give, goes on as before. An
    answer that is not such a list stops the run (503), and at a confirm it is the recorded reason.
  - A device's CLOSE, whatever is requested under a plan to stop, and the stopping or cancelling of
    a manual run are never asked.
  - Not covered: advice for the farm as a whole, which names no field; a change between the request
    and its claim by the adapter, which may be up to 3600 s by default
    (`DECISION_EXECUTION_REQUEST_MAX_AGE_S`); a change during a manual run or after the last opening
    of an automatic one (each later opening asks again, and a changed field ends the run);
    approval, plan and authorization of a decision, which open nothing; other data of the field,
    such as its `irrigation_efficiency_pct`, a water analysis, a soil analysis kept only in the
    older tables, a satellite image or its water balance (the ledger's own proposals have their own
    check). A new PostGIS may write a boundary differently: advice from before it is then refused,
    never passed.
  - Order of rollout: the platform first, then decision-service, then the advisor. **Until
    decision-service is updated, an opening by a device or a task on cited advice is not checked for
    its field at all**: only the older one's own refusals (age, signature) stand, and a person's
    irrigation is held as said above. An older platform passes the 409 on, and what cites advice
    waits. An older advisor hands nothing back, and the platform's own reading is used. Advice of
    the day before the rollout has to be asked for again.
    `DECISION_SERVICE_TOKEN` must be at least 32 characters, or the platform cannot sign (503).
- Two identical unkeyed questions from the same caller on the same UTC day, with the same
  evidence and output, produce one event and one receipt. This is intended.
- Downstream of a decision (review, execution plan, dispatch authorization, execution request)
  is asked again: at approval, plan, authorization, execution request and the adapter's first claim, the
  stored decision's stamp is checked in the same transaction, so one recorded before this gate, one
  whose key was withdrawn and one past the age limit stop there. The body's seal is not computed
  again: the row's evidence is kept by a trigger. A device's CLOSE is not asked when it is requested
  or claimed. Before that there is no command to tell a CLOSE by: one that needs a new decision,
  and whose decision cites advice, is asked at approval, plan and authorization like any other. A
  CLOSE under an authorization nothing was requested on yet, or under a run's own, is not held up;
  a closing decision that cites no advice is never asked, so close without a citation. A command its
  adapter had already claimed is answered with no time left, so that it gets its receipt and opens
  nothing. A verifier without its keys answers 503, to a repeated claim as well. The platform's
  notification queue (`dispatch_decisions` to a message for a person) does not ask again.
- A write that keeps no receipt refuses a body that cites advice, even one with a verified
  receipt: `422 ADVICE_AUDIT_RECEIPT_REQUIRED`, reason `advice_requires_governed_decision`
  (`refuse_unbound_advice`). Advice becomes an irrigation schedule, an open valve, a task, an
  activity, a prescription, an outcome or a day of the water ledger only through a governed
  decision, or without the citation. The ledger is in the list because the next proposal to
  irrigate is computed from the balance a person states there, and it carries no citation.
  **Two records of what was done are not in it:** an operation of the farm's book
  (`POST /api/v1/farm-ledger/operations`), whose completed irrigation is projected to the day of
  the ledger, and the as-applied record of a manual irrigation. Water that reached the field is
  booked whatever the note beside it cites: refusing it would hide real consumption.
- These, and no others, are never asked, and what they cite is dropped or kept as plain text, as
  before: a valve state `closed`; an execution request to `equipment`, written exactly so, that
  names a command and whose every command is one of `close`, `close_valve`, `off`, `stop` and
  `stop_irrigation` (`closes_a_device`, the rule the item above uses); a task `cancelled`; an
  activity `cancel` or `skip`; a rejected review or pest escalation; an inspection sent back; a dry
  run of the two weather writes, which saves nothing. The
  five names are the only stop vocabulary there is: `SAFE_DIRECTION_COMMANDS`, which the actuator
  turns into a CLOSE. A command by another name (`emergency_stop`, `shut_off`) is no stop to the
  actuator either, and nothing in the repository sends one. It is asked, and so is a person's task
  and a request that names no command: refused if it cites advice, and goes on without.
- Every execution plan is asked, one named `stop_irrigation` too: it carries no command, so its
  name does not say what will be done under it, and it moves no valve itself. One stop is held up
  by this: a new plan to stop whose own body cites advice. It is sent again without the citation.
  The name does bind what follows: under a plan whose operation is one of the five,
  decision-service refuses an opening with 409 `closing_plan_opens_nothing`, a device's or one a
  person is told to do. Of a person's task every `command`, `cmd` and `action` is read, at any depth: one that
  names a command outside the five (`open_valve`, `inspect`, `shut_off`), or writes it as an object or a list,
  is refused as an opening would be. The claim asks this again, for a request stored before the rule.
  Such a request is not sent again under its authorisation: before a deployment look for queued tasks of a plan to
  stop, and have them done or send the stop alone under a new authorisation.
- **A person's task to stop is asked nothing when a stop is all it says**, under a plan to stop: neither the
  age or state of the advice, at the request and at the claim, nor the water ledger. It may hold one of the
  five words as `command`, `cmd` or `action`, or none; what it is about (`device_id`, `device`, `valve_id`,
  `field_id`, `zone_id`, `decision_id`, `execution_plan_id`, `dispatch_authorization_id`), each as one word,
  and the plan's own zone by the plan's own name; the same inside `payload`; and `duration_sec` beside a named close. A task that holds anything else (a free
  text, `amount_mm`, a list, a key not listed here) may tell a person to open, and no code can judge that. It
  is then asked for the state of the advice as any task is, and where the plan rests on a day of the water
  ledger it is refused with 409 `water_ledger_stop_task_says_more`, whose words say how it passes: send the
  stop alone. Where no ledger is asked it is stored, and moves no valve.
  What a name of one word says is not judged: `valve_id: "open_valve"` passes as a name, and so does whatever
  stands in the request's own `target_id`. Approval, plan and authorisation ask about the advice of a plan to
  stop as of any plan; only the request and the claim of a clear stop do not.
- A rejected pest escalation that cites advice is recorded as a rejection of what it names, without
  the fields that cite, so that a later approval of the same workflow does not carry them on.
- These writes had no bound before, so theirs is wider: 200,000 values, 5,000,000 characters and
  1,000,000 numbers. `POST /api/v1/sync` has that bound once for the whole batch: what one direct
  request may cost. One operation takes at most half of what is left, so a large one does not cost
  the small ones after it their place. Only the operation that cites advice, or that is over the
  bound, is refused; it is named with its own reason and not queued. `body_too_large_to_check`: no
  batch would take it (nested too deeply, or over the share of the first operation of a batch).
  `batch_too_large_to_check`: what the batch had left did not hold it, so it is sent again alone.
  A skip or a cancel is always kept.
- The check runs on the loop that also serves a valve close, and pauses for a millisecond about
  every 2,048 values or 262,144 characters of text, counted across all the operations of a batch.
  A thread would hold the same GIL. Measured over HTTP on a shared machine, the slowest close
  beside one request at a bound: 50 operations of 199,000 strings, 9.1 s before and 0.46 s now, of which 0.4 to 0.5 s is reading 70 MB of JSON (the same
  with the check left out); a direct request, 72 to 368 ms before and 10 to 99 ms now on a quiet
  machine. On a busy one single closes took up to 232 ms, and up to 217 ms with the check left
  out: that is the reading of the body and the machine, not the check. 198 operations of 1,000
  strings, each less than one turn: 237 to 258 ms while each operation counted for itself, 9 to
  14 ms with one count for the batch (12 to 16 ms with the check left out). The check itself
  takes up to 1 s of the large request's own time.
- The routes this covers, and the domain writes that still do not check, are listed in gap
  `DOMAIN-OWNER-ADVICE-RECEIPT-HOOKS-01`, with the citations the scan does not see.
- `events` is append-only. The live test uses fresh tenants and does not delete events.
