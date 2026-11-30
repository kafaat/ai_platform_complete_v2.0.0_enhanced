# DATA-07 — Jaeger restart witness (local, 2026-11-30)

Scope: `jaegertracing/all-in-one:1.62.0` on a local Docker engine with one named volume. This
is a local container test of the storage settings in `docker-compose.v9.yml`; it is not a
production measurement, and traces are telemetry, not a business or legal record.

| Step | Settings in `docker-compose.v9.yml` after this change | Previous settings (control) |
|---|---|---|
| Start on a fresh named volume | fails without the init job: `mkdir /badger/key: permission denied`; starts after the job chowns the volume to uid 10001 | starts |
| POST one known trace to OTLP `/v1/traces` | 200 | 200 |
| `GET /api/traces/<id>` | 1 trace | 1 trace |
| Remove the container, start a new one on the same volume | — | — |
| `GET /api/traces/<id>` | **1 trace** | **0, `trace not found`** |

Settings under test: `SPAN_STORAGE_TYPE=badger`, `BADGER_EPHEMERAL=false`,
`--badger.directory-value=/badger/data`, `--badger.directory-key=/badger/key`,
`BADGER_SPAN_STORE_TTL=168h`.

Not tested: retention expiry after the TTL, behaviour under production span volume, disk
sizing, and loss of the volume itself (the volume is not backed up).
