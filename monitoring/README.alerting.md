# SAHOOL Alerting — condition-gated receivers

Real alert delivery (Slack / email / Telegram) is **off by default**. The stack
ships with a base no-op AlertManager config so a fresh deployment never spams a
non-existent endpoint and never produces delivery failures. Real receivers turn
on **only** once their secrets are provisioned.

## The gate

The activation condition mirrors `capabilities.alerting_receivers_active()`:

> alerting is **active** when **any** of these env vars is set:
> `ALERT_SLACK_WEBHOOK`, `ALERT_SMTP_HOST`, `ALERT_TELEGRAM_TOKEN`.

If none are set, alerting is **dormant** — `monitoring/alertmanager.yml` (route →
`null` no-op receiver) stays in use. Silent, by design.

## Files

| File | Role |
|------|------|
| `alertmanager.yml` | Base **no-op** config. Mounted by default. Route → `null`. |
| `alertmanager.overlay.example.yml` | Worked example with **real** receivers + severity routes. Uses `__PLACEHOLDER__` tokens — **no secrets**. |
| `render-alertmanager.sh` | Gate + renderer. Substitutes `__VAR__` placeholders from env → `alertmanager.rendered.yml`. No-op (exit 0) when dormant. |
| `alertmanager.rendered.yml` | **Generated**, contains live secrets. Do **not** commit (add to `.gitignore`). |

## Routing (overlay)

- `critical` → **all channels** (Slack + email + Telegram), `group_wait` 10s, resend hourly.
- `warning` → **Slack only**, default cadence.
- Warning alerts are inhibited while a `critical` for the same `alertname`+`job` fires.

## How to activate

1. **Provision secrets** (env / secret store — never commit them):

   ```sh
   export ALERT_SLACK_WEBHOOK='https://hooks.slack.com/services/XXX/YYY/ZZZ'
   # optional email channel:
   export ALERT_SMTP_HOST='smtp.example.com:587'
   export ALERT_SMTP_FROM='alerts@sahool.example'
   export ALERT_SMTP_TO='ops@sahool.example'
   export ALERT_SMTP_USER='alerts@sahool.example'
   export ALERT_SMTP_PASS='********'
   # optional Telegram channel:
   export ALERT_TELEGRAM_TOKEN='123456:ABC-DEF...'
   export ALERT_TELEGRAM_CHAT_ID='-1001234567890'
   ```

2. **Render**:

   ```sh
   sh monitoring/render-alertmanager.sh
   ```

   - Secrets present → writes `monitoring/alertmanager.rendered.yml` (mode 600).
   - No secrets → prints `alerting receivers dormant — base no-op config in use`
     and exits 0 without writing anything.

3. **Point the AlertManager service at the rendered file.** In
   `docker-compose.v9.yml`, the `sahool-alertmanager` service mounts the base
   config:

   ```yaml
   - ./monitoring/alertmanager.yml:/etc/alertmanager/alertmanager.yml:ro
   ```

   To go live, mount the rendered overlay instead (e.g. via a compose override
   file so the base commit stays untouched):

   ```yaml
   # docker-compose.override.yml
   services:
     sahool-alertmanager:
       volumes:
         - ./monitoring/alertmanager.rendered.yml:/etc/alertmanager/alertmanager.yml:ro
   ```

   Then `docker compose up -d sahool-alertmanager` to reload.

## Why an overlay (not env interpolation)

AlertManager does **not** expand environment variables in its config natively.
The clean pattern is therefore a rendered overlay mounted **instead of** the base
when secrets exist — keeping the committed config secret-free and the default a
silent no-op.

## Safety notes

- `alertmanager.overlay.example.yml` holds **placeholders only** — safe to commit.
- `alertmanager.rendered.yml` holds **live secrets** — gitignore it; it is written
  with `600` perms; the render script never echoes secret values.
- Default behavior = **no delivery, no failures, no noise.**

## Redis state memory

The Compose state store (`sahool-redis-state`) holds token revocations and advisor
records under `noeviction`. Its local health probe checks PING, reads two counters
from `INFO memory`, and posts those values and the observation timestamp to the
existing internal OTLP HTTP listener every health check. Only the state store
reports this budget. The cache has a separate eviction policy. A failed metrics
submission cannot make a healthy store fail its PING check.

Deploy the Redis state service with its read-only probe mount, the collector,
Prometheus and Alertmanager together. A production receiver must be configured
and a test notification acknowledged before relying on delivery. Confirm that
the `otel-collector` scrape is up and that
`time() - sahool_redis_state_observed_seconds{job="otel-collector"}` stays
within 120 seconds of zero. Compare `sahool_redis_state_used_bytes` and
`sahool_redis_state_max_bytes` against the server's counters. This ratio measures
the Redis memory budget, not the container's RSS.

- At 75% for two minutes, review the growth rate and plan capacity. At 90% for
  30 seconds, page operations. The critical notification inhibits the warning
  for the same job. Confirm the state store can accept new revocations.
- A missing or nonpositive limit, missing counters or a clock discrepancy above
  120 seconds triggers a telemetry alert after one minute. Check the probe
  mount, local Redis access, the OTLP metrics pipeline, clocks and scrape status.
- Preserve the revocation and replay records. Do not flush keys or enable
  eviction to silence an alert. Increase provisioned memory with headroom
  for Redis persistence and resynchronize the configured budget if needed.

Validate with Prometheus 2.53.0 from the repository root.

```sh
promtool check config prometheus/prometheus.yml
promtool test rules prometheus/tests/redis-state-memory.test.yml
pytest tests_v9/test_redis_state_memory_monitoring.py
```
