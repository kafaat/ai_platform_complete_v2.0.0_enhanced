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
