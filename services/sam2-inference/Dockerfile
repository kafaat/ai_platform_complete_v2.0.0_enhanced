# SAHOOL sam2-inference — صورة CUDA لاستدلال SAM2 على GPU (RTX 4090/5090).
#
# صدق: هذه الصورة تتطلّب NVIDIA Container Toolkit + GPU على المضيف. القاعدة تحمل
# torch بنسخة CUDA حديثة جاهزة (افتراضي CUDA 12.8 لـRTX 50/Blackwell) (لا حاجة لتثبيت torch من PyPI). تُبنى وتُختبَر على
# عتاد المستخدم — لا يمكن بناؤها/تشغيلها بلا GPU في بيئة المراجعة.
ARG PYTORCH_CUDA_IMAGE=pytorch/pytorch:2.7.0-cuda12.8-cudnn9-runtime
FROM ${PYTORCH_CUDA_IMAGE}

WORKDIR /app

# تبعيّات نظام لـrasterio/GDAL + git (لتثبيت sam2 من المصدر) + بناء امتدادات SAM2.
ARG DEBIAN_MIRROR=
RUN if [ -n "${DEBIAN_MIRROR}" ]; then \
        sed -i \
            -e "s|http://archive.ubuntu.com/ubuntu|${DEBIAN_MIRROR%/}/ubuntu|g" \
            -e "s|http://security.ubuntu.com/ubuntu|${DEBIAN_MIRROR%/}/ubuntu|g" \
            /etc/apt/sources.list; \
    fi \
    && apt-get update && apt-get install -y --no-install-recommends \
        gdal-bin \
        libgdal-dev \
        git \
        build-essential \
    && rm -rf /var/lib/apt/lists/*

# ── PyPI الرسمي افتراضياً؛ يمكن استخدام Alibaba mirror عبر build arg ──
# Alibaba override: --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG PIP_TRUSTED_HOST=
ENV PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_TRUSTED_HOST=${PIP_TRUSTED_HOST}

# تبعيّات بايثون الخفيفة + الجغرافيا (torch موجود في القاعدة — لا يُعاد تثبيته).
COPY services/sam2-inference/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --timeout 300 --retries 10 -r /tmp/requirements.txt

# تثبيت SAM2 من المستودع الرسميّ (غير منشور على PyPI باسم مستقرّ).
# مثبَّت على SHA التزامٍ كامل (لا فرع) للقابليّة للتكرار؛ ينبّه إلى تقادمه
# `.github/workflows/sam2-ref-freshness.yml` (أسبوعيّ، غير حاجب). حدّثه وتحقّق من التوافق.
#
# ⚠️ أداء البناء (درس حقليّ): بلا الرايتين أدناه علِق التثبيت 20+ دقيقة عند
#   «Installing build dependencies: still running…»:
#   • --no-build-isolation: يُعيد استخدام torch الموجود في صورة القاعدة بدل إنشاء
#     بيئة بناء معزولة تُعيد تنزيل torch/CUDA الضخمة من الصفر. (torch/setuptools
#     حاضران في pytorch/pytorch الأساس.)
#   • SAM2_BUILD_CUDA=0: يتخطّى تصريف امتداد CUDA الاختياريّ (connected-components
#     postprocessing) بـnvcc — يُستخدَم بديل PyTorch النقيّ (أبطأ قليلاً لتلك العمليّة
#     فقط، لا يؤثّر على دقّة القناع). فعّله لاحقاً (=1) إن أردت النواة الأسرع.
# SAM2_REF: pinned to facebookresearch/sam2 main HEAD as of 2026-09-30 (override: --build-arg SAM2_REF=<sha>).
ARG SAM2_REF=2b90b9f5ceec907a1c18123530e92e794ad901a4
ENV SAM2_BUILD_CUDA=0
# ضمان توفّر خلفيّة البناء لـ--no-build-isolation (setuptools/wheel/torch حاضرة عادةً
# في صورة pytorch الأساس؛ نثبّتها صراحةً كتأمين ضدّ صورة قاعدة نحيلة).
RUN pip install --timeout 300 --retries 10 --no-cache-dir --upgrade "setuptools>=61.0" wheel \
    && git init /tmp/sam2 \
    && git -C /tmp/sam2 remote add origin https://github.com/facebookresearch/sam2.git \
    && for attempt in 1 2 3 4 5; do \
        git -c http.version=HTTP/1.1 -C /tmp/sam2 fetch --depth 1 origin "${SAM2_REF}" && break; \
        if [ "${attempt}" -eq 5 ]; then exit 1; fi; \
        sleep "$((attempt * 5))"; \
    done \
    && git -C /tmp/sam2 checkout --detach FETCH_HEAD \
    && test "$(git -C /tmp/sam2 rev-parse HEAD)" = "${SAM2_REF}" \
    && pip install --timeout 300 --retries 10 --no-cache-dir --no-build-isolation /tmp/sam2 \
    && rm -rf /tmp/sam2

# الأوّليّات الأمنيّة المشتركة (stdlib-only) — مقارِنُ توكن الخدمة ثابتُ الزمن بتعريفٍ
# واحد. غيابُه يُفشِل الاستيراد عند الإقلاع، وذاك المقصود (لا بديلَ صامت).
COPY shared/ /app/shared/
COPY services/sam2-inference/ /app/

# مهلات GDAL الشبكيّة لقراءة COG عبر /vsicurl/: بلاها يعلّق مصدرٌ بطيء عاملَ الاستدلال
# الوحيد بلا حدّ. sam2_runtime يضبط القيم نفسها افتراضيّاً إن غابت (تشغيل خارج الصورة).
ENV GDAL_HTTP_TIMEOUT=30 \
    GDAL_HTTP_CONNECTTIMEOUT=10

# مستخدم غير جذر (تصلّب) — يكتب فقط لـ/app؛ /models تُركَّب للقراءة فقط.
RUN useradd -m sahool && chown -R sahool:sahool /app && chown root:root /app
# Stamp from validated build inputs only. Never interpolate caller data into Python.
ARG SAHOOL_GIT_SHA
ARG SAHOOL_BUILD_ID
ARG SAHOOL_SOURCE_REPOSITORY=""
ARG SAHOOL_SOURCE_REF=""
ARG RAILWAY_GIT_COMMIT_SHA=""
ARG RAILWAY_DEPLOYMENT_ID=""
LABEL org.opencontainers.image.revision=$SAHOOL_GIT_SHA \
      org.opencontainers.image.source=$SAHOOL_SOURCE_REPOSITORY \
      org.opencontainers.image.ref.name=$SAHOOL_SOURCE_REF \
      io.sahool.build-id=$SAHOOL_BUILD_ID \
      io.sahool.service=sam2-inference
RUN python - <<'PYID'
import json
import os
import re
from pathlib import Path

trigger = os.getenv("RAILWAY_GIT_COMMIT_SHA", "")
sha = os.getenv("SAHOOL_GIT_SHA") or trigger
if not re.fullmatch(r"[0-9a-f]{40}", sha):
    raise SystemExit("SAHOOL_GIT_SHA must be a full 40-character lowercase hex SHA")
if trigger and not re.fullmatch(r"[0-9a-f]{40}", trigger):
    raise SystemExit("invalid RAILWAY_GIT_COMMIT_SHA")
if trigger and sha != trigger:
    raise SystemExit(f"SAHOOL_GIT_SHA {sha} contradicts the commit the platform built {trigger}")
build_id = os.getenv("SAHOOL_BUILD_ID")
deployment = os.getenv("RAILWAY_DEPLOYMENT_ID")
if not build_id and (deployment or trigger):
    build_id = "railway-" + (deployment or trigger[:12])
if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", build_id or ""):
    raise SystemExit("invalid SAHOOL_BUILD_ID")
metadata = {
    "service": "sam2-inference",
    "git_sha": sha,
    "build_id": build_id,
    "source_repository": os.getenv("SAHOOL_SOURCE_REPOSITORY", ""),
    "source_ref": os.getenv("SAHOOL_SOURCE_REF", ""),
}
path = Path("/app/.sahool-build-metadata.json")
path.unlink(missing_ok=True)
with path.open("x", encoding="utf-8") as handle:
    json.dump(metadata, handle, sort_keys=True)
PYID
RUN chmod 0444 /app/.sahool-build-metadata.json
USER sahool

# توثيق: تُركَّب أوزان SAM2 على /models (volume sam2-models:ro). مثال:
#   SAM2_CHECKPOINT=/models/sam2_hiera_large.pt
#   SAM2_MODEL_CFG=sam2_hiera_l.yaml
EXPOSE 8080

# HEALTHCHECK عبر python-urllib (لا نفترض وجود curl في صورة CUDA).
# نفحص /healthz كلiveness/liveness فقط؛ model_loaded يُفحَص عبر /readyz داخل readiness. قاعدة الحاوية لا تفشل لمجرّد نقص أوزان النموذج.
HEALTHCHECK --interval=20s --timeout=5s --start-period=60s --retries=6 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8080/healthz', timeout=4).status==200 else 1)"]

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
