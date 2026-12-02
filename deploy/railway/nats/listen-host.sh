#!/bin/sh
# Prints the NATS bind host: '::' (dual-stack on Linux) when the container has IPv6, else '0.0.0.0'.
# /proc files report size 0 even when they hold content, so `test -s` is WRONG here: read the contents.
# NATS_IF_INET6_FILE is overridable for tests only.
f="${NATS_IF_INET6_FILE:-/proc/net/if_inet6}"
if [ -r "$f" ] && awk 'NF > 0 { found = 1 } END { exit !found }' "$f" 2>/dev/null; then
    printf '::\n'
else
    printf '0.0.0.0\n'
fi
