"""حارس وكلاء خدمات بوّابة الواجهة التطويريّة (frontend/nginx.conf، منفذ 3003).

السبب (فجوة مُثبَتة): الواجهة (`api.ts`) تنادي قواعد خاصّة لبعض الخدمات
(`vegetationApi`/`indicatorsApi`/`weatherApi` + `kongApi` لـ`/api/agent/`،
`/api/guardrails/`). بلا كتل `location` صريحة لها في بوّابة 3003 تسقط إلى catch-all
`/api/` ⇒ `sahool-platform` لا يملك هذه المسارات (vegetation/agent/guardrails غير
موجودة، indicators/weather تحت `/api/v1/`) ⇒ 404 (يكسر الدردشة/الغطاء/المؤشّرات/الطقس).

هذا الحارس يُثبّت الإصلاح في CI:
  • المسارات الخمسة موجودة و**تسبق** catch-all `location /api/`.
  • أهداف proxy_pass تطابق تحويلات `nginx.v9.conf` (مصدر الحقيقة للإنتاج).
  • `auth_request` مسموح **حصراً** في بوّابة الراستر (`/api/raster/` + `/_auth_verify`)
    — بلاطات <img> للحزمة الإنتاجية تحتاج عقد الهوية الموثّق — ومحظور في بقيّة الوكلاء.
  • `/api/raster/` ما زال موجوداً وقبل catch-all.

مسح ساكن لملفّ الإعداد — لا تشغيل nginx.
"""

from __future__ import annotations

import os

import pytest
from _nginx_contract import expand_upstream_targets

pytestmark = pytest.mark.unit

_ROOT = os.path.join(os.path.dirname(__file__), "..")
_FRONTEND_NGINX = os.path.join(_ROOT, "frontend", "nginx.conf")
_V9_NGINX = os.path.join(_ROOT, "nginx", "nginx.v9.conf")

# الخدمات التي يجب أن تُوكَّل صراحةً قبل catch-all + هدفها (جزء مميِّز من proxy_pass).
_REQUIRED = {
    "/api/vegetation/": "sahool-vegetation-analysis:8000/",
    "/api/indicators/": "sahool-platform:8000/api/v1/indicators/",
    "/api/weather/": "sahool-platform:8000/api/v1/weather/",
    "/api/agent/": "sahool-supervisor-agent:8000/v1/agent/",
    "/api/guardrails/": "sahool-guardrails-engine:8000/",
}


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        conf = f.read()
    return expand_upstream_targets(conf) if path == _FRONTEND_NGINX else conf


def test_frontend_nginx_exists():
    assert os.path.exists(_FRONTEND_NGINX), "frontend/nginx.conf مفقود"


def test_service_locations_present_and_before_catchall():
    """كلّ مسار خدمة موجود كـ`location ^~` ويسبق catch-all `location /api/`."""
    src = _read(_FRONTEND_NGINX)
    catchall = src.find("location /api/ {")
    assert catchall != -1, "catch-all `location /api/` غير موجود"
    for path in _REQUIRED:
        loc = src.find(f"location ^~ {path}")
        assert loc != -1, f"كتلة `location ^~ {path}` مفقودة في بوّابة 3003"
        assert loc < catchall, f"`{path}` يقع بعد catch-all ⇒ يُعترَض ولا يصل الخدمة"


def test_proxy_targets_match_v9_transforms():
    """أهداف proxy_pass تطابق تحويلات الإنتاج (v1 للمؤشّرات/الطقس، /v1/agent/ للوكيل)."""
    src = _read(_FRONTEND_NGINX)
    for path, target in _REQUIRED.items():
        assert (
            f"proxy_pass         http://{target}" in src or f"proxy_pass http://{target}" in src
        ), f"هدف proxy_pass لـ`{path}` لا يطابق المتوقَّع (`{target}`)"
    # health خاصّ للوكيل (تطابق نمط v9: /api/agent/health → /health)
    assert "location = /api/agent/health {" in src, "مسار صحّة الوكيل المنفصل مفقود"
    assert "sahool-supervisor-agent:8000/health" in src, "هدف صحّة الوكيل خاطئ"


def _block_span(src: str, header: str) -> tuple[int, int]:
    """(start,end) لموقع `header ... { ... }` عبر موازنة الأقواس."""
    start = src.index(header)
    i = src.index("{", start)
    depth = 0
    for j in range(i, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return start, j + 1
    raise AssertionError(f"unbalanced braces after {header!r}")


def test_auth_request_only_in_authenticated_dev_gateways():
    """auth_request محصور في بوابات الراستر ومساحة الاستشعار والمستشار.

    خلفيّة: بلاطة <img> للحزمة الإنتاجية لا تحمل tid/ترويسات ⇒ 403. أُصلِح بجعل
    `/api/raster/` يحاكي عقد الإنتاج (كوكي sahool_at ⇒ auth_request ⇒ X-Tenant-Id موثّق).
    RS-9 workspace أُلحِق بالنمط نفسه لأنّ الخدمات اللاحقة (indicators/decision) تثق
    بترويسة X-Tenant-Id — تمريرها من العميل = انتحال مستأجِر. الحارس يقيّد auth_request
    بالمسارات المعلنة ويمنع انحداره إلى بقيّة البوّابة، ويلزم بقاء التحقق فيها.
    """
    src = _read(_FRONTEND_NGINX)
    verify_span = _block_span(src, "location = /_auth_verify")
    raster_span = _block_span(src, "location ^~ /api/raster/")
    workspace_span = _block_span(src, "location ^~ /api/remote-sensing-workspace/")
    ai_span = _block_span(src, "location ^~ /api/ai-agronomist/")
    rag_span = _block_span(src, "location ^~ /api/rag/")
    tts_span = _block_span(src, "location ^~ /tts/")
    # W0-09 (web-1/deploy-4/deploy-11): blocks ported from nginx.v9.conf, each behind auth.
    ported_spans = {
        header: _block_span(src, header)
        for header in (
            "location = /_auth_edge_sign",
            "location ~ ^/api/v1/gis/cloud-native/rasters/[^/]+/tiles/",
            "location ^~ /api/v1/scouting-media/",
            "location ^~ /api/v1/field-tasks/",
            "location ~ ^/api/v1/seasons/[^/]+/accept$",
            "location ~ ^/api/v1/seasons {",
        )
    }
    # GATEWAY-READINESS-ALIAS-01: exact readyz/metrics aliases. Same auth gate as their prefix
    # blocks, but they carry no tenant to the service (probes are tenant-less), so they are
    # held to "auth_request + no client identity" instead of "takes identity from auth".
    alias_spans = {
        header: _block_span(src, header)
        for header in (
            "location = /api/rag/readyz",
            "location = /api/rag/metrics",
            "location = /api/ai-agronomist/readyz",
            "location = /api/ai-agronomist/metrics",
        )
    }

    def _allowed(pos: int) -> bool:
        return (
            (verify_span[0] <= pos < verify_span[1])
            or (raster_span[0] <= pos < raster_span[1])
            or (workspace_span[0] <= pos < workspace_span[1])
            or (ai_span[0] <= pos < ai_span[1])
            or (rag_span[0] <= pos < rag_span[1])
            or (tts_span[0] <= pos < tts_span[1])
            or any(a <= pos < b for a, b in ported_spans.values())
            or any(a <= pos < b for a, b in alias_spans.values())
        )

    offenders = []
    for ln in src.splitlines():
        if ln.strip().startswith("#") or "auth_request" not in ln:
            continue
        if not _allowed(src.index(ln)):
            offenders.append(ln.strip())
    assert not offenders, f"auth_request خارج البوابات المصادقة المعلنة: {offenders}"
    # الاتجاه العكسيّ: كلا البوّابتين يجب أن تحملا auth_request فعلاً (لا تليين صامت)،
    # وبوّابة RS-9 يجب ألّا تمرّر X-Tenant-Id من العميل أبداً.
    workspace_block = src[workspace_span[0] : workspace_span[1]]
    raster_block = src[raster_span[0] : raster_span[1]]
    assert "auth_request /_auth_verify;" in raster_block
    assert "auth_request /_auth_verify;" in workspace_block
    assert "$http_x_tenant_id" not in workspace_block, "بوّابة RS-9 تمرّر tenant العميل (انتحال)"
    assert "auth_request_set" in workspace_block
    ai_block = src[ai_span[0] : ai_span[1]]
    assert "auth_request /_auth_verify;" in ai_block
    assert "$http_x_tenant_id" not in ai_block, "AI gateway tenant identity must come from auth"
    assert 'proxy_set_header X-Agent-Token "";' in ai_block
    assert "auth_request_set" in ai_block
    for span in (rag_span, tts_span):
        block = src[span[0] : span[1]]
        assert "auth_request /_auth_verify;" in block
        assert "$http_x_tenant_id" not in block
        assert 'proxy_set_header X-Agent-Token "";' in block
        assert "auth_request_set" in block
    for header, span in ported_spans.items():
        if header == "location = /_auth_edge_sign":
            continue
        block = src[span[0] : span[1]]
        verifier = "/_auth_edge_sign" if "/accept$" in header else "/_auth_verify"
        assert f"auth_request {verifier};" in block, f"{header} is not behind {verifier}"
        assert "$http_x_tenant_id" not in block, f"{header} forwards the caller's tenant"
        assert "auth_request_set" in block, f"{header} takes no identity from auth"
    for header, span in alias_spans.items():
        block = src[span[0] : span[1]]
        assert "auth_request /_auth_verify;" in block, f"{header} is not behind /_auth_verify"
        assert "$http_x_tenant_id" not in block, f"{header} forwards the caller's tenant"
        assert 'proxy_set_header X-Agent-Token "";' in block


def test_raster_still_present_before_catchall():
    """انحدار: `/api/raster/` ما زال موجوداً (بـ`^~`) وقبل catch-all."""
    src = _read(_FRONTEND_NGINX)
    raster = src.find("location ^~ /api/raster/")
    catchall = src.find("location /api/ {")
    assert raster != -1 and raster < catchall, "`/api/raster/` مفقود أو بعد catch-all"


def test_v9_uses_same_path_transforms():
    """تأكيد مرجعيّ: nginx.v9.conf يحوّل indicators/weather إلى /api/v1/ والوكيل إلى /v1/agent/
    (API-VERSIONING-GUARD-IS-A-MIRROR-01، شريحة 2026-07-30: خلفيّة supervisor-agent صارت
    مُصدَّرة؛ البوّابة الخارجيّة /api/agent/* بقيت كما هي، فقط هدف proxy_pass الداخليّ تغيّر)."""
    if not os.path.exists(_V9_NGINX):
        pytest.skip("nginx.v9.conf غير موجود")
    v9 = _read(_V9_NGINX)
    assert "/api/v1/indicators/" in v9, "v9 لا يحوّل المؤشّرات إلى /api/v1/"
    assert "/api/v1/weather/" in v9, "v9 لا يحوّل الطقس إلى /api/v1/"
    assert "supervisor_backend/v1/agent/" in v9, "v9 لا يوكّل الوكيل إلى /v1/agent/"


def test_segmentation_routes_via_platform_with_long_timeout():
    """`/api/segmentation/` يُوكَّل **عبر المنصّة** (لا مباشرةً) بمهلة 120s.

    خدمة field-segmentation تتطلّب X-Agent-Token الذي تحقنه المنصّة فقط، فالتوجيه
    المباشر إليها يُرفَض. والتقطيع الآليّ/الهجين (SAM2-GPU) قد يتجاوز مهلة catch-all
    العامّة (60s)، فتلزم كتلة صريحة تسبق catch-all بمهلة قراءة أطول تطابق الإنتاج (120s).
    """
    src = _read(_FRONTEND_NGINX)
    loc = src.find("location ^~ /api/segmentation/")
    catchall = src.find("location /api/ {")
    assert loc != -1, "كتلة `location ^~ /api/segmentation/` مفقودة في بوّابة 3003"
    assert loc < catchall, "`/api/segmentation/` يقع بعد catch-all ⇒ يُعترَض بمهلة 60s"
    block = src[loc:catchall]
    assert "http://sahool-platform:8000/api/segmentation/" in block, (
        "التقطيع يجب أن يمرّ عبر المنصّة (حقن X-Agent-Token) لا مباشرةً إلى الخدمة"
    )
    assert "sahool-field-segmentation" not in block, (
        "توجيه مباشر إلى field-segmentation يتخطّى حقن التوكن ⇒ يُرفَض (401/403)"
    )
    assert "proxy_read_timeout    120s" in block or "proxy_read_timeout 120s" in block, (
        "التقطيع الآليّ قد يطول ⇒ يلزم proxy_read_timeout 120s (كـnginx.v9.conf)"
    )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


def test_client_max_body_size_covers_segmentation_snapshot() -> None:
    """413 على «تحديد حد الحقل تلقائيّ» (بلاغ 2026-07-04): لقطة SAM2 (~1.3MB) تجاوزت
    افتراضيّ nginx (1m) لغياب client_max_body_size من بوّابة 3003 بينما بوّابة
    الإنتاج (v9) حدّها 50M. الحارس يفرض وجود الحدّ في بوّابة التطوير بما لا يقلّ
    عن 12m (رفع صور الآفات في v9) — والمرآة الحاليّة 50M."""
    with open(_FRONTEND_NGINX, encoding="utf-8") as f:
        conf = f.read()
    import re

    m = re.search(r"client_max_body_size\s+(\d+)([mMkK])", conf)
    assert m, "client_max_body_size مفقود من frontend/nginx.conf — سيعود 413 التقطيع"
    size, unit = int(m.group(1)), m.group(2).lower()
    size_mb = size if unit == "m" else size / 1024
    assert size_mb >= 12, f"الحدّ {m.group(0)} أدنى من رفع صور الآفات (12m)"
