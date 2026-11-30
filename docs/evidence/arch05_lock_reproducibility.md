# ARCH-05 — lock reproducibility witness (local, 2026-11-30)

Scope: `services/auth/requirements.lock` and `services/sahool-platform/api/requirements.lock`,
compiled and installed inside `python:3.11-slim-bookworm` (the base of both images) from
`https://pypi.org/simple`. Local measurement on one machine; not a registry or CI attestation.

| Check | auth | platform |
|---|---|---|
| Two clean `pip install --require-hashes -r requirements.lock` in fresh containers: sha256 of the sorted `pip freeze` (first 16 hex) | `a47bcb0c91eddf48` both times | `877605cc8ac5b69a` both times |
| Installed distributions | 52 | 65 |
| `pip check` | No broken requirements found | No broken requirements found |
| `pip-audit -r requirements.lock --require-hashes` | No known vulnerabilities found | No known vulnerabilities found |

Limits:

- The other service images still install `requirements.txt`; only these two were in the
  audit finding and only these two were changed.
- `transitive-lock-certification.yml` compiles locks on Python 3.12 as CI artifacts. The
  committed locks target 3.11 and are a separate thing; that workflow was not changed.
- Wheels are selected per platform at install time. The hashes cover every published file of
  each pinned version, so the same lock installs on amd64 and arm64, but only amd64 was run.
- Base image, apt packages and build tools are not pinned by this change.
