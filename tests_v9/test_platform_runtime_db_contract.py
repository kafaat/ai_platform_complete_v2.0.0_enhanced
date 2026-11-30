"""Regression guards for platform runtime database state and tenant context wiring."""

from __future__ import annotations

import ast
import contextlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ROUTERS = ROOT / "services" / "sahool-platform" / "api" / "routers"


#: The pool lives in ``api.platform_runtime``; ``api.main`` forwards the name for compatibility.
POOL_PROVIDERS = {"api.main", "api.platform_runtime", "main", "platform_runtime"}


def _top_level_pool_snapshots(source: str) -> list[str]:
    """Module-level ``from <provider> import _DB_POOL`` statements, including relative ones.

    Such an import copies the value at import time, which is ``None`` before lifespan startup.
    ``import api.platform_runtime`` followed by attribute access, and an import inside a
    function, read the live value and are not reported.
    """
    found: list[str] = []
    for node in ast.parse(source).body:
        if not isinstance(node, ast.ImportFrom):
            continue
        module = node.module or ""
        provider = module in POOL_PROVIDERS or (
            node.level > 0 and module.split(".")[-1] in {"main", "platform_runtime"}
        )
        if provider and any(alias.name == "_DB_POOL" for alias in node.names):
            found.append(f"{'.' * node.level}{module}")
    return found


@pytest.mark.unit
def test_routers_never_snapshot_db_pool_from_main() -> None:
    offenders = [
        f"{path.name} (from {module})"
        for path in sorted(ROUTERS.glob("*.py"))
        for module in _top_level_pool_snapshots(path.read_text(encoding="utf-8"))
    ]
    assert offenders == [], (
        "top-level `from ... import _DB_POOL` snapshots None before lifespan startup: "
        + ", ".join(offenders)
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("from api.main import _DB_POOL\n", ["api.main"]),
        # The provider after ARCH-02: the guard used to accept this one.
        ("from api.platform_runtime import _DB_POOL\n", ["api.platform_runtime"]),
        (
            "from api.platform_runtime import require_role, _DB_POOL as pool\n",
            ["api.platform_runtime"],
        ),
        ("from ..platform_runtime import _DB_POOL\n", ["..platform_runtime"]),
        ("from api import platform_runtime\npool = lambda: platform_runtime._DB_POOL\n", []),
        (
            "def handler():\n    from api.platform_runtime import _DB_POOL\n    return _DB_POOL\n",
            [],
        ),
        ("from api.platform_runtime import require_role\n", []),
    ],
)
def test_the_snapshot_rule_covers_the_runtime_provider(source: str, expected: list[str]) -> None:
    assert _top_level_pool_snapshots(source) == expected


@pytest.mark.unit
def test_the_call_shape_rule_has_exactly_one_definition() -> None:
    """شكلُ نداء ``tenant_connection`` يُفرَض في موضعٍ **واحد** — لا هنا.

    كان هذا الملفّ يحمل نسخةً ثانيةً من القاعدة
    (``test_routers_do_not_pass_scalar_tenant_to_user_connection``)، وهي **أضعفُ**
    من الحارس القانونيّ في محورين مقيسَين:

    * **النطاق:** ``routers/*.py`` وحدَها مقابل كامل ``services/sahool-platform``.
    * **العقد:** الاسم ``tenant_id`` مثبَّتٌ نصّاً، مقابل اشتقاقِ السمات من توقيع
      ``tenant_connection`` نفسِه — فلو غُيِّر التوقيعُ غداً تبِع الحارسُ القانونيُّ
      وتخلّفت النسخةُ هنا.

    وحذفُها ليس تخفيفاً بل **إغلاقٌ لصنفٍ بعينه**: تعريفان لحقيقةٍ واحدة يتّفقان
    اليوم وينحرفان غداً — وهو الصنفُ الذي أُغلِق في #973 في أخطر موضعَيه (حكمُ
    الاعتماد وسياسةُ المطر). فيبقى هذا الملفّ على ما ينفرد به: لقطةُ ``_DB_POOL``.

    وهذا الاختبارُ ليس تعليقاً: يُحمِّر إن زال الحارسُ القانونيُّ من الشجرة، فلا
    يُحذَف المُنفرِدُ ويبقى الحذفُ هنا بلا بديل.
    """
    canonical = ROOT / "scripts" / "ci" / "tenant_connection_call_shape_guard.py"
    assert canonical.is_file(), (
        f"الحارسُ القانونيُّ لشكل النداء غائب؛ حُذِفت النسخةُ المكرَّرة من هنا اعتماداً عليه: {canonical}"
    )
    source = canonical.read_text(encoding="utf-8")
    assert "def contract()" in source, "الحارسُ لم يعد يشتقّ عقدَه من التوقيع"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_irrigation_ownership_uses_authenticated_user(monkeypatch) -> None:
    from api.routers import irrigation_mpc

    user = object()
    seen: list[object] = []

    class _Conn:
        async def fetchrow(self, _sql: str, _field_id: str):
            return {"owned": True}

    @contextlib.asynccontextmanager
    async def _tenant_connection(actual_user):
        seen.append(actual_user)
        yield _Conn()

    monkeypatch.setattr(irrigation_mpc, "tenant_connection", _tenant_connection)
    assert await irrigation_mpc._field_belongs_to_tenant(user, "field-1") is True
    assert seen == [user]


@pytest.mark.unit
def test_db_pool_consumers_follow_main_rebinding() -> None:
    from api import main
    from api.routers import prescriptions, water_ledger

    original = main._DB_POOL
    sentinel = object()
    try:
        main._DB_POOL = sentinel
        assert water_ledger.platform_runtime._DB_POOL is sentinel
        assert prescriptions.platform_runtime._DB_POOL is sentinel
    finally:
        main._DB_POOL = original
