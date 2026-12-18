FROM python:3.11-slim-bookworm
WORKDIR /app
ARG DEBIAN_MIRROR=
RUN if [ -n "${DEBIAN_MIRROR}" ]; then \
        sed -i \
            -e "s|http://deb.debian.org/debian-security|${DEBIAN_MIRROR%/}/debian-security|g" \
            -e "s|http://deb.debian.org/debian|${DEBIAN_MIRROR%/}/debian|g" \
            /etc/apt/sources.list.d/debian.sources; \
    fi \
    && apt-get update && apt-get install -y --no-install-recommends     gcc curl && rm -rf /var/lib/apt/lists/*
COPY services/local-ai-rag/requirements.txt /tmp/requirements.txt
# ── PyPI الرسمي افتراضياً؛ يمكن استخدام Alibaba mirror عبر build arg ──
# HTTPS، فلا نضبط trusted-host افتراضيّاً (غير ضروريّ، وضبطه يُضعِف أمان TLS).
# Alibaba override: --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
# (أو علي بابا: https://mirrors.aliyun.com/pypi/simple/)
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG PIP_TRUSTED_HOST=
ENV PIP_INDEX_URL=${PIP_INDEX_URL}
# trusted-host فقط إن مُرِّر (مرآة تتطلّبه) — وإلّا لا نخفّض أمان TLS.
RUN if [ -n "${PIP_TRUSTED_HOST}" ]; then \
        pip install --no-cache-dir --timeout 300 --retries 10 --trusted-host "${PIP_TRUSTED_HOST}" -r /tmp/requirements.txt; \
    else \
        pip install --no-cache-dir --timeout 300 --retries 10 -r /tmp/requirements.txt; \
    fi
COPY shared/ /app/shared/
COPY services/local-ai-rag/ /app/
# Use the same crop labels and IDs as the field owner's Advisor card.
COPY services/sahool-platform/core/__init__.py /app/core/__init__.py
COPY services/sahool-platform/core/engines/__init__.py /app/core/engines/__init__.py
COPY services/sahool-platform/core/season_phenology.py /app/core/season_phenology.py
COPY services/sahool-platform/core/crop_cards/ /app/core/crop_cards/
COPY services/sahool-platform/core/engines/fao56.py /app/core/engines/fao56.py
RUN python -c "from core.season_phenology import resolve_crop_id; assert resolve_crop_id('corn') == 'maize'"
RUN useradd -m sahool && chown -R sahool:sahool /app
USER sahool
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=10s --retries=3   CMD curl -sf http://localhost:8000/healthz || exit 1
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
