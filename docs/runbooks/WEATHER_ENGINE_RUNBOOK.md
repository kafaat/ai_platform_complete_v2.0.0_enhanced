# SAHOOL Weather Engine Runbook

## Scope
This runbook covers the SAHOOL weather map layer where Open-Meteo provides data and SAHOOL renders map tiles, wind animation, legends, probes, operation plans, task drafts, and recommendation drafts.

## Core runtime checks
Run these after deployment or after changing weather code:

The protected checks and cache pruning require the service credential in
`SAHOOL_AGENT_TOKEN`, sent as `X-Agent-Token`. Supply it through the operator's secret
environment; do not put its value in a command argument, URL, shell trace, or report.
Use HTTPS outside a trusted local connection. The CLI sends this header only to
`runtime-contract`, `env-doctor`, and `metrics.prom`, and refuses redirects.

```bash
# SAHOOL_AGENT_TOKEN must already be exported by the secret environment.
set +x
: "${SAHOOL_AGENT_TOKEN:?Set SAHOOL_AGENT_TOKEN through the secret environment}"
export BASE=http://localhost:8000
weather_internal_curl() {
  printf 'X-Agent-Token: %s\n' "$SAHOOL_AGENT_TOKEN" |
    curl --fail --silent --show-error --max-redirs 0 --header @- "$@"
}
python3 scripts/weather_runtime_smoke.py --base-url "$BASE"
```

The curl helper passes the header on standard input rather than exposing it in the
curl process arguments. It does not follow redirects. Manual checks use the same
credential and expected response as the CLI:

```bash
curl -fsS http://localhost:8000/api/v1/weather/readyz
curl -fsS http://localhost:8000/api/v1/weather/self-test
weather_internal_curl "$BASE/api/v1/weather/runtime-contract"
weather_internal_curl "$BASE/api/v1/weather/env-doctor"
curl -fsS http://localhost:8000/api/v1/weather/layers
```

Expected status: `readyz.status=ready`, `self-test.status=ok`, `runtime-contract.status=ok`, `env-doctor.status=ok`.

### Smoke CLI result contract

The existing `--base-url` and `--include-external` flags remain. Exit code `0` means
the requested smoke contracts passed; `1` means a missing credential, transport,
HTTP, readiness, or response-schema failure. A base URL must use HTTP(S) and must
not contain credentials, a query, or a fragment. Responses are bounded to 1 MiB;
reports contain safe error codes and exception classes, never response previews.
If the plan includes protected probes and the credential is absent, the CLI exits
before making any request, including the public probes in that plan.

**Acceptance change:** readiness now requires HTTP `200` and `status=ready`.
`degraded` or `503` fails the smoke, including when a breaker was intentionally
opened. That deliberate failure can be useful during a drill; it is not deployment
acceptance. Other control responses are checked as JSON objects rather than by
finding a word anywhere in the response.

With `--include-external`, optional `429`/`502` responses remain allowed and are
reported as `outcome=allowed_operational_refusal`, `provider_success=false`.
An optional `200` validates an HTTP contract and reports `provider_success=null`:
a cached/degraded response alone does not prove a live provider succeeded.

## Observability
Prometheus/OpenMetrics endpoint:

```bash
weather_internal_curl "$BASE/api/v1/weather/metrics.prom"
```

Human-readable operational endpoint:

```bash
curl -fsS http://localhost:8000/api/v1/weather/observability
```

Canonical **weather-service** cache status:

```bash
curl -fsS http://localhost:8000/api/v1/weather/tile-cache/stats
```

`entries` is a nonnegative integer in memory mode and can be `null` in Redis mode,
where no total Redis key count is measured. `local_entries` is always a nonnegative
integer for that service process's local fallback. The CLI checks these fields;
`items` belongs to the separate platform snapshot.

Clean expired entries in **this platform process's memory cache**:

```bash
weather_internal_curl -X POST "$BASE/api/v1/weather/tile-cache/prune?expired_only=true"
```

Missing or incorrect `X-Agent-Token` is rejected with `403` before pruning.
`expired_only=true` removes entries past the stale TTL; `false` also removes stale
entries past the fresh TTL. Inspect the returned `before`, `removed`, `after`, and
`cache` values, or `observability.cache`, to verify this operation.

| Surface | Owner and scope | Meaning |
|---|---|---|
| `tile-cache/stats` | `cache_owner=weather-service`, `cache_scope=service_cache` | Canonical service cache and its local fallback |
| `observability.cache` and `sahool_weather_cache_items` | `sahool-platform`, `process_memory` | Local compatibility dictionary in the answering platform process |
| `tile-cache/backend` | `sahool-platform`, `platform_compatibility` | Platform compatibility cache configuration; not canonical service configuration |
| `tile-cache/prune` | `sahool-platform`, `process_memory` | Deletes only the answering platform process's local expired/stale entries |

Prune explicitly returns `affects_redis=false` and `affects_weather_service=false`.
It does not invalidate Redis, another platform replica, or weather-service.
Consequently, a successful prune need not change `tile-cache/stats`. There is no
cross-owner invalidation operation in this runbook.

Public Redis diagnostics (`redis_last_error` / service `redis_error`) contain an
exception class such as `ConnectionError`, or the fixed `redis_url_missing` reason.
They do not return connection URLs or exception messages. Backend configuration,
fallback mode, counters, and error classes remain available for diagnosis.

## Frontend smoke flow
1. Open MapHub.
2. Enable the weather layer.
3. Switch layer to wind, temperature, and an operation layer.
4. Click on the map and confirm that the probe popup shows:
   - weather probe
   - operation window
   - operation plan
   - action recommendation
   - create task button
   - save recommendation button

## Rate limiting
The weather engine includes in-process rate limits for high-volume tile/probe/action endpoints. A rejected request returns `429` with `Retry-After`.

The current policy is exposed in:

```bash
curl -fsS http://localhost:8000/api/v1/weather/layers | jq .rate_limits
```

## Action bridge
Dry-run before writing anything:

```bash
curl -fsS 'http://localhost:8000/api/v1/weather/action-recommendation?lat=15&lon=45&field_id=demo-field&operations=spraying,irrigation&hours=0,3,6&model=best_match'
```

Task and recommendation creation endpoints require field-edit permission in non-dry-run mode:

```http
POST /api/v1/weather/tasks/from-operation-plan
POST /api/v1/weather/recommendations/from-operation-plan
```

## Replica and cache ownership
Memory caches and rate-limit windows are process-local. Redis can share the state
of the owner configured to use it, while memory fallback remains local. Canonical
weather-service uses `WEATHER_REDIS_URL` (or `REDIS_URL`) and its own
`WEATHER_CACHE_TTL_S` / `WEATHER_CACHE_STALE_TTL_S`. The platform settings below
configure the platform compatibility cache; they do not configure weather-service.

## V24 — Redis-ready Weather Cache

The platform compatibility cache defaults to process memory:

```bash
curl -s http://localhost:8000/api/v1/weather/tile-cache/backend
```

The platform compatibility cache can enable Redis without changing its API paths:

```bash
export SAHOOL_WEATHER_CACHE_BACKEND=redis
export SAHOOL_WEATHER_REDIS_URL=redis://redis:6379/0
export SAHOOL_WEATHER_REDIS_FALLBACK_MEMORY=1
```

Expected properties:

- Redis is optional; local development continues to use memory.
- When Redis is unavailable, configured memory fallback serves the platform compatibility cache only; canonical weather data still depends on weather-service.
- Cache entries are stored under the `sahool:weather:tile:*` prefix.
- Redis values use the same fresh/stale semantics as the memory cache.
- `/api/v1/weather/tile-cache/backend` reports the effective mode without exposing the Redis URL.
- Prometheus exports `sahool_weather_cache_backend_total` for backend events.

Operational check:

```bash
weather_internal_curl "$BASE/api/v1/weather/env-doctor"
weather_internal_curl "$BASE/api/v1/weather/metrics.prom" | grep sahool_weather_cache_backend_total
```

## V25 — Spatial Interpolation + Redis-backed Rate Limiting

### Smooth tile rendering

The MapHub weather GridLayer requests interpolated tile payloads by appending:

```bash
interpolation=grid
```

Supported API modes:

```text
center  # legacy center-sample payload; lower upstream cost
grid    # 2x2+center payload for smoother SAHOOL SVG rendering
```

Manual checks:

```bash
curl -s "$BASE/api/v1/weather/tile-data/5/16/14?layer=temperature&time=now&model=best_match&interpolation=grid" | jq '.interpolation'
curl -s "$BASE/api/v1/weather/operation-tile-data/5/16/14?operation=spraying&time=now&model=best_match&interpolation=grid" | jq '.interpolation'
```

### Redis-backed rate limiter

Default remains memory mode for local development. Production can enable Redis-backed limits with:

```bash
SAHOOL_WEATHER_RATE_LIMIT_BACKEND=redis
SAHOOL_WEATHER_RATE_LIMIT_REDIS_URL=redis://redis:6379/0
SAHOOL_WEATHER_RATE_LIMIT_REDIS_FALLBACK_MEMORY=1
```

Allowed responses include:

```text
X-RateLimit-Limit
X-RateLimit-Remaining
X-RateLimit-Reset
X-RateLimit-Backend
```

Rejected responses return `429` plus `Retry-After`.

Manual checks:

```bash
curl -i "$BASE/api/v1/weather/tile-data/5/16/14?layer=temperature"
curl -s "$BASE/api/v1/weather/rate-limit/backend" | jq .
weather_internal_curl "$BASE/api/v1/weather/metrics.prom" | grep sahool_weather_rate_limit_backend_total
```
