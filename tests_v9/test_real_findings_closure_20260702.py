from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def read_service(service: str) -> str:
    """كلّ وحدات الخدمة مضمومة — التأكيد على **الخدمة** لا على ملفّ بعينه.

    الملفّات تتحرّك بالتفكيك (P1/P2)، والقاعدة التي يحرسها الاختبار لا تتحرّك معها.
    قطعُ ملفّ واحد بالاسم يجعل التفكيك يُسقِط الحارس بينما القاعدة قائمة — وهو ما
    حدث فعلاً هنا: انتقلت الأسطر من ``main.py`` إلى ``ai_evidence_runtime.py``.
    يبقى هذا تأكيداً نصّيّاً، لكنّه لم يعد مقيّداً بموضع.
    """
    return "\n".join(
        path.read_text(encoding="utf-8") for path in sorted((ROOT / service).glob("*.py"))
    )


def test_ai_rejects_client_supplied_current_field_state_without_service_token():
    src = read_service("services/ai_agronomist")
    assert "current_field_state_requires_service_token" in src
    assert "service_token_ok(x_agent_token" in src
    assert "field_state = req.current_field_state" in src
    assert "_fetch_canonical_field_state" in src


def test_ai_forwards_trusted_tenant_to_kg_and_rag():
    src = read_service("services/ai_agronomist")
    # F180-N06 (ADR-0053): each hop signs the trusted tenant (test_permissions_carrier_wiring
    # feeds what is sent into both receivers).
    for hop in ("KNOWLEDGE_GRAPH", "RAG_RETRIEVAL"):
        assert f'"{hop}_TENANT_ASSERTION_KEY"' in src
    assert "resolve_trusted_tenant(x_tenant_id, req.tenant_id)" in src


def test_rag_ingest_is_internal_only_and_tenant_checked():
    src = read("services/rag-retrieval/main.py")
    assert "Depends(require_service_token)" in src
    assert "resolve_trusted_tenant(x_tenant_id, c.tenant_id)" in src
    assert "tenant_id = resolve_trusted_tenant(x_tenant_id, req.tenant_id)" in src


def test_knowledge_graph_reads_and_writes_have_internal_identity_guards():
    src = read("services/knowledge-graph/main.py")
    assert "Depends(require_service_token)" in src
    # F180-N06 (ADR-0053): a proven tenant, not a bare X-Tenant-Id.
    assert "Depends(require_kg_tenant)" in src and "require_trusted_tenant" not in src
    # Sync on purpose since #1729: a sync driver call inside ``async def`` held the event loop,
    # so FastAPI must run these in its threadpool (test_kg_postgres_parity proves it over HTTP).
    assert "\ndef edges(" in src and "async def edges(" not in src
    assert "\ndef graphql(" in src and "async def graphql(" not in src


def test_v9_ai_uses_redis_backed_agent_store_by_default():
    data = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))
    env = data["services"]["sahool-ai-agronomist"]["environment"]
    assert env["SAHOOL_AGENT_STORE_BACKEND"] == "${SAHOOL_AGENT_STORE_BACKEND:-redis}"
    assert "SAHOOL_AGENT_REDIS_URL" in env


def test_sam2_profile_has_default_inference_url_when_backend_enabled():
    data = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))
    env = data["services"]["sahool-field-segmentation"]["environment"]
    assert env["SEGMENTATION_BACKEND"] == "${SEGMENTATION_BACKEND:-}"
    assert env["SEGMENTATION_INFERENCE_URL"].endswith("sahool-sam2-inference:8080/v1/predict}")


def test_edge_ports_match_internal_8100():
    """كان يُقاس على unified/light — نُقلا إلى docs/history/compose/ بقرار مالك
    (COMPOSE-ALTERNATES-UNGUARDED-AND-NAME-INCOMPATIBLE-01، 2026-10-17). على v9: الحافّةُ لا تنشر
    منفذاً على المضيف إلّا loopback 8100، وفحصُ صحّتها وعنوانُ مستهلِكيها على 8100."""
    data = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))
    svc = data["services"]["sahool-edge"]
    assert all(str(p) == "127.0.0.1:8100:8100" for p in svc.get("ports") or []), svc.get("ports")
    assert "localhost:8100/healthz" in str(svc["healthcheck"]["test"])
    urls = []
    for spec in data["services"].values():
        env = (spec or {}).get("environment") or {}
        values = env.values() if isinstance(env, dict) else env
        urls += [str(v) for v in values if "sahool-edge:" in str(v)]
    assert urls and all("sahool-edge:8100" in u for u in urls), urls


def test_nginx_unified_upstreams_match_compose_service_names():
    src = read("nginx/nginx.unified.conf")
    for stale in [
        "sahool-auth:8000",
        "sahool-supervisor:8000",
        "sahool-frontend:80",
        "sahool-local-ai-rag:8000",
        "sahool-agriai-engine:8000",
    ]:
        assert stale not in src
    for expected in [
        "auth-service:8000",
        "supervisor-agent:8000",
        # 8080 لا 80: الصورة غيرُ الجذريّة تستمع 8080؛ و"frontend:80" كان يطابق كِلا المنفذين نصّاً.
        "frontend:8080",
        "local-ai-rag:8000",
        "erp-bridge:8126",
    ]:
        assert expected in src
    assert "agriai-engine:8000" not in src, (
        "only the v9 gateway asks the Platform for the caller's field grant before AgriAI computes; "
        "a unified-gateway route would reach the engine without that check (PR 2048)"
    )


def test_agent_store_fails_closed_in_production_when_redis_requested():
    src = read("services/ai_agronomist/agent_stores.py")
    assert "def _production_mode" in src
    assert "raise RuntimeError(msg)" in src
