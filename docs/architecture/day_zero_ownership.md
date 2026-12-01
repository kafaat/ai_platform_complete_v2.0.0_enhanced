# Initial field guidance boundary (OP-14b)

Decision date: 2026-12-01. The scope is classification and preservation of the
current field-creation owner, not approval of a new recommendation feature.

`api/routers/fields.py::_insert_field_within_tx` calls
`api.onboarding.register_field_creation_intents` within its existing transaction.
That owner registers imagery/weather tracking and conditionally enqueues the
existing bootstrap journal. `FIELD_BOOTSTRAP_ENABLED` stays off by default. The
journal's owner adapters and native PostgreSQL/RLS acceptance remain rollout
requirements; completion of transport or a journal does not prove agronomy ready.

`core/day_zero_advisory.py` and `core/soil_recommendations.py` are retained offline
reference formats. Neither is called by the product creation path. They accept
plain values without a tenant, source receipt, freshness or lab qualification
contract. Connecting them merely to remove an orphan would introduce an
unapproved recommendation path. Their numeric rules and tests remain unchanged.
References describing an immediate creation-time experience are a prototype
design, not evidence that the present creation route supplies those inputs.

Before a future product view uses initial guidance, it must read qualified inputs
through the current onboarding/canonical-state owners, preserve tenant/field and
state identity, maintain existing recommendation gates, and prove repeat calls
do not create duplicate recommendations. No new storage, migration, scheduler,
agricultural formula, dose or write authority is introduced by this patch.

This decision is separate from OP-14a. Crop diversity remains offline, while
`api.field_portfolio` remains the current read model for field/water allocation;
its water allocation is not evidence that crop-diversity analysis is consumed.
