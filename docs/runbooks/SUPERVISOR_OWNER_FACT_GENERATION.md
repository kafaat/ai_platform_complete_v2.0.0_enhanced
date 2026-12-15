# Supervisor: owner fact selection through local AI

`general_advice` remains optional behind `LOCAL_AI_RAG_URL`. Its structured generation
path is implemented in
[`advisory_skill.py`](../../services/supervisor-agent/skills/advisory_skill.py) and
[`local-ai-rag/main.py`](../../services/local-ai-rag/main.py).

1. The supervisor uses the request's verified MCP bearer and the server-bound canonical
   field snapshot. `model_selection_context` offers only eligible numeric owner facts,
   their product digests and evidence fingerprint, with no action candidates. Missing
   facts, bearer or owner revalidation capability prevents generation (`not_attempted`).
2. The `/v1/query` JSON body carries `owner_selection` alongside the question, field and
   crop. The local AI endpoint still derives the tenant from its verified JWT; the new
   field is generation input, **not proof of ownership or authorization**. It checks its
   bounded shape and fact types with the existing structured-output parser and uses a
   fixed selection-only prompt. Caller instructions cannot change that prompt contract.
3. Readiness, tenant-filtered retrieval, document admissibility, empty-context refusal and
   provider-failure handling remain in effect. Owner facts do not bypass missing models
   or an unavailable/empty knowledge base. Ordinary queries without `owner_selection`
   retain the document-grounded answer contract.
4. After generation, the supervisor reloads field state using its existing signed owner
   reader and the same caller bearer. `preview_advisory` checks the selected values and
   fingerprint against that current state. Changed evidence, revoked access, an owner
   outage, model prose or unsupported claims withhold the output; the initial snapshot
   is never a fallback for failed revalidation.
5. Publication reconstructs text from the current owner facts and cites their canonical
   fingerprint. Retrieved documents are not cited as the source of owner measurements.
   No decision or action is created, and no scientific calibration is claimed.

The source-wired tests in
[`test_supervisor_advisory_diagnose_wiring.py`](../../tests_v9/test_supervisor_advisory_diagnose_wiring.py)
pass serialized JSON through the real request model, query endpoint, retrieval/prompt
functions, the supervisor factory's signed owner reader and the deterministic publication
gate. HTTP transport, retrieval storage and the language model are local fakes. They
establish the producer/consumer contract and fail-closed paths, not live model quality,
deployed authentication, corpus acceptance or agricultural approval.
