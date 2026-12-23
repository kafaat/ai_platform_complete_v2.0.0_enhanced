# ADR-0055 — Advice enters a governed decision only with a persisted, verified audit receipt

- **Status:** Proposed. It changes the decision-service write boundary and the Platform event
  writer, so it is `sensitive` and the merge is the owner's.
- **Date:** 2026-12-23
- **Package:** Decision Integrity (P0), approved by the owner on 2026-12-23.
- **Scope:** `shared/ai/advice_audit_receipt.py` (new),
  `services/sahool-platform/api/routers/internal_service.py`,
  `services/sahool-platform/api/decision_service_client.py`,
  `services/sahool-platform/api/event_catalog.py`, `services/decision-service/main.py`,
  `services/ai_agronomist/advisor_request.py`.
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
   imagery date, and the digests of the model output and sampling plans. The owner stores it in
   the payload.

   Under `pg_advisory_xact_lock` on that fingerprint, an event with the same fingerprint on the
   same UTC day is returned as the receipt and no second event is written. A different output
   is a different advice and gets its own receipt, so a receipt always attests what was shown.
   This works whether or not #2013 lands.
3. **Citation is declared, not guessed.** A record is advice-derived when it carries any of:
   - `advice_receipt_id`, or an `advice_audit_receipt` block;
   - `decision_provenance.producer_id` naming the advisor;
   - an `ai_advice:<receipt>` evidence ref;
   - the advisor as `created_by`.

   Two different receipts in one record are refused. Records that cite no advice are not
   affected.
4. **The owner resolves the receipt.** `decision_service_client.record_decision` and
   `record_dispatch_decision` call `internal_service.bind_advice_receipt` before decision-service
   is reached. This is the single Platform chokepoint, including `submit_governed_candidate` and
   `submit_irrigation_candidate`.

   The lookup runs under the tenant's RLS connection, with an explicit tenant predicate. It
   requires all of the following:
   - `event_type = 'ai.suggestion.generated'`;
   - `actor_id = 'service:ai_agronomist'`, `payload.runtime = 'ai_agronomist'` and a sha256
     `payload_hash`;
   - the same field in both the payload and the entity.

   It then writes the deterministic stamp (`sahool.advice_audit_receipt.v1`: event id, tenant,
   field, payload hash, occurred_at, validation status) over any client-supplied stamp. If the
   database cannot answer, the request fails closed with 503.
5. **decision-service refuses what skipped the owner.** `/v1/decisions/record`, after
   typed provenance is embedded, and `/v1/dispatch/decisions` refuse an advice-derived record in
   two cases:
   - it has no stamp;
   - its stamp is not the platform's, or names another receipt, tenant or field.

   The refusal is 422 and happens before persistence.

   Refusal codes:
   - `ADVICE_AUDIT_RECEIPT_REQUIRED`: `receipt_id_missing` or `owner_verification_missing`.
   - `ADVICE_AUDIT_RECEIPT_UNVERIFIED`: `receipt_not_persisted`, `field_mismatch`,
     `not_an_advice_receipt`, `malformed_receipt_id`, `ambiguous_receipt`,
     `not_owner_verified`, `receipt_mismatch`, `tenant_mismatch` or `tenant_missing`.
   - `ADVICE_AUDIT_RECEIPT_UNAVAILABLE` (503): `owner_lookup_unavailable`.

   Another tenant's receipt is reported as `receipt_not_persisted`, so the refusal does not
   reveal that it exists.
6. **Unkeyed advisor requests run behind a gate.** `run_advisor_request` passes
   `_UnkeyedGate` instead of `None`:
   - The runtime asks the owner for the read-only projection, so no `field_state` row is
     written on the advisor's behalf.
   - Tool audit records and the advice event pass; the owner deduplicates the advice event.
   - A pending approval is refused, so the tool loop reports it as `approval_not_persisted`. A
     pending approval enters a governed approval workflow, and that request must carry an
     `Idempotency-Key`.

   The supervisor's general advice (RAG-01, #2002) sends no tool calls and is unaffected.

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

- The decision-service check trusts a stamp sent under the shared decision-service token. A
  caller holding that token could forge a stamp; the platform cannot.

  A signed attestation (HMAC over the stamp) belongs to the Permissions Carrier, alongside
  #2016's signed assertions. Gap `ADVICE-RECEIPT-STAMP-UNSIGNED-01`.
- Two identical unkeyed questions from the same caller on the same UTC day, with the same
  evidence and output, produce one event and one receipt. This is intended.
- Downstream of a decision (review, execution plan, dispatch authorization, execution request)
  inherits the gate through the decision id. Direct domain-owner writes that might cite advice
  in future are listed for their carriers (gap `DOMAIN-OWNER-ADVICE-RECEIPT-HOOKS-01`).
- `events` is append-only. The live test uses fresh tenants and does not delete events.
