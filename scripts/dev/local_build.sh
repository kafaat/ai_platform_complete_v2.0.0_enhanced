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
#   2. create, if missing, the buildx builder `sahool-lcache` (docker-container driver, attached
#      to that network with --driver-opt network=sahool-lcache). It is selected per command with
#      --builder only; this script never runs `buildx use`;
#   3. run a throwaway probe build with that builder: its RUN steps do `apt-get update` through
#      apt-cacher-ng and `pip download` a real wheel through devpi. A failed probe stops here;
#   4. `docker compose build --builder sahool-lcache` the service, with COMPOSE_PARALLEL_LIMIT=1,
#      and print the time.
# Builds use no host port. No cache port is published beyond 127.0.0.1.
# Remove the builder with:  docker buildx rm sahool-lcache
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CACHE_COMPOSE="$ROOT/scripts/dev/compose.local-cache.yml"
NETWORK="sahool-lcache"
BUILDER="sahool-lcache"
BUILDKIT_IMAGE="moby/buildkit:v0.35.1@sha256:baf6138eb8c37644800c7c913fba051e840ebb9ba13eaf92d92ef9a1712d0b4c"
PIP_URL="${LCACHE_PIP_INDEX_URL:-http://devpi:3141/root/pypi/+simple/}"
PIP_HOST="${LCACHE_PIP_TRUSTED_HOST:-devpi}"
APT_URL="${LCACHE_DEBIAN_MIRROR:-http://apt-cacher-ng:3142/deb.debian.org}"
# The probe image is Debian, so the probe always uses the Debian form of the mirror.
PROBE_APT_URL="http://apt-cacher-ng:3142/deb.debian.org"
PROBE_WHEEL="${LCACHE_PROBE_WHEEL:-numpy==2.5.3}"
PROBE_IMAGE="python:3.12.15-slim-bookworm@sha256:6a0e06f5ba0b373d051aabd3fffb9b873f27f9a2a3a14bcbe37dee6f0e3bbc70"

mode=cache
service=""
for arg in "$@"; do
  case "$arg" in
    --probe-only) [ "$mode" = direct ] && { echo "--probe-only and --direct exclude each other" >&2; exit 2; }; mode=probe ;;
    --direct) [ "$mode" = probe ] && { echo "--probe-only and --direct exclude each other" >&2; exit 2; }; mode=direct ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    -*) echo "unknown option: $arg" >&2; exit 2 ;;
    *) service="$arg" ;;
  esac
done
if [ "$mode" != probe ] && [ -z "$service" ]; then
  echo "usage: $0 [--probe-only | --direct] <service>" >&2
  exit 2
fi
# Their Dockerfiles cannot use the plain-HTTP devpi: knowledge-graph and rag-retrieval declare no
# PIP_TRUSTED_HOST, model-registry-adapter declares no pip build argument at all.
if [ "$mode" = cache ]; then
  case "$service" in
    *knowledge-graph*|*rag-retrieval*|*model-registry-adapter*)
      echo "$service cannot use the local cache (its Dockerfile cannot trust the plain-HTTP devpi)." >&2
      echo "build it without the cache: $0 --direct $service" >&2
      exit 4 ;;
  esac
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

export COMPOSE_PARALLEL_LIMIT=1
# docker-compose.v9.yml requires both for the immutable build identity.
export TESTED_SHA="${TESTED_SHA:-$(git -C "$ROOT" rev-parse HEAD)}"
export SAHOOL_BUILD_ID="${SAHOOL_BUILD_ID:-local-${TESTED_SHA:0:12}}"

start_caches() {
  docker compose -f "$CACHE_COMPOSE" up -d --build --wait
}

# A user-defined network cannot be a `build.network` (BuildKit accepts only default, host and
# none there). The builder container itself joins the cache network instead, and its RUN steps
# share its network namespace (--oci-worker-net=host), so Docker's DNS resolves `devpi`.
ensure_builder() {
  local info
  if ! info="$(docker buildx inspect "$BUILDER" 2>/dev/null)"; then
    echo "creating buildx builder $BUILDER (remove later with: docker buildx rm $BUILDER)"
    docker buildx create --name "$BUILDER" --driver docker-container \
      --driver-opt "network=$NETWORK" --driver-opt "image=$BUILDKIT_IMAGE" \
      --buildkitd-flags "--oci-worker-net=host"
    info="$(docker buildx inspect --bootstrap "$BUILDER")"
  fi
  if ! grep -Eq '^Driver:[[:space:]]+docker-container' <<<"$info" || ! grep -q "network=\"\?$NETWORK" <<<"$info"; then
    echo "builder $BUILDER is not a docker-container builder on network $NETWORK." >&2
    echo "remove it with 'docker buildx rm $BUILDER' and run this script again." >&2
    exit 3
  fi
  # Not every buildx version prints the daemon flags; when it does, they must carry
  # --oci-worker-net=host. When it does not, a wrong builder shows up as a probe failure.
  if grep -q '^BuildKit daemon flags:' <<<"$info" && ! grep -q -- '--oci-worker-net=host' <<<"$info"; then
    echo "builder $BUILDER lacks --oci-worker-net=host, so RUN steps cannot resolve devpi." >&2
    echo "remove it with 'docker buildx rm $BUILDER' and run this script again." >&2
    exit 3
  fi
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
  echo "probe: RUN steps via builder $BUILDER -> $PROBE_APT_URL and $PIP_URL ($PROBE_WHEEL)"
  # No --load: the probe image is thrown away, only the RUN steps matter.
  docker buildx build --builder "$BUILDER" --no-cache --progress plain \
    --build-arg "DEBIAN_MIRROR=$PROBE_APT_URL" \
    --build-arg "PIP_INDEX_URL=$PIP_URL" \
    --build-arg "PIP_TRUSTED_HOST=$PIP_HOST" \
    "$tmp/probe" || {
    rc=$?
    echo "probe: FAILED (exit $rc): RUN steps did not reach the caches through builder $BUILDER." >&2
    echo "check the caches, then recreate the builder: docker buildx rm $BUILDER" >&2
    exit "$rc"
  }
  echo "probe: OK"
}

build_service() {
  local -a args=()
  if [ "$mode" = cache ]; then
    # PIP_TRUSTED_HOST is needed only because the local devpi endpoint is plain HTTP.
    # Upstream (devpi -> pypi.org) stays HTTPS with certificate verification.
    args=(--builder "$BUILDER"
          --build-arg "PIP_INDEX_URL=$PIP_URL"
          --build-arg "PIP_TRUSTED_HOST=$PIP_HOST"
          --build-arg "DEBIAN_MIRROR=$APT_URL")
  else
    args=(--build-arg "PIP_INDEX_URL=https://pypi.org/simple"
          --build-arg "DEBIAN_MIRROR=")
  fi
  local start end
  start="$(date +%s)"
  docker compose --project-directory "$ROOT" -f "$ROOT/docker-compose.v9.yml" \
    build --progress plain "${args[@]}" "$service"
  end="$(date +%s)"
  echo "elapsed: $((end - start)) s  (service=$service mode=$mode)"
}

case "$mode" in
  probe) start_caches; ensure_builder; probe ;;
  cache) start_caches; ensure_builder; probe; build_service ;;
  direct) build_service ;;
esac
