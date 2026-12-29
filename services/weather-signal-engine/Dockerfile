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
COPY shared/__init__.py /app/shared/__init__.py
COPY shared/startup_retry.py /app/shared/startup_retry.py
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
RUN python -c 'import json,os,re; e=os.environ; sha=e["SAHOOL_GIT_SHA"]; bid=e["SAHOOL_BUILD_ID"]; valid=re.fullmatch("[0-9a-f]{40}",sha) and re.fullmatch("[A-Za-z0-9][A-Za-z0-9._:-]{0,127}",bid); valid or exit("invalid build identity"); json.dump(dict(service="weather-signal-engine", git_sha=sha, build_id=bid, source_repository=e.get("SAHOOL_SOURCE_REPOSITORY",""), source_ref=e.get("SAHOOL_SOURCE_REF","")), open("/app/.sahool-build-metadata.json","w"), sort_keys=True)' \
    && chmod 0444 /app/.sahool-build-metadata.json
USER sahool
CMD ["python", "main.py"]
