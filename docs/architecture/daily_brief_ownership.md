# Daily brief ownership (OP-11)

Decision date: 2026-12-01. Reviewed baseline: `3523fe89595a62f9752f5d899a0efcd81b9ab554`.

The mounted POST `/api/v1/fields/{field_id}/daily-ai-brief` route is owned by
`api/routers/productivity.py` and calls `core.productivity_zones.build_daily_ai_brief`.
It accepts the existing `FIELD_VIEW` permission and returns the authenticated tenant
and path field identifier. It computes a summary of supplied values; it does not
read that field from storage, establish observation provenance, or execute work.

## Input boundary

`signals` and `tasks` come from the HTTP request. The response's `input_source`
states `caller_supplied_signals_and_tasks`; `source_policy` retains the compatible
`rule_based_grounded_summary` value. Labels such as `weather`, `satellite`, `lab`
and `workflow` identify a rule's input category, not an automatically connected
worker. The endpoint neither fetches these sources nor proves their quality.
Empty inputs remain not grounded and yield only the existing non-urgent message.
No dose, prescription, write authority, or execution path is added.

## Retained reference formats

| Module | Disposition | Scope that is not enabled |
|---|---|---|
| `core/daily_ai_brief.py` | Offline format reference | Equipment/review-queue inputs and older field-state DTO |
| `core/daily_agronomist_full.py` | Offline format reference | Farm and zone aggregation and older signal DTO |

These modules have unit-test consumers only. Their differing formats have not
been shown equivalent to the mounted endpoint, so they are retained with explicit
module documentation. No second product owner or artificial import is introduced.
Their tests in the historically named `test_final_production_completion.py` and
`test_remaining_gap_completion.py` are reference checks, not production receipts.

The frontend precision hooks remain unwired pending a separately approved product
view. Their request identity and cancellation tests are pre-activation protection;
they do not establish UI use. A future view must supply tenant/session scope and
identify where its observations were read and qualified.

## Evidence

`test_productivity_router.py` exercises the mounted HTTP route with satellite,
weather, lab and task inputs, viewer permission, authenticated tenant changes,
empty inputs and missing authentication. Replacing the actual route binding with
one that drops `signals` fails both source-forwarding cases. The source gate in
`scripts/ci/runtime_contract_gate.py` separately guards the current owner binding;
its output explicitly labels that evidence static, not runtime verification.
