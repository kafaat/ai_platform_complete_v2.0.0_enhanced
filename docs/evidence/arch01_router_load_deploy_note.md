# ARCH-01 — router-load policy: what each service does at the next redeploy

Scope: the ten services that register routers through `router_registry.py`. Everything
below is read from the source tree and `docker-compose.v9.yml` on the PR #1706 branch. It is
not a record of any running deployment.

## Policy, as the container reads it

| Container environment | A required router fails to load |
|---|---|
| `SAHOOL_ROUTER_LOAD_POLICY=fail_startup` | the process refuses to start |
| `SAHOOL_ROUTER_LOAD_POLICY=not_ready` | the process starts; `/readyz` answers 503 and names the router |
| policy unset, `SAHOOL_ENV` is `production` or `prod` | the process refuses to start |
| policy unset, any other `SAHOOL_ENV` (or none) | the process starts; `/readyz` answers 503 |

## Per service (Compose)

`docker-compose.v9.yml` now sets `SAHOOL_ROUTER_LOAD_POLICY: ${SAHOOL_ROUTER_LOAD_POLICY:-fail_startup}`
on all ten. Before this change six of them (marked *) received neither variable, so the
refusal did not apply to them under Compose.

| Service directory | Compose service | Required routers | Router files in the tree | Required without a file |
|---|---|---|---|---|
| actuator-service * | sahool-actuator-service | 3 | 3 | none |
| auth | sahool-auth | 10 | 10 | none |
| guardrails-engine * | sahool-guardrails-engine | 2 | 2 | none |
| odoo-bridge * | sahool-erp-bridge | 4 | 4 | none |
| raster-service | sahool-raster-service | 17 | 17 | none |
| soil-service * | sahool-soil-service | 12 | 12 | none |
| supervisor-agent | sahool-supervisor-agent | 2 | 2 | none |
| tts-service | sahool-tts-service | 2 | 2 | none |
| vegetation-analysis-service * | sahool-vegetation-analysis | 8 | 8 | none |
| video-processor * | sahool-video-processor | 2 | 2 | none |

The required names are `REQUIRED_ROUTER_MODULES` in each service's `router_registry.py`.

## What is witnessed, and what is not

- Witnessed locally: the vegetation-analysis image built from this branch starts and passes
  its smoke; the same image with `weekly_insights.py` removed refuses to start under
  `SAHOOL_ENV=production`, and under `not_ready` stays up with `/readyz` 503
  (`scripts/ci/vegetation_smoke.py`).
- Witnessed by unit tests with synthetic router packages only: the registration policy of all
  ten services (`tests_v9/test_router_import_failure_readiness.py`).
- Not witnessed: that the images of the other nine services import every required router.
  A file being present in the tree does not prove the image copies it or that its imports
  resolve inside the image. The vegetation defect that motivated the smoke was exactly a file
  present in the tree and absent from the image.
- Not inspected: the environment of any Railway service or other live deployment. A deployed
  service refuses to start only if its own environment carries the policy or
  `SAHOOL_ENV=production`.

## Before a redeploy

For each service record: image digest or commit, the effective policy, the routers
registered and failed (`/readyz` lists them), and the start and readiness result. A service
whose image misses a required router will not start under `fail_startup`; the previous
release keeps serving only where the platform waits for the new one to become healthy.
