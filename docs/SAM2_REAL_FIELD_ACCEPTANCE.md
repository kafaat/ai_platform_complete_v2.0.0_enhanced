# SAM 2 first: runtime and real-field acceptance

Decision recorded: 1 December 2026 (Asia/Aden).
Source inspected: `544bc134f964dbbbd13ceb05d6e13def89eaddc8` in
`kafaat/ai_platform_complete_v2.0.0_enhanced`.

**SAM 2 remains the default.** Establish working CUDA inference, record a real-field
baseline, then evaluate an explicitly pinned SAM 3 candidate separately. A switch
requires the paired results and a separate owner decision. This document contains
proposed experiment criteria, not measured field performance or a production approval.

## 1. Evidence available and execution blockers

The current service builds prompts in `services/sam2-inference/sam2_runtime.py` and
serves `POST /v1/predict` in `services/sam2-inference/main.py`. The base point/polygon
prompt can be replaced by a single connected vegetation component when ExG is enabled.
The service returns one field polygon and reports checkpoint identity in metadata.

The checked configuration is:

| Item | Inspected value |
| --- | --- |
| Upstream SAM 2 source | `2b90b9f5ceec907a1c18123530e92e794ad901a4` |
| Default base image | `pytorch/pytorch:2.7.0-cuda12.8-cudnn9-runtime` |
| Checkpoint | July 2024 `sam2_hiera_large.pt`, **not** SAM 2.1 |
| Configuration | `sam2_hiera_l.yaml` |
| Checkpoint bytes | `897952466` |
| Expected SHA-256 | `7442e4e9b732a508f80e141e7c2913437a3610ee0c77381a66658c3a445df87b` |
| Weight provisioner | `scripts/ops/provision_sam2_checkpoint.py` |
| Model readiness gate | `scripts/e2e/sam2_live_gpu_gate.py` |
| Public platform gate | `scripts/e2e/segmentation_platform_live_gate.py` |

The image is specified by a tag; record its resolved digest and the final built image
ID for the actual experiment. The code pin and checkpoint hash alone do not identify
every transitive dependency in the container.

The workspace inspected on 1 December has no Docker command, NVIDIA device nodes,
Torch installation, or SAM 2 installation. Railway inventory found no SAM 2 service
in the integration, agricultural AI lab, staging, or E3 acceptance environments.
The agricultural AI lab's `agri-model-runner` has no source or deployment. This does
not establish that an external GPU machine is absent; it establishes that none was
available through the inspected connections.

When this packet was prepared, no failing SAM 2 build log had been recovered. The owner
later supplied it (1 December 2026): `apt-get update` in the sam2-inference build was
refused by `archive.ubuntu.com:80` and `security.ubuntu.com:80`, and the log showed
`if [ -n "" ]`, i.e. no mirror reached the build. PR #1720 (merged as `614cc75`) makes
Compose (`.env`) and `docker-bake.gpu.hcl` (shell environment) forward `DEBIAN_MIRROR`;
the `--set` form below also works. The build has not been reproduced in this workspace
(no GPU or Docker daemon).

**Execution inputs still required:** the existing GPU host/session or reachable test
deployment, its failing build log if it still fails, and authorized real-field image
assets with independent reference boundaries. Example bounding boxes in the older
deployment guide and synthetic unit-test fixtures are not a benchmark dataset.

## 2. Run SAM 2 using the existing build and provisioning paths

Run the following on the GPU host from the repository root. Preserve any existing
working copy and use an isolated checkout of the intended source revision. Apply
the accompanying readiness/documentation patch before using the stricter gate.
Use the established Compose project name and the host's valid runtime environment.
The shell does not read `.env`: if the project name or `SAM2_INFERENCE_HOST_PORT` is set
only there, export the same values first, or the
`-p` default below looks for images under `sahool-*` and the readiness probe falls back
to port 8080 while Compose publishes another. Do not source the whole `.env`: some
values (for example `METNO_USER_AGENT`) are not shell-quoted. Read just the two keys, taking
the last definition and removing the quotes or inline comment Compose would remove:

```bash
for key in COMPOSE_PROJECT_NAME SAM2_INFERENCE_HOST_PORT; do
  value="$(sed -n "s/^${key}=//p" .env | tail -n 1)"
  case "$value" in
    \"*\") value="${value#\"}"; value="${value%\"}" ;;
    \'*\') value="${value#\'}"; value="${value%\'}" ;;
    *) value="${value%% #*}" ;;
  esac
  [ -n "$value" ] && export "$key=$value"
done
```

```bash
set -euo pipefail
export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-sahool}"
: "${SAM2_UBUNTU_MIRROR:?Set the reachable approved Ubuntu mirror origin, without /ubuntu}"
RUN_DIR="$(mktemp -d "${TMPDIR:-/tmp}/sahool-sam2-acceptance.XXXXXXXX")"
export RUN_DIR
git rev-parse HEAD > "$RUN_DIR/source-commit.txt"
git diff --binary HEAD > "$RUN_DIR/source-changes.patch"
nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv \
  > "$RUN_DIR/gpu.csv"

export TESTED_SHA="$(git rev-parse HEAD)"
export SAHOOL_BUILD_ID="local-$TESTED_SHA"
docker buildx bake -f docker-bake.gpu.hcl --progress=plain \
  --set "sahool-sam2-inference.args.DEBIAN_MIRROR=${SAM2_UBUNTU_MIRROR}" \
  --set "sahool-sam2-inference.args.PIP_INDEX_URL=https://pypi.org/simple" \
  sahool-sam2-inference 2>&1 | tee "$RUN_DIR/build.log"

python scripts/ops/provision_sam2_checkpoint.py --output-dir sam2-models \
  > "$RUN_DIR/checkpoint-provision.json"
python scripts/ops/provision_sam2_checkpoint.py --output-dir sam2-models --check \
  > "$RUN_DIR/checkpoint-recheck.json"

export SAM2_CHECKPOINT=/models/sam2_hiera_large.pt
export SAM2_MODEL_CFG=sam2_hiera_l.yaml
export SAM2_CHECKPOINT_SHA256=7442e4e9b732a508f80e141e7c2913437a3610ee0c77381a66658c3a445df87b

# Requires the existing v9 runtime variables and an already-built field-segmentation image.
docker compose -p "$COMPOSE_PROJECT_NAME" \
  -f docker-compose.v9.yml -f docker-compose.v9.gpu.yml --profile gpu \
  up -d --no-build sahool-sam2-inference sahool-field-segmentation

export SAM2_BASE_URL="http://127.0.0.1:${SAM2_INFERENCE_HOST_PORT:-8080}"
python scripts/e2e/sam2_live_gpu_gate.py | tee "$RUN_DIR/readiness.log"

docker image inspect "${COMPOSE_PROJECT_NAME}-sahool-sam2-inference" \
  --format '{{.Id}}' > "$RUN_DIR/built-image-id.txt"
```

The build is possible without a GPU; running this service is not. Buildx avoids
Compose interpolating unrelated runtime secrets during the build. Do not populate
missing runtime variables with dummy secrets. Preserve package signature and TLS
verification. A mirror fixes only the package source it replaces: base-image,
PyPI, GitHub, model-weight, STAC, and COG downloads are separate connections.

`DEBIAN_MIRROR` currently rewrites the conventional Ubuntu entries in
`/etc/apt/sources.list`. If the chosen base image uses a different source layout,
inspect the actual failing build and source files before changing the Dockerfile.
Changing the model is not a remedy for a failing operating-system package download.

The model loads on process startup. If weights are mounted after startup, restart
the inference container and repeat readiness. Treat an initial 503 as a diagnostic,
not a reason to weaken the gate. Health alone reports process liveness.

## 3. Prove one real request, then the platform path

Select 5–10 authorized real fields for the pilot. Cover a clear isolated field,
adjacent green fields, an irregular field, a narrow/small field, and a field with
sparse vegetation. Add separate invalid/unavailable-image requests to check error
handling; do not score them as correctly segmented fields.

For every positive case, prepare a JSON request using the current internal contract:
`mode`, `field_bbox`, an explicit allowed HTTPS COG `image_ref`, the applicable
`user_polygon` click/polygon, and explicit `preprocessing` and fallback settings.
The service defaults to `preprocessing=none`; do not assume ExG was applied.

Use an existing service token through the process environment or secret mechanism.
Do not include it in commands captured to receipts, result JSON, or logs. Send the
request to `/v1/predict`, save the response and HTTP status, and verify:

- HTTP 200 on the expected positive cases; valid, nonempty GeoJSON geometry.
- `metadata.source` and `metadata.model` are `sam2` and `artifact_digest` matches
  the independently pinned expected checkpoint.
- Actual CUDA model loading and request execution appear in runtime evidence.
- Output overlays refer to the same georeferenced image window as the prompt.
- Negative cases return a clear error without invented geometry.

No live inference test was performed during preparation of this packet. The gate's
`PASS (readiness only)` is deliberately not a field-inference acceptance result.

Then use the public platform gate with a real user JWT and the chosen field. The
platform proxies `POST v1/segment` only for a user with `FIELD_CREATE`
(`services/sahool-platform/api/routers/service_proxy.py`); a viewer's JWT gets 403
before the request reaches SAM 2.

```bash
: "${SAHOOL_BASE_URL:?Set the existing platform URL}"
: "${SAHOOL_JWT:?Supply a valid user JWT through the local secret mechanism}"
: "${SEGMENTATION_BBOX:?Set the selected real field bounding box}"
export SAHOOL_BASE_URL SAHOOL_JWT SEGMENTATION_BBOX
SEGMENTATION_REQUIRE_MODEL=true SEGMENTATION_MODE=auto \
  python scripts/e2e/segmentation_platform_live_gate.py
SEGMENTATION_REQUIRE_MODEL=true SEGMENTATION_MODE=hybrid \
  python scripts/e2e/segmentation_platform_live_gate.py
```

The platform gate checks integration and can query the latest imagery. It does not
freeze the image bytes and is therefore not the paired-model benchmark. `manual`
mode does not prove SAM 2 inference. Save logs privately: results contain field
locations. Keep actual credentials out of evidence bundles.

## 4. Frozen real-field comparison

Prepare 50 independent real fields: 10 for calibration and 40 held out. This is a
starting sample, not a statistical guarantee. Group repeated dates, neighboring
tiles, and fields from the same acquisition/farm where appropriate; keep each group
on one side of the split. Report uncertainty at the independent group level.

Before seeing held-out outputs, record the target: the intended management-field
boundary, the visible crop footprint, or another explicitly defined boundary.
Do not substitute a vegetation outline for a whole-field boundary. Independent
reviewers label the selected target without seeing either model's predictions.
Review ambiguous edges, record label uncertainty and image date, and do not infer
survey/cadastral precision from coarse satellite imagery.

| Input/evidence item | Required contents |
| --- | --- |
| Case identity | Anonymous field ID, acquisition group, calibration/test split, challenge stratum |
| Imagery | Acquisition date, source/permission, immutable asset identity, SHA-256 of archived bytes |
| Spatial mapping | CRS, affine transform, crop window, native and resampled GSD, valid-data/cloud masks |
| Prompts | Actual point/label arrays and box, generating rule, image dimensions; no ground-truth-derived box |
| Preprocessing | RGB band order/scaling, ExG and fallback choice, resize, exact preprocessed input hash |
| Reference | Independently reviewed geometry/mask, uncertainty/ignore regions, label revision |
| Prediction | Raw mask and final service polygon, checkpoint/code/image identities, failure/abstention status |
| Performance | Cold start, image fetch/decode, image encoding, prompt decoding, end-to-end wall time, memory |

Use the same image bytes, pixel-coordinate prompts, maximum image size, mask-choice
policy, and polygon cleanup in both arms. Never pick the best returned mask using
ground truth. SAM 3 must use its single-object **visual prompting** path for this
comparison. A box used as a concept exemplar and a text prompt such as "all fields"
perform a different task and belong in a separate experiment.

The current HTTP service does not export raw masks or the final pixel prompt arrays.
A comparison runner must capture those at the predictor boundary in an isolated
experiment. This packet does not contain a completed SAM 3 adapter or imply that
this capture already exists. Keep the product default and deployment route on SAM 2.

Run models sequentially on the same GPU in isolated processes, with the same precision
where supported. Record any unavoidable precision differences. Separate cold start
from warmed latency, fix warm-up and repetition counts before the held-out run, and
report p50/p95. Synchronize CUDA when timing GPU stages. The current service's
`metadata.inference_ms` includes imagery and postprocessing; it is not pure model time.
Measure GPU allocated/reserved memory and whole-process/device peak usage. Report
concurrency-one results and any separately measured intended-concurrency results.

## 5. Metrics and proposed decision rule

Measure both raw masks and service polygons. Use mask IoU, boundary F1 at declared
one- and two-resampled-pixel tolerances (report metres too), and relative area error
in a suitable projected CRS or geodesically. Also count adjacent-field merges,
splits, invalid/empty outputs, no-data leakage, timeouts, and abstentions. Report all
attempted fields; score failed positive cases explicitly rather than dropping them.

The following are proposed engineering thresholds to freeze before the held-out run;
they are neither Meta's published acceptance criteria nor existing SAHOOL SLOs:

| Decision measure | Proposed requirement for changing the default |
| --- | --- |
| Paired quality gain | Mean IoU improvement at least 0.02 absolute; lower bound of a paired/grouped 95% confidence interval above zero |
| Boundary preservation | Mean boundary F1 not worse by more than 0.01; inspect both reported spatial tolerances |
| Difficult fields | No declared stratum loses more than 0.02 mean IoU; insufficient stratum evidence is inconclusive |
| Failure behavior | No observed increase in adjacent-field merges, invalid geometry, or timeouts; report counts and uncertainty |
| Latency | Warm end-to-end p95 at most 1.25 times SAM 2 and within the product's separately specified latency SLO |
| Memory | Measured peak leaves at least 20% device-memory headroom under the tested intended concurrency |
| Operational readiness | Access and license terms reviewed, pinned artifacts, service compatibility and rollback verified |

A small pilot can prove operation, not model superiority. An inconclusive comparison
keeps SAM 2 as default. The point estimate alone is insufficient. Real-world boundary
quality still requires an explicit absolute product tolerance; neither model becomes
production-approved merely by winning the relative comparison.

## 6. Primary-source checks on SAM 3

Official sources confirm that SAM 3 supports points/boxes as well as concepts, and
its visual tracker is described as improving general performance. That is not
field-specific evidence for SAHOOL. The README reports 848 million parameters;
the official file listing shows a roughly 3.45 GB checkpoint. Checkpoint size is
not a VRAM requirement. The reviewed prerequisites do not specify a universal
16 GB minimum. Weight access is gated; manual review timing was not established.

The SAM License dated 19 November 2025 permits use, modification, and redistribution
subject to its terms, without a research-only condition. Redistribution carries the
agreement; legal/trade-control conditions and other clauses require review for the
intended deployment. Apache 2.0 also requires providing its license on redistribution,
so that obligation alone is not the distinguishing change. No SAM 3 access terms were
accepted and no gated weights were downloaded during this work.

The current upstream also advertises SAM 3.1. Pin the intended SAM 3 checkpoint,
code revision, configuration, and license text; do not silently substitute versions.

Sources, reviewed 1 December 2026:

1. [SAM 2 code and licensing statement](https://github.com/facebookresearch/sam2).
2. [SAM 2 Apache license](https://raw.githubusercontent.com/facebookresearch/sam2/main/LICENSE).
3. [SAM 3 official README](https://raw.githubusercontent.com/facebookresearch/sam3/main/README.md).
4. [Official SAM 3 model card and visual prompting examples](https://huggingface.co/facebook/sam3).
5. [SAM 3 checkpoint listing and access gate](https://huggingface.co/facebook/sam3/tree/main).
6. [SAM License](https://raw.githubusercontent.com/facebookresearch/sam3/main/LICENSE).
7. [Inspected SAHOOL source](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/tree/544bc134f964dbbbd13ceb05d6e13def89eaddc8).
8. [SAM 2 checkpoint provenance recorded in SAHOOL](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/blob/544bc134f964dbbbd13ceb05d6e13def89eaddc8/certification/evidence/chatgpt_w5_20261017/sam2/README.md).

## 7. Handoff receipt and status

Capture source revision plus the applied patch, final container image ID, upstream
model revision, independently pinned checkpoint hash and size, resolved package
versions, GPU/driver/CUDA details, real input manifests/hashes, readiness response,
raw outputs/overlays, performance records, and failure counts. Retain the original
build failure and successful build log if the mirror resolves it. Keep raw field
data and service secrets private; share only the authorized evidence subset.

| Stage | Status at packet preparation |
| --- | --- |
| Source/configuration review | Completed on the stated revision |
| False-PASS readiness reproduction | Reproduced with controlled HTTP responses, not a real model |
| Readiness/doc correction | Local patch prepared; see accompanying verification receipt |
| SAM 2 container build | Not run in this workspace |
| SAM 2 CUDA inference on real fields | Not run; GPU host and real cases required |
| SAM 3 adapter/weights/model experiment | Not run |
| Product model switch | Not performed; SAM 2 retained |
