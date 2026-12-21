#!/usr/bin/env bash
# Build ONE service of docker-compose.v9.yml through the local dependency cache.
#
#   bash scripts/dev/local_build.sh raster-tiler-service            # probe + build
#   bash scripts/dev/local_build.sh --probe-only                    # probe the build path only
#   bash scripts/dev/local_build.sh --direct raster-tiler-service   # no cache (fallback/baseline)
#
# Dev machines only. It changes no Dockerfile and no tracked compose file; production, CI and
# Railway never run it. Runbook: docs/runbooks/ALIBABA_PYPI_MIRROR.md ("Local dependency
# cache for Docker builds").
#
# Build path (the same on Linux Engine, WSL2 and Docker Desktop):
#   1. start scripts/dev/compose.local-cache.yml (devpi + apt-cacher-ng on network sahool-lcache);
#   2. use the `docker`-driver builder (BUILDX_BUILDER=default), and write a temporary, untracked
#      override that sets `build.network: sahool-lcache` for the service;
#   3. run a throwaway probe build on that same path: its RUN steps do `apt-get update` through
#      apt-cacher-ng and `pip download` a real wheel through devpi. A failed probe stops here.
#   4. `docker compose build` the service with COMPOSE_PARALLEL_LIMIT=1, and print the time.
# The builds never use host ports, and no cache port is published beyond 127.0.0.1.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CACHE_COMPOSE="$ROOT/scripts/dev/compose.local-cache.yml"
NETWORK="sahool-lcache"
PIP_URL="${LCACHE_PIP_INDEX_URL:-http://devpi:3141/root/pypi/+simple/}"
PIP_HOST="${LCACHE_PIP_TRUSTED_HOST:-devpi}"
APT_URL="${LCACHE_DEBIAN_MIRROR:-http://apt-cacher-ng:3142/deb.debian.org}"
PROBE_WHEEL="${LCACHE_PROBE_WHEEL:-numpy==2.5.3}"
PROBE_IMAGE="python:3.12.15-slim-bookworm@sha256:6a0e06f5ba0b373d051aabd3fffb9b873f27f9a2a3a14bcbe37dee6f0e3bbc70"

mode=cache
service=""
for arg in "$@"; do
  case "$arg" in
    --probe-only) mode=probe ;;
    --direct) mode=direct ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    -*) echo "unknown option: $arg" >&2; exit 2 ;;
    *) service="$arg" ;;
  esac
done
if [ "$mode" != probe ] && [ -z "$service" ]; then
  echo "usage: $0 [--probe-only | --direct] <service>" >&2
  exit 2
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

export BUILDX_BUILDER=default
export COMPOSE_PARALLEL_LIMIT=1
export DOCKER_BUILDKIT=1
# docker-compose.v9.yml requires both for the immutable build identity.
export TESTED_SHA="${TESTED_SHA:-$(git -C "$ROOT" rev-parse HEAD)}"
export SAHOOL_BUILD_ID="${SAHOOL_BUILD_ID:-local-${TESTED_SHA:0:12}}"

require_docker_driver() {
  local driver
  driver="$(docker buildx inspect default 2>/dev/null | awk '/^Driver:/ {print $2; exit}')"
  if [ "$driver" != "docker" ]; then
    echo "builder 'default' uses driver '${driver:-unknown}', expected 'docker'." >&2
    echo "build.network on a user-defined network is used through the docker driver only." >&2
    exit 3
  fi
}

start_caches() {
  docker compose -f "$CACHE_COMPOSE" up -d --build --wait
}

probe() {
  mkdir -p "$tmp/probe"
  cat >"$tmp/probe/Dockerfile" <<EOF
FROM $PROBE_IMAGE
ARG DEBIAN_MIRROR
ARG PIP_INDEX_URL
ARG PIP_TRUSTED_HOST
RUN sed -i -e "s|http://deb.debian.org/debian-security|\${DEBIAN_MIRROR%/}/debian-security|g" \\
           -e "s|http://deb.debian.org/debian|\${DEBIAN_MIRROR%/}/debian|g" \\
           /etc/apt/sources.list.d/debian.sources \\
 && apt-get update
RUN pip download --no-deps --dest /tmp/w --index-url "\$PIP_INDEX_URL" \\
      --trusted-host "\$PIP_TRUSTED_HOST" "$PROBE_WHEEL" && ls -l /tmp/w
EOF
  cat >"$tmp/probe/compose.yml" <<EOF
name: sahool-lcache-probe
services:
  probe:
    build:
      context: .
      network: $NETWORK
      args:
        DEBIAN_MIRROR: "$APT_URL"
        PIP_INDEX_URL: "$PIP_URL"
        PIP_TRUSTED_HOST: "$PIP_HOST"
    image: sahool-lcache-probe:local
networks:
  default:
    name: $NETWORK
    external: true
EOF
  echo "probe: RUN steps on network $NETWORK -> $APT_URL and $PIP_URL ($PROBE_WHEEL)"
  docker compose -f "$tmp/probe/compose.yml" build --no-cache --progress plain probe
  echo "probe: OK"
}

build_service() {
  local -a files=(-f "$ROOT/docker-compose.v9.yml")
  local -a args=()
  if [ "$mode" = cache ]; then
    cat >"$tmp/override.yml" <<EOF
services:
  $service:
    build:
      network: $NETWORK
EOF
    files+=(-f "$tmp/override.yml")
    # PIP_TRUSTED_HOST is needed only because the local devpi endpoint is plain HTTP.
    # Upstream (devpi -> pypi.org) stays HTTPS with certificate verification.
    args=(--build-arg "PIP_INDEX_URL=$PIP_URL"
          --build-arg "PIP_TRUSTED_HOST=$PIP_HOST"
          --build-arg "DEBIAN_MIRROR=$APT_URL")
  else
    args=(--build-arg "PIP_INDEX_URL=https://pypi.org/simple"
          --build-arg "PIP_TRUSTED_HOST="
          --build-arg "DEBIAN_MIRROR=")
  fi
  local start end
  start="$(date +%s)"
  docker compose --project-directory "$ROOT" "${files[@]}" build --progress plain "${args[@]}" "$service"
  end="$(date +%s)"
  echo "elapsed: $((end - start)) s  (service=$service mode=$mode)"
}

require_docker_driver
case "$mode" in
  probe) start_caches; probe ;;
  cache) start_caches; probe; build_service ;;
  direct) build_service ;;
esac
