# ARCH-01 — router-load policy: what each service does at the next redeploy

Scope: the ten services that register routers through `router_registry.py`. The source
inventory and CI evidence below refer to PR #1706 head
`a674cce0cff0d41e2992ef036b48c7615cb9c1f7`. Source configuration, image builds and container
smoke checks are identified separately. None is a record of a running Railway deployment.

## Policy, as the container reads it

| Container environment | Registry behavior when a router fails to load |
|---|---|
| `SAHOOL_ROUTER_LOAD_POLICY=fail_startup` | registration raises and prevents startup, regardless of `SAHOOL_ENV` |
| `SAHOOL_ROUTER_LOAD_POLICY=not_ready` | registration remains nonfatal, including with `SAHOOL_ENV=production` |
| policy unset or unrecognized, `SAHOOL_ENV` is `production` or `prod` | registration raises and prevents startup |
| policy unset or unrecognized, any other `SAHOOL_ENV` (or none) | registration remains nonfatal |

The explicit recognized policy takes precedence; values are stripped and lowercased. An
unrecognized policy currently falls back to `SAHOOL_ENV` rather than failing configuration
validation. See the [policy helper and failure handling][policy].

Nonfatal registration does not guarantee that the application finishes startup or that its
health routes exist. If the readiness router loaded, its failure check returns 503 and names
the failed modules. If that router itself failed, `/readyz` may be absent instead. For example,
auth defines both `/healthz` and `/readyz` in the required [`ops` router][auth-health]. Other
startup failures remain independent of this policy.

## Per service (Compose)

[Compose][compose] now sets `SAHOOL_ROUTER_LOAD_POLICY: ${SAHOOL_ROUTER_LOAD_POLICY:-fail_startup}`
on all ten. Before this change six of them (marked *) received neither variable, so the
refusal did not apply to them under Compose.

This explicit default also applies when Compose supplies `SAHOOL_ENV=development`; that
environment does not override `fail_startup`. The [Compose wiring test][compose-test] reads
the configuration and declares its static scope.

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

The required names are `REQUIRED_ROUTER_MODULES` in each service's `router_registry.py`:
62 declared names match 62 router files. This is a source inventory, not a loaded-router
inventory. It does not show that an image copies each file or can resolve its imports.

Compose passes environment variables when creating its containers; those values are not
embedded in the Dockerfiles and do not establish Railway's service variables. A Railway
service must be checked against its own effective policy and `SAHOOL_ENV`. In particular,
explicit `not_ready` still wins over `production` or `prod` there.

## What is witnessed, and what is not

- **Earlier local report:** the implementer reported building and smoke-testing Vegetation,
  including the deliberately missing `weekly_insights.py` image. That historical local claim
  is separate from the CI evidence below; this documentation review did not rerun it.
- **CI image builds:** [run 46482947880, attempt 1][ci-run] is a `pull_request` run for PR head
  `a674cce0`. Its build job uses the default checkout, so it built GitHub's merge commit
  (`refs/pull/1706/merge`) and stamped the images with that merge SHA (`github.sha`), not with
  `a674cce0`. The PR's base `435be0f6` is an ancestor of `a674cce0`, so the merge commit carries
  the same tree as the head; the image tag still names the merge commit. The run completed
  ten build jobs and its aggregate verdict successfully. Six built services are in the table
  above: auth, guardrails, raster, soil, TTS and Vegetation. The other four builds are
  field-management, platform, migrate and frontend. There is no build job for actuator,
  ERP bridge, supervisor or video in this run. Ten successful builds therefore do not cover
  all ten ARCH-01 services.
- **CI container smoke:** the [Vegetation job][vegetation-job] reports success for the intact
  container acceptance step and the missing-weekly mutation step. The workflow schedules
  these runtime checks [only for Vegetation][runtime-steps]. The mutation deliberately removes
  a COPY that is present in the actual Dockerfile; it checks refused startup, then explicit
  `not_ready`. It is not evidence that the actual image is missing that file.
- **Synthetic policy tests:** `tests_v9/test_router_import_failure_readiness.py` constructs
  temporary router packages. Those checks cover registration behavior, not imports inside
  the ten production images. The Compose test also does not start containers.
- **Still unmeasured here:** complete required-router imports and startup for the other nine
  ARCH-01 services under their deployment configuration; the environment, image identity and
  routing behavior of any Railway service or other live deployment. A successful image build
  alone does not establish those runtime properties.

## Before a redeploy

For each service record the image digest and source commit, the effective policy and
`SAHOOL_ENV`, the registered and failed routers, and the startup and readiness results.
Registered names come from startup registration logs or an identified runtime inventory.
The readiness responses expose failures when their route is available; they do not provide
a complete list of loaded routers. Under refused startup, use the startup failure log.

A service whose image misses a required router will not start under `fail_startup`. The
previous release keeps serving only where the deployment platform waits for the replacement
to become healthy. Verify that behavior and readiness-based traffic exclusion on the actual
deployment before using `not_ready` as an operational override.

[policy]: https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/blob/a674cce0cff0d41e2992ef036b48c7615cb9c1f7/services/auth/router_registry.py#L39-L122
[auth-health]: https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/blob/a674cce0cff0d41e2992ef036b48c7615cb9c1f7/services/auth/routers/ops.py#L26-L40
[compose]: https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/blob/a674cce0cff0d41e2992ef036b48c7615cb9c1f7/docker-compose.v9.yml
[compose-test]: https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/blob/a674cce0cff0d41e2992ef036b48c7615cb9c1f7/tests_v9/test_router_load_policy_compose_wiring.py#L1-L50
[ci-run]: https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/actions/runs/46482947880
[vegetation-job]: https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/actions/runs/46482947880/job/142075967852
[runtime-steps]: https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/blob/a674cce0cff0d41e2992ef036b48c7615cb9c1f7/.github/workflows/railway-dockerfile-pr-build.yml#L125-L153
