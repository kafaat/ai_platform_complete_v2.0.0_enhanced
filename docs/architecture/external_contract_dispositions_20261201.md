# External contract dispositions (OP-18)

Date: 2026-12-01. Source baseline: `3523fe89595a62f9752f5d899a0efcd81b9ab554`.
Evidence scope is the checked repository and Compose configuration. No production
deployment inventory, API access log or external consumer registry was supplied.
The external observation window is **not measured**, not a zero-traffic window.

## SV-05 — Video transport

`docker-compose.v9.yml` configures `MQTT_BROKER_URL` for `sahool-video-processor`
but no `NATS_URL`; `nats/nats.conf` has no broker identity for that service.
`services/video-processor/stream_events.py` keeps both transport branches. NATS
remains optional and unverified outside this configuration; MQTT is preserved.
The existing per-transport return status is not evidence that a downstream
consumer processed an event. No service, transport, permission or topic is removed.

Decision: retain optional NATS until an external deployment/client inventory can
support a narrower decision. External deployment owner and observed usage remain
unknown; no inference of global non-use is made from the local Compose file.

## SV-06 — Projection proof is distinct from harvest learning

`sahool.events.agronomy.projection.requested` has a consumer in
`workers/canonical_execution_learning_worker.py`. Its known producer is
`scripts/e2e/canonical_projection_jetstream_roundtrip.py`, an explicit fixture
round-trip. Keep that proof and its reserved contract. Product projection activation
still requires an approved application producer and persisted source contract.
The worker's separate `sahool.events.season.closed` handler is not evidence that
the projection-request topic is produced by a harvest flow.

## SV-07 — Intentional reservations

Keep these seven existing `SUBSCRIPTIONS` entries and their reasons in
`event_publish_contracts.yaml`; no publisher is added to satisfy an orphan count:

| Subject | Durable consumer |
|---|---|
| `sahool.alerts.weather` | `notif_weather` |
| `sahool.pest.alert` | `notif_pest` |
| `sahool.irrigation.recommendation` | `notif_irrigation` |
| `sahool.fertilizer.recommendation` | `notif_fertilizer` |
| `sahool.inventory.low_stock` | `notif_stock` |
| `sahool.task.assigned` | `notif_task` |
| `sahool.economic.analysis` | `notif_economic` |

The live domain-event consumer `sahool.events.>` remains separate. Queue provisioning
and acknowledgement semantics are unchanged. Reservation closes the classification
question, not a product feature's runtime acceptance.

## SV-08 — Mounted APIs with unknown external clients

All six routes remain mounted, with their current authorization and tenant checks.

| Method and route | Source owner | Consumer decision |
|---|---|---|
| `POST /api/v1/automation/weather/register` | `api/routers/automation.py` | `external_unknown`; retain |
| `GET /api/v1/automation/weather/cached` | `api/routers/automation.py` | `external_unknown`; retain |
| `GET /api/v1/automation/weather/status` | `api/routers/automation.py` | `external_unknown`; retain |
| `POST /api/v1/automation/imagery/register-field` | `api/routers/automation.py` | `external_unknown`; retain |
| `GET /api/v1/automation/imagery/status` | `api/routers/automation.py` | `external_unknown`; retain |
| `POST /api/v1/cameras/register` | `api/routers/cameras.py` | `external_unknown`; retain |

No identified internal caller is not proof of no client. No deprecation, removal,
route change or fabricated frontend consumer is included. To resolve this boundary,
the deployment owner must provide the relevant deployed revisions, client identity
inventory and an agreed representative observation window. Even a quiet window
alone is insufficient to terminate a documented client contract.

Existing video event, notification publisher-coverage and automation tenant tests
remain local regression evidence. They do not measure external adoption or perform
the live PostgreSQL + JetStream projection round-trip for a new product producer.
