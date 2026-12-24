from __future__ import annotations

import importlib.util
import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]


def _load(path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Conn:
    def __init__(self, *, replay=False, outcomes=None, crop_rows=None, pool_rows=None):
        self.replay = replay
        self.outcomes = outcomes or []
        self.crop_rows = crop_rows or []
        self.pool_rows = pool_rows or []
        self.calls = []

    async def execute(self, sql, *args):
        self.calls.append(("execute", sql, args))
        return "INSERT 0 1"

    async def fetchrow(self, sql, *args):
        self.calls.append(("fetchrow", sql, args))
        if "decision_learning_runs" in sql and self.replay:
            return {
                "evaluation": {"status": "review_ready"},
                "field_id": "fld-1",
                "season_id": "ssn-1",
            }
        if "season_learning_refresh_requests" in sql:
            return {"latest_learning_digest": None, "request_id": None}
        return None

    async def fetch(self, sql, *args):
        self.calls.append(("fetch", sql, args))
        if "SELECT DISTINCT crop" in sql:
            return self.crop_rows
        if "crop = ANY" in sql:
            return self.pool_rows
        return self.outcomes

    async def fetchval(self, sql, *args):
        self.calls.append(("fetchval", sql, args))
        if "emit_event" in sql:
            return "00000000-0000-0000-0000-000000000001"
        return 0


@pytest.mark.asyncio
async def test_season_learning_reads_persisted_outcomes_and_never_auto_promotes():
    mod = _load("services/sahool-platform/api/learning_feedback.py", "learning_feedback_arch")
    outcomes = [
        {
            "recommendation_id": f"r{i}",
            "predicted_yield_t_ha": 4.0,
            "actual_yield_t_ha": 4.2,
            "accepted": True,
            "matured_within_lag": True,
        }
        for i in range(3)
    ]
    conn = Conn(outcomes=outcomes)
    # F5: ثلاثُ نتائج لحقلٍ-موسمٍ واحد وحدةُ تكرارٍ واحدة — الحدُّ هنا وحدةٌ واحدة صراحةً.
    result = await mod.process_season_closed_event(
        conn,
        event_id="evt-1",
        tenant_id="00000000-0000-0000-0000-000000000001",
        field_id="fld-1",
        season_id="ssn-1",
        minimum_outcomes=1,
    )
    assert result["status"] == "review_ready"
    assert result["promotion_candidate"]["review_required"] is True
    assert result["promotion_candidate"]["auto_promote"] is False
    assert any("FROM recommendation_outcomes" in call[1] for call in conn.calls)
    assert any("governed_model_promotion_candidates" in call[1] for call in conn.calls)


@pytest.mark.asyncio
async def test_rows_of_one_field_season_are_one_unit_not_three_samples():
    """F5 (pseudo-replication): ثلاثةُ صفوفٍ لموسمٍ واحد لا تبلغ حدّاً أدنى من ثلاث وحدات مستقلّة."""
    mod = _load("services/sahool-platform/api/learning_feedback.py", "learning_feedback_units")
    outcomes = [
        {
            "recommendation_id": f"r{i}",
            "predicted_yield_t_ha": 4.0,
            "actual_yield_t_ha": 4.2,
            "accepted": True,
            "matured_within_lag": True,
            "farm_id": "farm-1",
            "season_id": "ssn-1",
        }
        for i in range(3)
    ]
    conn = Conn(outcomes=outcomes)
    result = await mod.process_season_closed_event(
        conn,
        event_id="evt-units",
        tenant_id="00000000-0000-0000-0000-000000000001",
        field_id="fld-1",
        season_id="ssn-1",
    )
    evaluation = result["evaluation"]
    assert evaluation["outcome_count"] == 3
    assert evaluation["independent_units"] == 1
    assert evaluation["status"] == "blocked"
    assert "MINIMUM_INDEPENDENT_UNITS_NOT_MET" in evaluation["limitations"]
    assert "MINIMUM_VERIFIED_OUTCOMES_NOT_MET" not in evaluation["limitations"]
    fetch_sql = next(call[1] for call in conn.calls if call[0] == "fetch")
    assert "farm_id" in fetch_sql


@pytest.mark.asyncio
async def test_season_learning_pools_comparable_units_inside_the_tenant():
    """LEARNING-SINGLE-FIELD-SEASON-ALWAYS-BLOCKED-01: الإغلاقُ يجمّع وحدات المستأجِر الأخرى لنفس
    المحصول القانونيّ — بمُسنَد مستأجِرٍ صريح، بلا صفوف الوحدة المُغلَقة، وبصماتُ المجمّع تُدام."""
    mod = _load("services/sahool-platform/api/learning_feedback.py", "learning_feedback_pool")
    tenant = "00000000-0000-0000-0000-000000000001"

    def row(rec, farm, season, field, crop="wheat", **extra):
        return {
            "recommendation_id": rec,
            "predicted_yield_t_ha": 4.0,
            "actual_yield_t_ha": 4.2,
            "accepted": True,
            "matured_within_lag": True,
            "farm_id": farm,
            "season_id": season,
            "field_id": field,
            "crop": crop,
            **extra,
        }

    closing = [row(f"c{i}", "farm-1", "ssn-1", "fld-1") for i in range(3)]
    pool = [
        row("p1", "farm-2", "ssn-0", "fld-2", crop="قمح", tenant_id=tenant),
        row("p2", "farm-3", "ssn-0", "fld-3", tenant_id=tenant),
        row("p3", "farm-4", "ssn-0", "fld-4", tenant_id="00000000-0000-0000-0000-000000000002"),
    ]
    conn = Conn(
        outcomes=closing,
        crop_rows=[{"crop": "wheat"}, {"crop": "قمح"}, {"crop": "sorghum"}],
        pool_rows=pool,
    )
    result = await mod.process_season_closed_event(
        conn, event_id="evt-pool", tenant_id=tenant, field_id="fld-1", season_id="ssn-1"
    )
    evaluation = result["evaluation"]
    assert result["status"] == "review_ready"
    assert evaluation["independent_units"] == 3
    assert evaluation["pool_rejected"] == {"tenant_mismatch": 1}
    assert result["promotion_candidate"]["review_required"] is True
    assert result["promotion_candidate"]["auto_promote"] is False

    fetches = [call for call in conn.calls if call[0] == "fetch"]
    crop_sql = next(sql for _, sql, _ in fetches if "SELECT DISTINCT crop" in sql)
    pool_sql, pool_args = next((sql, args) for _, sql, args in fetches if "crop = ANY" in sql)
    for sql in (crop_sql, pool_sql):
        assert "current_setting('app.current_tenant', TRUE)" in sql
    assert pool_args == (["wheat", "قمح"], "fld-1", "ssn-1")
    assert "NOT (field_id IS NOT DISTINCT FROM $2 AND season_id = $3)" in pool_sql
    order_by = pool_sql.split("ORDER BY", 1)[1]
    assert set(re.findall(r"[a-z_]+", order_by)) <= _recommendation_outcomes_columns()

    run_args = next(
        args
        for kind, sql, args in conn.calls
        if "decision_learning_runs" in sql and kind == "fetchval"
    )
    assert json.loads(run_args[5]) == evaluation["source_digests"]
    assert len(evaluation["source_digests"]) == 5


def test_independent_units_count_distinct_farm_season_pairs():
    mod = _load("services/sahool-platform/api/learning_feedback.py", "learning_feedback_units2")
    rows = [
        {"farm_id": "a", "season_id": "s1"},
        {"farm_id": "a", "season_id": "s1"},
        {"farm_id": "b", "season_id": "s1"},
        {"farm_id": None, "season_id": None},
        {"farm_id": None, "season_id": None},
    ]
    units = mod.independent_outcome_units(rows, field_id="f1", season_id="s1")
    assert units == {("a", "s1"), ("b", "s1"), ("field:f1", "s1")}


@pytest.mark.asyncio
async def test_season_learning_replay_is_idempotent_and_emits_nothing():
    mod = _load("services/sahool-platform/api/learning_feedback.py", "learning_feedback_replay")
    conn = Conn(replay=True)
    result = await mod.process_season_closed_event(
        conn,
        event_id="evt-1",
        tenant_id="00000000-0000-0000-0000-000000000001",
        field_id="fld-1",
        season_id="ssn-1",
    )
    assert result["idempotent_replay"] is True
    assert not any("emit_event" in call[1] for call in conn.calls)


def test_v227_is_rls_governed_and_auto_promotion_is_forbidden():
    text = (ROOT / "migrations/v227_decision_learning_runtime.sql").read_text(encoding="utf-8")
    assert "FORCE ROW LEVEL SECURITY" in text
    assert "auto_promote BOOLEAN NOT NULL DEFAULT FALSE CHECK (NOT auto_promote)" in text
    manifest = (ROOT / "migrations/MANIFEST.txt").read_text(encoding="utf-8")
    assert manifest.index("v227_decision_learning_runtime.sql") < manifest.index(
        "v206_rls_final_hardening.sql"
    )


def test_registered_worker_is_an_executable_root_for_both_event_chains():
    text = (
        ROOT / "services/sahool-platform/workers/canonical_execution_learning_worker.py"
    ).read_text(encoding="utf-8")
    assert "sahool.events.irrigation.execution.completed" in text
    assert "sahool.events.season.closed" in text
    assert "finalize_irrigation_closed_loop" in text
    assert "process_season_closed_event" in text
    assert "await msg.ack()" in text
    # Redelivery is bounded (exponential nak, then dead letter + term) — no fixed 5 s forever.
    assert "await msg.nak(delay=redelivery_delay(num_delivered))" in text
    assert "await msg.term()" in text
    assert '"sahool.dlq.canonical_execution_learning"' in text


@pytest.mark.asyncio
async def test_season_learning_excludes_immature_and_non_finite_rows_with_reasons():
    """U02: قيمة فعليّة قبل النضج لا تعدّ نحو الحدّ الأدنى ولا تدخل MAE؛ السبب يُعلَن."""
    mod = _load("services/sahool-platform/api/learning_feedback.py", "learning_feedback_u02")
    outcomes = [
        {
            "recommendation_id": "mature-1",
            "predicted_yield_t_ha": 4.0,
            "actual_yield_t_ha": 4.2,
            "accepted": True,
            "matured_within_lag": True,
        },
        # مقبولة لكن غير ناضجة وبقيمة مبكّرة — كانت تُحسَب.
        {
            "recommendation_id": "early-1",
            "predicted_yield_t_ha": 4.0,
            "actual_yield_t_ha": 4.4,
            "accepted": True,
            "matured_within_lag": False,
        },
        {
            "recommendation_id": "early-2",
            "predicted_yield_t_ha": 4.0,
            "actual_yield_t_ha": 4.5,
            "accepted": True,
            "matured_within_lag": False,
        },
        # مرفوضة لكن ناضجة — تدخل دراسة دقّة التوقّع (الحصاد لا يُمحى برفض التوصية).
        {
            "recommendation_id": "rejected-mature",
            "predicted_yield_t_ha": 4.0,
            "actual_yield_t_ha": 3.0,
            "accepted": False,
            "matured_within_lag": True,
        },
        {
            "recommendation_id": "nan-1",
            "predicted_yield_t_ha": 4.0,
            "actual_yield_t_ha": float("nan"),
            "accepted": True,
            "matured_within_lag": True,
        },
        # بلا قيمة فعليّة — كان الاستعلام يُسقِطها قبل السياسة فلا يظهر سببُها (Copilot على #1001).
        {
            "recommendation_id": "pending-1",
            "predicted_yield_t_ha": 4.0,
            "actual_yield_t_ha": None,
            "accepted": True,
            "matured_within_lag": False,
        },
    ]
    conn = Conn(outcomes=outcomes)
    result = await mod.process_season_closed_event(
        conn,
        event_id="evt-u02",
        tenant_id="00000000-0000-0000-0000-000000000001",
        field_id="fld-1",
        season_id="ssn-1",
    )
    evaluation = result["promotion_candidate"]["evidence"]
    assert evaluation["outcome_count"] == 2
    assert evaluation["excluded_count"] == 4
    assert evaluation["excluded_reasons"] == {
        "immature": 2,
        "non_finite_value": 1,
        "missing_actual": 1,
    }
    # السياسة تصنّف كلَّ الصفوف: الاستعلام لا يُسقِط الفارغة قبلها.
    fetch_sql = next(call[1] for call in conn.calls if call[0] == "fetch")
    assert "IS NOT NULL" not in fetch_sql
    assert evaluation["status"] == "blocked"  # اثنان < الحدّ الأدنى ٣ — لا ترشيح من قيم مبكّرة
    assert evaluation["mae_t_ha"] == 0.6  # (0.2 + 1.0) / 2 — الناضجتان فقط


def _recommendation_outcomes_columns() -> set[str]:
    """أعمدةُ الجدول كما يُعرِّفها v49 — مصدرُ الحقيقة لا الاستنتاج."""
    ddl = (ROOT / "migrations/v49_zone_key_recommendation_outcomes.sql").read_text(encoding="utf-8")
    body = ddl.split("CREATE TABLE IF NOT EXISTS recommendation_outcomes (", 1)[1].split(");", 1)[0]
    return {
        line.split()[0]
        for line in body.splitlines()
        if line.strip() and not line.strip().startswith("--")
    }


@pytest.mark.asyncio
async def test_season_learning_locks_before_the_replay_check_and_orders_by_real_columns():
    """Copilot على #1001 (مكتومتان): (أ) القفلُ الاستشاريّ قبل فحص الإعادة — تسليمان متزامنان
    كانا يريان «لا صفّ» معاً فيُصدِران الحدثَ مرّتين؛ (ب) ORDER BY بأعمدة v49 الفعليّة —
    كان `created_at,id` فيفشل كلُّ إغلاق موسم بعمود غير معرَّف."""
    mod = _load("services/sahool-platform/api/learning_feedback.py", "learning_feedback_lock")
    kw = dict(tenant_id="00000000-0000-0000-0000-000000000001", field_id="fld-1", season_id="ssn-1")

    replay = Conn(replay=True)
    result = await mod.process_season_closed_event(replay, event_id="evt-lock", **kw)
    assert result["idempotent_replay"] is True
    sqls = [call[1] for call in replay.calls]
    lock_at = next(i for i, s in enumerate(sqls) if "pg_advisory_xact_lock" in s)
    replay_check_at = next(i for i, s in enumerate(sqls) if "decision_learning_runs WHERE" in s)
    assert lock_at < replay_check_at, "فحصُ الإعادة يسبق القفل — نافذةُ إصدارٍ مزدوج"
    assert not any("emit_event" in s for s in sqls)

    fresh = Conn(outcomes=[])
    await mod.process_season_closed_event(fresh, event_id="evt-order", **kw)
    fetch_sql = next(call[1] for call in fresh.calls if call[0] == "fetch")
    order_by = fetch_sql.split("ORDER BY", 1)[1]
    referenced = set(re.findall(r"[a-z_]+", order_by))  # المعرّفات الصغيرة فقط (لا الدوالّ)
    columns = _recommendation_outcomes_columns()
    assert referenced and referenced <= columns, (referenced - columns, columns)
    assert "created_at" not in order_by and " id" not in order_by


@pytest.mark.asyncio
async def test_non_positive_minimum_outcomes_cannot_make_an_empty_season_review_ready():
    """Copilot على #1001 (مكتومة): `minimum_outcomes=0` من حمولة الحدث كان يُمرّر `enough` على
    عيّنة فارغة فيُنشئ مرشَّحاً review_ready بلا نتيجة."""
    mod = _load("services/sahool-platform/api/learning_feedback.py", "learning_feedback_min")
    kw = dict(tenant_id="00000000-0000-0000-0000-000000000001", field_id="fld-1", season_id="ssn-1")
    for bad in (0, -3, "abc", None):
        conn = Conn(outcomes=[])
        result = await mod.process_season_closed_event(
            conn, event_id=f"evt-min-{bad}", minimum_outcomes=bad, **kw
        )
        evaluation = result["evaluation"]
        assert result["status"] == "blocked", bad
        assert evaluation["minimum_outcomes"] >= 1, bad
        assert evaluation["minimum_outcomes_requested"] == bad
        assert result["promotion_candidate"]["status"] == "blocked"
    # الحدُّ الصالح لا يحمل مفتاح «المطلوب» (بصمةُ التقييم مستقرّة للمدخل السويّ).
    conn = Conn(outcomes=[])
    result = await mod.process_season_closed_event(conn, event_id="evt-min-ok", **kw)
    assert result["evaluation"]["minimum_outcomes"] == 3
    assert "minimum_outcomes_requested" not in result["evaluation"]


class _RawJsonbConn(Conn):
    """اتّصالُ asyncpg خام بلا codec: JSONB يصل **نصّاً** (كما في عامل التعلّم القانونيّ)."""

    async def fetchrow(self, sql, *args):
        self.calls.append(("fetchrow", sql, args))
        if "decision_learning_runs" in sql:
            return {
                "evaluation": '{"status": "review_ready", "outcome_count": 3}',
                "field_id": "fld-1",
                "season_id": "ssn-1",
            }
        if "season_learning_refresh_requests" in sql:
            return {"latest_learning_digest": None, "request_id": None}
        return None


@pytest.mark.asyncio
async def test_replay_decodes_jsonb_evaluation_delivered_as_text():
    """Copilot على #1001 (مكتومة): `dict(str)` كان يرفع فينكسر مسارُ الإعادة بعد أوّل إغلاق ناجح."""
    mod = _load("services/sahool-platform/api/learning_feedback.py", "learning_feedback_jsonb")
    conn = _RawJsonbConn()
    result = await mod.process_season_closed_event(
        conn,
        event_id="evt-text",
        tenant_id="00000000-0000-0000-0000-000000000001",
        field_id="fld-1",
        season_id="ssn-1",
    )
    assert result["idempotent_replay"] is True
    assert result["evaluation"] == {"status": "review_ready", "outcome_count": 3}
    assert not any("emit_event" in call[1] for call in conn.calls)


class _DigestCollisionConn(Conn):
    """إغلاقٌ ثانٍ للموسم نفسه: event_id جديد لكنّ التقييم (والبصمة) مطابق ⇒ الإدراج لا يُرجِع صفّاً."""

    async def fetchval(self, sql, *args):
        self.calls.append(("fetchval", sql, args))
        if "INSERT INTO decision_learning_runs" in sql:
            return None  # ON CONFLICT DO NOTHING RETURNING id ⇒ لا صفّ
        if "emit_event" in sql:
            return "00000000-0000-0000-0000-000000000001"
        return 0


@pytest.mark.asyncio
async def test_second_close_of_the_same_season_is_a_replay_not_a_poison_message():
    """`ON CONFLICT (tenant_id,event_id)` وحده كان يترك UNIQUE(tenant_id,learning_digest)
    يرفع على الإغلاق الثاني ⇒ NAK إلى الأبد. الهدف الآن هو البصمة نفسها ويُعاد كإعادة صامتة؛
    وتكرار event_id يُحسَم قبل الإدراج، تحت قفله، بفحص الإعادة."""
    mod = _load("services/sahool-platform/api/learning_feedback.py", "learning_feedback_digest")
    conn = _DigestCollisionConn(outcomes=[])
    result = await mod.process_season_closed_event(
        conn,
        event_id="evt-second-close",
        tenant_id="00000000-0000-0000-0000-000000000001",
        field_id="fld-1",
        season_id="ssn-1",
    )
    assert result["idempotent_replay"] is True
    assert result["replay_reason"] == "LEARNING_DIGEST_ALREADY_RECORDED"
    insert_sql = next(c[1] for c in conn.calls if "INSERT INTO decision_learning_runs" in c[1])
    conflict = insert_sql.split("ON CONFLICT", 1)[1].split("RETURNING", 1)[0]
    assert conflict.split() == ["(tenant_id,learning_digest)", "DO", "NOTHING"]
    seen = [c[1] for c in conn.calls]
    lock = next(i for i, s in enumerate(seen) if "hashtext($1)" in s and "advisory" in s)
    replay = next(i for i, s in enumerate(seen) if "WHERE event_id=$1" in s)
    assert lock < replay < seen.index(insert_sql)
    assert not any("emit_event" in c[1] for c in conn.calls)
    assert not any("governed_model_promotion_candidates" in c[1] for c in conn.calls)
