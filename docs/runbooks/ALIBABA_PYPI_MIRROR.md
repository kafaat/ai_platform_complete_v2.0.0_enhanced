# Alibaba Cloud PyPI Mirror Contract

SAHOOL uses exact direct dependency pins in `services/**/requirements*.txt`. True transitive lock compilation still needs a connected package index.

The current decision is:

```text
Default package index: https://pypi.org/simple
Optional regional mirror: https://mirrors.aliyun.com/pypi/simple/
```

Alibaba Cloud PyPI is supported as a first-class override for CI runners or operator environments where official PyPI is slow, blocked, or routed poorly.

## Default behavior

The helper below defaults to official PyPI and remains operator-overridable:

```bash
source scripts/ci/pip_mirror_env.sh
```

Default exports:

```bash
PIP_INDEX_URL=https://pypi.org/simple
PYPI_MIRROR_URL=https://pypi.org/simple
PIP_TRUSTED_HOST=
PIP_DEFAULT_TIMEOUT=60
PIP_RETRIES=5
```

## Use Alibaba mirror explicitly

For Alibaba Cloud PyPI, override at runtime:

```bash
PYPI_MIRROR_URL=https://mirrors.aliyun.com/pypi/simple/ \
PIP_TRUSTED_HOST=mirrors.aliyun.com \
scripts/ci/compile_transitive_service_locks.sh
```

For Docker builds:

```bash
docker build \
  --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/ \
  -f services/weather-service/Dockerfile \
  -t sahool-weather-service:local \
  .
```

The Dockerfiles still default to official PyPI, but every pip install is guarded with explicit `--timeout` and `--retries`.

For Debian/Ubuntu system packages, the Dockerfiles keep their official apt sources by default. Operators can select a regional mirror for the whole Compose build without editing the files:

```bash
docker compose -f docker-compose.v9.yml build \
  --build-arg DEBIAN_MIRROR=https://mirrors.aliyun.com \
  --no-cache
```

An empty `DEBIAN_MIRROR` preserves the official apt sources. Package authenticity remains protected by the normal apt repository signatures.

Every compose build whose Dockerfile declares `ARG DEBIAN_MIRROR` also forwards
`DEBIAN_MIRROR: ${DEBIAN_MIRROR:-}`, so setting it once in `.env` is enough:

```bash
DEBIAN_MIRROR=https://mirrors.aliyun.com
```

Before 2026-12-01 compose forwarded no `DEBIAN_MIRROR`, so a value in `.env` was ignored
(the sam2-inference build log showed `if [ -n "" ]` on a host that refuses
`archive.ubuntu.com:80`). Enforced by
`tests_v9/test_dockerfile_pip_mirror_guard.py::test_every_compose_apt_build_forwards_the_debian_mirror`.
The CUDA base `pytorch/pytorch` runtime image ships `ca-certificates`, so an `https://`
mirror works there.

## docker compose builds default to Alibaba (2026-10-26)

`docker compose build` uses the Alibaba mirror by default. Every compose build whose
Dockerfile runs `pip install` forwards:

```yaml
args:
  PIP_INDEX_URL: ${PIP_INDEX_URL:-https://mirrors.aliyun.com/pypi/simple/}
```

in `docker-compose.v9.yml`, `docker-compose.rag-kg-mcp.yml` and `docker-compose.v9.gpu.yml`,
and `.env.example` sets the same value. Compose only forwards ARGs listed under `build.args`;
before this, 54 of the 56 pip builds ignored `PIP_INDEX_URL` even when it was set.

To build from official PyPI with compose instead:

```bash
PIP_INDEX_URL=https://pypi.org/simple docker compose -f docker-compose.v9.yml build
```

Scope is deliberate: the Dockerfiles keep `ARG PIP_INDEX_URL=https://pypi.org/simple`, so
GitHub CI and Railway — which build the Dockerfiles directly, never through compose — are
unchanged. Enforced by
`tests_v9/test_dockerfile_pip_mirror_guard.py::test_every_compose_pip_build_forwards_the_alibaba_default_index`.

## Local dependency cache for Docker builds (developer machines)

Slow links make a cold local build slow: `apt-get update/install` and a `pip install` of
about 80 packages are downloaded again by every service. This optional cache keeps them on
the developer's machine and shares them across services and rebuilds. It is opt-in and local
only: no Dockerfile, no production compose, no workflow and no Railway configuration changes.
GitHub CI and Railway build the Dockerfiles directly with their defaults and never read the
files below.

### Host pip config does not reach Docker builds

`config/setup_pip_mirror.ps1`, `pip.ini`/`pip.conf` and host `PIP_*` variables configure pip
on the host only. A Docker build runs pip inside the build container, where it sees only the
Dockerfile `ARG`s. Use build arguments:

| Build argument | Dockerfiles that declare it (`ARG`, counted 2026-12-21) | Cache value |
|---|---|---|
| `PIP_INDEX_URL` | 34 of the 35 Dockerfiles under `services/`, `agents/`, `bots/` | `http://devpi:3141/root/pypi/+simple/` |
| `PIP_TRUSTED_HOST` | 32 of the same 35 | `devpi` |
| `DEBIAN_MIRROR` | 28 of the same 35 | `http://apt-cacher-ng:3142/deb.debian.org` |

`services/knowledge-graph` and `services/rag-retrieval` accept `PIP_INDEX_URL` but not
`PIP_TRUSTED_HOST`, so pip there refuses the plain-HTTP devpi: build them with `--direct`.
`services/model-registry-adapter` declares neither pip argument. The helpers refuse these three
in cache mode and point to `--direct`.

`PIP_TRUSTED_HOST=devpi` is needed only because the local devpi endpoint is plain HTTP inside
the build network. Do not set `PIP_TRUSTED_HOST` for an HTTPS mirror with a valid certificate
(pypi.org, Alibaba): it would only switch off a check that passes. devpi fetches from
`https://pypi.org/simple/` with certificate verification, and pip still checks each file
against the `sha256` in the index link; apt still checks the Debian repository signatures.

### The caches

`scripts/dev/compose.local-cache.yml` runs two caches with persistent named volumes:

- **devpi-server** (`devpi:3141`, index `root/pypi`): a caching proxy of pypi.org. A file is
  downloaded once and served from the volume afterwards. pypiserver was not chosen because it
  serves local files and is not a transparent caching proxy.
- **apt-cacher-ng** (`apt-cacher-ng:3142`) in path-style mirror form. Every `DEBIAN_MIRROR`
  Dockerfile rewrites `http://deb.debian.org/debian` to `${DEBIAN_MIRROR%/}/debian` (and
  `/debian-security` likewise). With `DEBIAN_MIRROR=http://apt-cacher-ng:3142/deb.debian.org`
  apt asks for `http://apt-cacher-ng:3142/deb.debian.org/debian/...`. apt-cacher-ng's manual
  documents this form, the upstream host name as the first path component of the proxy URL,
  as an alternative to configuring it as an apt proxy. The one Ubuntu-based Dockerfile
  rewrites `archive.ubuntu.com/ubuntu` instead, and this value does not fit it: it is not
  covered by the cache.

Both images are built from digest-pinned official bases (`python:3.12.15-slim-bookworm`,
`debian:bookworm-20261123-slim`) with a pinned `devpi-server==6.21.0`.

### How the build reaches the caches

`127.0.0.1` inside a build container is the container itself, and a port published on the
host's `127.0.0.1` is not reachable through `host-gateway` on Linux Engine. A
`build.network: sahool-lcache` does not work either: Compose builds through buildx bake, and
BuildKit accepts only `default`, `host` and `none` as a build network ("network mode not
supported by buildkit … use the network driver-opt in buildx create").

So the builder itself joins the cache network. The helper creates, only if missing, a buildx
builder named `sahool-lcache`:

```bash
docker buildx create --name sahool-lcache --driver docker-container \
  --driver-opt network=sahool-lcache \
  --driver-opt image=moby/buildkit:v0.35.1@sha256:baf6138e… \
  --buildkitd-flags --oci-worker-net=host
```

The BuildKit container sits on `sahool-lcache`, and its `RUN` steps share its network
namespace (`--oci-worker-net=host` means the builder container's network, not the machine's),
so Docker's DNS resolves `devpi` and `apt-cacher-ng` by name. The helper selects the builder
per command with `--builder sahool-lcache` (`docker compose build --builder`, `docker buildx
build --builder`) and never runs `docker buildx use`, so the machine's default builder is left
alone. An existing builder is checked for the docker-container driver and the network option.
`--oci-worker-net=host` is checked only when `docker buildx inspect` prints a `BuildKit daemon
flags:` line, which not every buildx version does. Otherwise a builder without it shows up as a
failed probe, and the message says to recreate it (`docker buildx rm sahool-lcache`). This is
the same path on Linux Engine, WSL2 and Docker Desktop (Windows/macOS). Builds
need no host port. The 127.0.0.1 ports (3141, 3142; change them with
`LCACHE_DEVPI_PORT`/`LCACHE_APT_PORT`) are for the operator's own checks only. Never publish
them on `0.0.0.0`. Remove the builder with `docker buildx rm sahool-lcache`.

A `docker-container` builder keeps its result in its own store. `docker compose build` exports
the built image into the local image store (the equivalent of buildx `--load`, output
`type=docker`). That costs an export and import of the whole image per build, in time and
disk, which the elapsed time includes. Check with `docker image ls` after the build. The probe
is not loaded at all.

A container on the network reaching `devpi:3141` does not prove that `RUN` steps can. The
helper therefore first runs a throwaway probe build (Dockerfile in a temp directory, not in the
repo) with the same builder. Its `RUN` steps run `apt-get update` through
`http://apt-cacher-ng:3142/deb.debian.org` and `pip download numpy==2.5.3 --no-deps` through
devpi. The helper stops if the probe fails.

### Usage

The v9 build needs the same `.env` as any `docker compose -f docker-compose.v9.yml build`.
The helper fills `TESTED_SHA` and `SAHOOL_BUILD_ID` from `git` when they are unset.

```bash
bash scripts/dev/local_build.sh --probe-only                  # caches up + probe
bash scripts/dev/local_build.sh raster-tiler-service          # probe + build, prints elapsed
bash scripts/dev/local_build.sh --direct raster-tiler-service # fallback / baseline: pypi.org, official apt
```

```powershell
pwsh scripts/dev/local_build.ps1 -ProbeOnly
pwsh scripts/dev/local_build.ps1 raster-tiler-service
pwsh scripts/dev/local_build.ps1 -Direct raster-tiler-service
```

Each build runs with `COMPOSE_PARALLEL_LIMIT=1`. `--direct` (`-Direct`) builds from
`https://pypi.org/simple` and the official apt sources without the caches. That is the
fallback when the caches are down. Without the helper, a plain
`docker compose -f docker-compose.v9.yml build` is unchanged. Stop the caches with
`docker compose -f scripts/dev/compose.local-cache.yml down` (volumes are kept) and wipe them
with `down -v`. `LCACHE_DEVPI_OFFLINE=1` restarts devpi in `--offline-mode`, which serves only
cached files, to test a network outage.

### Measuring

Measure a real wheel download, not the index page (the index page is small and says little
about throughput). For example:

```bash
docker run --rm --network sahool-lcache python:3.12.15-slim-bookworm \
  sh -c 'time pip download numpy==2.5.3 --no-deps -d /tmp/w \
         --index-url http://devpi:3141/root/pypi/+simple/ --trusted-host devpi'
docker run --rm python:3.12.15-slim-bookworm \
  sh -c 'time pip download numpy==2.5.3 --no-deps -d /tmp/w'   # direct pypi.org
```

Compare `--direct`, cold (first cache build) and warm (second build after
`docker buildx prune --builder sahool-lcache -f`, so the layer cache does not hide the
download) elapsed times. Prove
reuse from the caches themselves: `docker compose -f scripts/dev/compose.local-cache.yml logs`
and the size of the `sahool-lcache_devpi-data` and `sahool-lcache_apt-cache` volumes
(`docker system df -v`). Static checks of these files prove nothing about the cache's effect.

## Compile transitive service locks

```bash
scripts/ci/compile_transitive_service_locks.sh
```

The script runs `pip-tools` and writes per-service `requirements.lock` files next to each service `requirements.txt`.

## Override for private mirrors

For an enterprise/private mirror, do not edit repository files. Override at runtime:

```bash
PYPI_MIRROR_URL=https://pypi.example.internal/simple/ \
PIP_TRUSTED_HOST=pypi.example.internal \
scripts/ci/compile_transitive_service_locks.sh
```

Do not embed credentials in mirror URLs. Use CI secrets, `.netrc`, keyring, or package-index credentials managed by the runner.

## Offline limitation

This repo includes direct pins and mirror-aware lock scripts. It does not claim that transitive locks were compiled offline. True transitive locks must be generated in a connected CI runner or with an internal PyPI mirror.
