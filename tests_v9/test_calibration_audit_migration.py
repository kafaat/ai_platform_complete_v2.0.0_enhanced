"""حارس ثابت (static) لهجرة سجلّ تدقيق المعايرة v84 — يمنع انحدار البُنى الحرجة:
RLS الإلزاميّ الصريح (ENABLE+FORCE)، قيد CHECK على action (المجموعة المغلقة)،
الطبيعة append-only (لا UPDATE/DELETE، ولا عمود updated_at)، فهرس الجلب
(tenant,region,created_at DESC)، وإدراج الهجرة في MANIFEST. فحص مصدر/هجرة يُنفَّذ في
CI بلا قاعدة.
"""

from __future__ import annotations

import os
import re

import pytest

pytestmark = pytest.mark.unit

ROOT = os.path.join(os.path.dirname(__file__), "..")


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _assert_explicit_rls(sql: str, table: str) -> None:
    """عزل المستأجِر الصريح (يطابق sahool_inspector/test_rls_*): ENABLE+FORCE + سياسة
    tenant_isolation بـcurrent_setting('app.current_tenant')."""
    assert f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY" in sql
    assert f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY" in sql
    assert f"CREATE POLICY tenant_isolation ON {table}" in sql
    assert "current_setting('app.current_tenant', true)" in sql


def test_v84_table_and_rls():
    """v84: جدول calibration_audit بـtenant UUID NOT NULL + RLS إلزاميّ معزول."""
    sql = _read("migrations/v84_calibration_audit.sql")
    assert "CREATE TABLE IF NOT EXISTS calibration_audit" in sql
    assert "audit_id    UUID PRIMARY KEY" in sql
    assert "tenant_id   UUID         NOT NULL" in sql
    assert "region      VARCHAR(40)" in sql
    assert "old_values  JSONB" in sql
    assert "new_values  JSONB" in sql
    _assert_explicit_rls(sql, "calibration_audit")


def test_v84_action_is_closed_set():
    """قيد CHECK يحصر action في المجموعة المغلقة الثلاث (لا فعل مُلفّق)."""
    sql = _read("migrations/v84_calibration_audit.sql")
    assert "CHECK (action IN ('override_set', 'reverted', 'adaptation_applied'))" in sql


def test_v84_append_only():
    """سجلّ التدقيق append-only: لا عمود updated_at، ولا UPDATE/DELETE على الجدول."""
    sql = _read("migrations/v84_calibration_audit.sql")
    # لا عمود updated_at (سجلّ لا يُعدَّل) — نتجاهل التعليقات لتفادي ذِكره وصفيّاً.
    code = "\n".join(line.split("--", 1)[0] for line in sql.splitlines())
    assert "updated_at" not in code
    # لا عبارات UPDATE/DELETE تستهدف الجدول داخل الهجرة (سطر الـCHECK يحوي كلمات الأفعال
    # كقيم نصّيّة لا كأوامر SQL — نتحقّق من غياب الأمر الفعليّ).
    upper = code.upper()
    assert "UPDATE CALIBRATION_AUDIT" not in upper
    assert "DELETE FROM CALIBRATION_AUDIT" not in upper


def test_v84_index_for_region_history():
    """فهرس جلب سجلّ المنطقة بالأحدث أوّلاً (tenant,region,created_at DESC)."""
    sql = _read("migrations/v84_calibration_audit.sql")
    assert "idx_calibration_audit_tenant_region" in sql
    assert "ON calibration_audit (tenant_id, region, created_at DESC)" in sql


def test_v84_timestamps_present():
    """created_at لتسجيل زمن القيد (append-only: created_at فقط، لا updated_at)."""
    sql = _read("migrations/v84_calibration_audit.sql")
    assert "created_at  TIMESTAMPTZ  NOT NULL DEFAULT now()" in sql


def test_v84_in_manifest():
    """الهجرة مُدرَجة في MANIFEST (لا هجرة يتيمة)."""
    manifest = _read("migrations/MANIFEST.txt")
    assert "v84_calibration_audit.sql" in manifest


def _manifest_sql() -> list[str]:
    lines = _read("migrations/MANIFEST.txt").splitlines()
    return [
        ln.strip()
        for ln in lines
        if ln.strip().endswith(".sql") and not ln.lstrip().startswith("#")
    ]


def test_every_readded_action_check_declares_the_same_actions():
    """Devin #1766: the deployment migrator re-applies every manifest entry. v303 widened
    the action check for stress reviews; v302 re-added a narrower list, so once a review
    row existed the replay failed at v302 (reproduced on PostgreSQL 16). Every migration
    that re-adds the constraint must therefore declare the same final action set."""
    import re

    sets = {}
    for name in _manifest_sql():
        sql = _read(f"migrations/{name}")
        for m in re.finditer(
            r"ADD CONSTRAINT calibration_audit_action_check\s+CHECK\s*\(action IN \(([^)]*)\)\)",
            sql,
        ):
            sets[name] = frozenset(re.findall(r"'([^']+)'", m.group(1)))
    assert len(sets) >= 2, sets
    assert len(set(sets.values())) == 1, sets


# ── v301: the evidence boundary is pinned by text (hospital review of #1766) ──


@pytest.mark.parametrize(
    "rel",
    [
        "migrations/v301_calibration_evidence_review_boundary.sql",
        "migrations/v301_calibration_evidence_review_boundary.down.sql",
    ],
)
def test_v301_security_definer_functions_pin_their_search_path(rel):
    """A SECURITY DEFINER function without a fixed search_path resolves names through the
    caller's path, so a caller could shadow `calibration_evidence` with its own object."""
    sql = _read(rel)
    definers = re.findall(r"SECURITY DEFINER[^$]*?AS \$\$", sql)
    assert definers, rel
    for header in definers:
        assert "SET search_path = pg_catalog, public" in header, (rel, header)


def test_v301_counters_never_grant_field_verified():
    """Outcome counts alone must not reach field_verified; that level needs a recorded review."""
    sql = _read("migrations/v301_calibration_evidence_review_boundary.sql")
    body = sql.split("CREATE OR REPLACE FUNCTION fn_update_calibration_evidence()", 1)[1]
    body = body.split("$$;", 1)[0]
    assert "'field_verified'" not in body
    assert ">= 30" not in body
    assert "THEN 'field_preliminary'" in body
