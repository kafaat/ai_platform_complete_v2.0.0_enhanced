FROM python:3.11-slim-bookworm
WORKDIR /app
# rasterio يحتاج GDAL (نظام)
ARG DEBIAN_MIRROR=
RUN if [ -n "${DEBIAN_MIRROR}" ]; then \
        sed -i \
            -e "s|http://deb.debian.org/debian-security|${DEBIAN_MIRROR%/}/debian-security|g" \
            -e "s|http://deb.debian.org/debian|${DEBIAN_MIRROR%/}/debian|g" \
            /etc/apt/sources.list.d/debian.sources; \
    fi \
    && apt-get update && apt-get install -y --no-install-recommends \
    gdal-bin libgdal-dev && rm -rf /var/lib/apt/lists/*
COPY services/raster-service/requirements.txt /tmp/requirements.txt
# ── PyPI الرسمي افتراضياً؛ يمكن استخدام Alibaba mirror عبر build arg ──
# Alibaba override: --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG PIP_TRUSTED_HOST=
ENV PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_TRUSTED_HOST=${PIP_TRUSTED_HOST}
RUN pip install --no-cache-dir --timeout 300 --retries 10 -r /tmp/requirements.txt

# هويّة المصدر/البناء غير القابلة للتغيير. القيَم تُدفَن في طبقة الصورة وفي إعداد OCI،
# فمتغيّرات وقت التشغيل لا تستطيع تغيير ما يُعيده `/runtime-identity`.
#
# **الموضع متأخّر عمداً، بخلاف الخدمات الثلاث الأخرى.** ARG يتغيّر مع كلّ التزام،
# وكلّ ما بعده يفقد ذاكرة البناء المؤقّتة. في weather/soil/platform الكتلة في الأعلى
# ولا يكلّف ذلك شيئاً يُذكَر؛ هنا فوقها طبقتا GDAL وتثبيت الاعتماديّات — أثقل طبقتين
# في المستودع. ووضعها هنا لا يُضعِف شيئاً: ما يليها (`COPY services/raster-service/`)
# يتغيّر مع كلّ التزام أصلاً، فالإبطال يقع هناك حتماً. والحارس المعماريّ يفحص وجود
# السلاسل لا ترتيبها.
ARG SAHOOL_GIT_SHA
ARG SAHOOL_BUILD_ID
ARG SAHOOL_SOURCE_REPOSITORY=""
ARG SAHOOL_SOURCE_REF=""
# Railway sets RAILWAY_GIT_COMMIT_SHA on GitHub-triggered builds (empty on config-triggered
# ones): a hand-set SAHOOL_GIT_SHA that contradicts it fails the build instead of stamping
# a stale identity. When SAHOOL_GIT_SHA is unset the stamp derives from RAILWAY_GIT_COMMIT_SHA:
# pinning the variable broke every autodeploy after each merge (measured 2026-09-21).
# RAILWAY_DEPLOYMENT_ID arrived empty at build time (measured 2026-09-21, fdb7fee6), so an
# unpinned SAHOOL_BUILD_ID falls back to railway-<built commit[:12]>; all-empty still fails.
ARG RAILWAY_GIT_COMMIT_SHA=""
ARG RAILWAY_DEPLOYMENT_ID=""
LABEL org.opencontainers.image.revision=$SAHOOL_GIT_SHA \
      org.opencontainers.image.source=$SAHOOL_SOURCE_REPOSITORY \
      org.opencontainers.image.ref.name=$SAHOOL_SOURCE_REF \
      io.sahool.build-id=$SAHOOL_BUILD_ID \
      io.sahool.service=raster-service
RUN python -c "import json,re; trig='$RAILWAY_GIT_COMMIT_SHA'; sha='$SAHOOL_GIT_SHA' or trig; bid='$SAHOOL_BUILD_ID' or ('railway-'+'$RAILWAY_DEPLOYMENT_ID' if '$RAILWAY_DEPLOYMENT_ID' else ('railway-'+trig[:12] if trig else '')); assert re.fullmatch(r'[0-9a-f]{40}',sha), 'SAHOOL_GIT_SHA must be full 40-char SHA (set it, or build from a GitHub trigger so RAILWAY_GIT_COMMIT_SHA supplies it)'; assert re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}',bid), 'invalid SAHOOL_BUILD_ID'; assert not trig or trig==sha, 'SAHOOL_GIT_SHA '+sha+' contradicts the commit the platform built '+trig+' - unset the pinned variable or set it to the built commit'; open('/app/.sahool-build-metadata.json','w').write(json.dumps({'service':'raster-service','git_sha':sha,'build_id':bid,'source_repository':'$SAHOOL_SOURCE_REPOSITORY','source_ref':'$SAHOOL_SOURCE_REF'},sort_keys=True))"
RUN chmod 0444 /app/.sahool-build-metadata.json

COPY services/sahool-platform/api/raster_service_client.py /app/services/sahool-platform/api/raster_service_client.py
COPY services/field-management-service/owner_commands/geometry_versions.py /app/services/field-management-service/owner_commands/geometry_versions.py
COPY shared/ /app/shared/
COPY services/raster-service/ /app/
# I2: terrain_source_registry.py يقرأ config/terrain_sources.yml بجوار الوحدة في الصورة.
# The terrain source registry must ship in the image (beside the module at /app/config/).
COPY config/terrain_sources.yml /app/config/terrain_sources.yml
# P1-3: مستخدم غير جذري (محاذاةً لباقي الخدمات الـ17)
RUN useradd -m -u 10001 appuser \
    && mkdir -p /data/rasters \
    && chown -R appuser:appuser /app /data/rasters
USER appuser
EXPOSE 8001
# C2: httpx لا يرفع على 503 — بلا raise_for_status() كان الفحص يخرج بـ0 على ردّ خطأ
# فتُعلَن الحاوية «سليمة». أيّ ردّ غير 2xx (أو مهلة/رفض اتّصال) ⇒ خروج غير صفريّ.
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import httpx; httpx.get('http://localhost:8001/healthz', timeout=4).raise_for_status()"
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8001"]
