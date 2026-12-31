#!/bin/sh
# Run only in the Redis state container. Never export credentials, keys, or raw INFO.
set -eu
memory=$(REDISCLI_AUTH="${REDIS_PASSWORD:?}" redis-cli --user sahool-redis-admin --raw INFO memory)
unset REDIS_PASSWORD
used=$(printf '%s\n' "$memory" | awk -F: '$1=="used_memory" {sub(/\r$/, "", $2); print $2}')
limit=$(printf '%s\n' "$memory" | awk -F: '$1=="maxmemory" {sub(/\r$/, "", $2); print $2}')
case "$used" in ''|*[!0-9]*) exit 1 ;; esac
case "$limit" in ''|*[!0-9]*) exit 1 ;; esac

# OTLP gauges share one timestamp. A separate observation time detects a collector
# still re-exposing an old sample after this probe or the state server stops.
now=$(date +%s)
payload=$(cat <<EOF
{"resourceMetrics":[{"scopeMetrics":[{"metrics":[
  {"name":"sahool_redis_state_used_bytes","gauge":{"dataPoints":[{"timeUnixNano":"${now}000000000","asInt":"$used"}]}},
  {"name":"sahool_redis_state_max_bytes","gauge":{"dataPoints":[{"timeUnixNano":"${now}000000000","asInt":"$limit"}]}},
  {"name":"sahool_redis_state_observed_seconds","gauge":{"dataPoints":[{"timeUnixNano":"${now}000000000","asInt":"$now"}]}}
]}]}]}
EOF
)
exec wget -q -O /dev/null -Y off -T 1 --header "Content-Type: application/json" \
    --post-data "$payload" http://sahool-otel-collector:4318/v1/metrics
