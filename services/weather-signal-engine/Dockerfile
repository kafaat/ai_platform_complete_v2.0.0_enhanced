FROM python:3.11-slim-bookworm
WORKDIR /app
COPY services/weather-signal-engine/requirements.txt /tmp/req.txt
# ── PyPI الرسمي افتراضياً؛ يمكن استخدام Alibaba mirror عبر build arg ──
# Alibaba override: --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG PIP_TRUSTED_HOST=
ENV PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_TRUSTED_HOST=${PIP_TRUSTED_HOST}
# Optional organization trust bundle is visible only to this BuildKit step.
RUN --mount=type=secret,id=pip_ca \
    if [ -s /run/secrets/pip_ca ]; then export PIP_CERT=/run/secrets/pip_ca; fi; \
    pip install --timeout 300 --retries 4 --no-cache-dir -r /tmp/req.txt
# نواة التراكب النقيّة المشترَكة (تُختبَر في وظيفة Platform Unit Tests).
COPY services/sahool-platform/core/thresholds.py /app/core/thresholds.py
COPY services/sahool-platform/core/weather_overlay.py /app/core/weather_overlay.py
COPY services/sahool-platform/core/weather_signals.py /app/core/weather_signals.py
COPY services/sahool-platform/core/weather_overlay_pipeline.py /app/core/weather_overlay_pipeline.py
RUN touch /app/core/__init__.py
# إعادة محاولة الاتّصال الأوّل عند الإقلاع (RESTART-POLICY-BYPASSES-DEPENDS-ON-HEALTH-01):
# وحدةٌ مكتبيّة قياسيّة فقط، فتُنسَخ وحدها لا shared/ كلّها.
COPY services/weather-service/overlay_archive.py /app/services/weather-service/overlay_archive.py
COPY services/weather-service/owner_commands/weather_signals.py /app/services/weather-service/owner_commands/weather_signals.py
COPY shared/__init__.py /app/shared/__init__.py
COPY shared/weather_frame_timing.py /app/shared/weather_frame_timing.py
COPY shared/spray_window.py /app/shared/spray_window.py
COPY shared/owner_calls.py /app/shared/owner_calls.py
COPY shared/process_secrets.py /app/shared/process_secrets.py
COPY shared/startup_retry.py /app/shared/startup_retry.py
# thresholds.py imports the shared salinity constant (ADR-0062).
COPY shared/contracts/soil/salinity_evidence.py /app/shared/contracts/soil/salinity_evidence.py
COPY services/weather-signal-engine/src/ /app/
COPY services/weather-signal-engine/worker_health_probe.py /app/worker_health_probe.py
# مستخدم غير جذري (SEC-2 — محاذاةً لباقي الخدمات)
RUN useradd -m sahool && chown -R sahool:sahool /app
# Pin the scheduler to the same release as the producer. Read build arguments
# from the environment so quotes cannot alter the Python program.
ARG SAHOOL_GIT_SHA
ARG SAHOOL_BUILD_ID
ARG SAHOOL_SOURCE_REPOSITORY=""
ARG SAHOOL_SOURCE_REF=""
LABEL org.opencontainers.image.revision=$SAHOOL_GIT_SHA \
      org.opencontainers.image.source=$SAHOOL_SOURCE_REPOSITORY \
      org.opencontainers.image.ref.name=$SAHOOL_SOURCE_REF \
      io.sahool.build-id=$SAHOOL_BUILD_ID \
      io.sahool.service=weather-signal-engine
ARG RAILWAY_GIT_COMMIT_SHA=
ARG RAILWAY_DEPLOYMENT_ID=
RUN SAHOOL_GIT_SHA="${SAHOOL_GIT_SHA}" SAHOOL_BUILD_ID="${SAHOOL_BUILD_ID}" SAHOOL_SOURCE_REPOSITORY="${SAHOOL_SOURCE_REPOSITORY}" SAHOOL_SOURCE_REF="${SAHOOL_SOURCE_REF}" RAILWAY_GIT_COMMIT_SHA="${RAILWAY_GIT_COMMIT_SHA}" RAILWAY_DEPLOYMENT_ID="${RAILWAY_DEPLOYMENT_ID}" python - <<'PYID'
import json, os, re
from pathlib import Path
trig = os.environ.get("RAILWAY_GIT_COMMIT_SHA", "")
sha = os.environ.get("SAHOOL_GIT_SHA") or trig
deployment = os.environ.get("RAILWAY_DEPLOYMENT_ID", "")
build_id = os.environ.get("SAHOOL_BUILD_ID") or (
    f"railway-{deployment}" if deployment else (f"railway-{trig[:12]}" if trig else "")
)
if not re.fullmatch(r"[0-9a-f]{40}", sha):
    raise SystemExit("SAHOOL_GIT_SHA must be 40 lowercase hex characters (set it, or build from a GitHub trigger so RAILWAY_GIT_COMMIT_SHA supplies it)")
if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", build_id):
    raise SystemExit("SAHOOL_BUILD_ID has invalid format")
if trig and trig != sha:
    raise SystemExit(f"SAHOOL_GIT_SHA {sha} contradicts the commit the platform built {trig} - unset the pinned variable or set it to the built commit")
Path("/app/.sahool-build-metadata.json").write_text(json.dumps({
    "service": 'weather-signal-engine',
    "git_sha": sha,
    "build_id": build_id,
    "source_repository": os.environ.get("SAHOOL_SOURCE_REPOSITORY", ""),
    "source_ref": os.environ.get("SAHOOL_SOURCE_REF", ""),
}, sort_keys=True) + "\n", encoding="utf-8")
PYID
RUN chmod 0444 /app/.sahool-build-metadata.json
USER sahool
CMD ["python", "main.py"]
