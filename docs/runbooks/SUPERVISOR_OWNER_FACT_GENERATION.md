# Supervisor: general advice through the evidence-policy owner

RAG-01 (P0): the supervisor's `general_advice` no longer calls `local-ai-rag` directly. It
asks the single owner of the evidence policy, the AI agronomist
([`services/ai_agronomist`](../../services/ai_agronomist/main.py), `POST /v1/chat`), from
[`advisory_skill.py`](../../services/supervisor-agent/skills/advisory_skill.py). The
agronomist retrieves through `rag-retrieval` (hybrid Qdrant + BM25), applies the tenant
policy envelope, dated-evidence sufficiency and the structured-claims checker, and has the
owner verify a generated answer before it reports `validated_structured_facts`.

1. **When it asks.** Only with `AI_AGRONOMIST_URL` set (compose:
   `http://sahool-ai-agronomist:8000`; empty means templates only), the caller's verified
   bearer (`context["_platform_bearer"]`), a `field_id` and the verified tenant. Otherwise the
   honest templates answer with `generation_status: not_attempted`.
2. **What it sends.** `X-Tenant-Id` is the tenant of the verified token, never a body or
   context value. `Authorization: Bearer <caller>` is delegated so the agronomist binds the
   field from its owner with the caller's access; `X-User-Id` when known. The body is
   `{question, field_id, crop}`. `current_field_state` is never sent and no service token is
   claimed, so the agronomist reads field state from its owner.
3. **What it publishes.** The agronomist's `answer_ar`, unchanged, only when the reply is
   HTTP 200 with `status: ok`, echoes the caller's tenant and the requested field, reports
   `generation_status: validated_structured_facts` with `generation_surfaced: true` and
   `rag_available: true`, and carries a non-empty answer. The result is `source:
   ai-agronomist`, `ai_generated: true`, `calibrated: false`, with `sources` taken from the
   agronomist's `evidence_ids` (strings only), its `mode` and `rag_available`.
4. **What it withholds.** Any other reply falls back to the templates. The agronomist's own
   `generation_status` (`insufficient_dated_evidence`, `blocked_by_policy`,
   `suppressed_unvalidated_output`, …) and `rag_unavailable_reason` travel with the template
   answer. A reply for another tenant or field carries none of its fields
   (`advisor_rejected`); a transport error, timeout or HTTP 5xx is `advisor_unavailable`; any
   other HTTP status or a body that is not a JSON object is `advisor_rejected`.
5. **No second validation.** The supervisor no longer re-runs the structured-claims checker
   on a reloaded owner snapshot: the agronomist does not return the model document, and its
   `validated_structured_facts` already requires the owner's persisted verification against
   current state for this tenant and field. Re-deriving that verdict locally would be the
   second evidence policy RAG-01 removes.

`local-ai-rag` stays as a service for its other uses; its `owner_selection` guards keep their
source tests in
[`test_supervisor_advisory_diagnose_wiring.py`](../../tests_v9/test_supervisor_advisory_diagnose_wiring.py).
The supervisor's path is tested in
[`test_advisor_source_tagging.py`](../../tests_v9/test_advisor_source_tagging.py) (request
shape, each publication gate, refusals carrying their reason, tenant isolation, and a static
scan proving no supervisor file names `local-ai-rag` or `/v1/query`) and through
`/v1/agent/query` in
[`test_ai_orchestration_forensic.py`](../../services/supervisor-agent/test_ai_orchestration_forensic.py).
The agronomist is an HTTP fake in those tests: they establish the consumer contract and its
fail-closed paths, not live retrieval quality, deployed authentication or agricultural
approval.
