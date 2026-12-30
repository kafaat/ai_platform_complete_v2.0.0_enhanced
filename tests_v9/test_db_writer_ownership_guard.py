"""`OWNERSHIP-CONTRACT-DECLARED-BUT-NEVER-MEASURED-01` — الحارسُ يقيس ما يُعلَن.

الحارسُ يعمل خطوةً حاجبة في `ci.yml`، فهذه الاختبارات لا تُعيد فحصَ ما يفحصه —
تحرس **دلالته**: أنّ الكشف بنيويّ لا نصّيّ، وأنّ الاستثناءَ الموثَّق ليس انحرافاً،
وأنّ الراتشِت يفشل في الاتّجاهين، وأنّ عقداً غيرَ مقروءٍ يفشل صراحةً لا صفراً كاذباً.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.security]

ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = ROOT / "scripts" / "ci" / "db_writer_ownership_guard.py"

_spec = importlib.util.spec_from_file_location("db_writer_ownership_guard", _SCRIPT)
assert _spec is not None and _spec.loader is not None
MOD = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = MOD
_spec.loader.exec_module(MOD)


def _baseline() -> dict:
    return json.loads(MOD.BASELINE.read_text(encoding="utf-8"))["violations"]


# ── الشجرة الحيّة ────────────────────────────────────────────────────────────


def test_the_tree_matches_the_baseline():
    assert MOD.findings() == []


def test_direct_command_writes_remain_prohibited_after_v307(tmp_path):
    """A restored direct producer is still a violation for both M-03 tables."""
    source = tmp_path / "services/sahool-platform/store.py"
    source.parent.mkdir(parents=True)
    source.write_text(
        'OUTBOX = "INSERT INTO actuator_command_outbox DEFAULT VALUES"\n'
        'DISPATCH = "UPDATE iot_command_dispatch SET status = status"\n',
        encoding="utf-8",
    )
    violations = MOD.survey(sites=MOD.write_sites(tmp_path))
    for key in (
        "actuator_command_outbox::sahool-platform",
        "iot_command_dispatch::sahool-platform",
    ):
        assert key not in _baseline()
        assert violations[key] == ["services/sahool-platform/store.py"]


def test_the_inventory_says_what_it_does_not_claim():
    """أساسٌ يُقرأ «هذه أعطال» أسوأ من غيابه — المَعدود ليس محكوماً عليه.

    فبعضُ المداخل قد يكون **العقدُ** هو المخطئ فيها لا الكود. ولا يكفي أن أعرف
    ذلك: النصُّ نفسُه يجب أن يقوله، فمن يقرأه بعد سنةٍ لا يقرأ نيّتي.
    """
    comment = json.loads(MOD.BASELINE.read_text(encoding="utf-8"))["$comment"]
    assert "مَعدودةٌ لا محكومٌ عليها" in comment
    assert "العقدُ هو المخطئ" in comment
    assert "ينزل ولا يصعد" in comment


# ── مستودعٌ اصطناعيّ — لا يُكتَب شيء في الشجرة الحيّة (درس `probe_leak_guard`) ──


def _sandbox(tmp_path: Path, monkeypatch, *, contract: str, source: str) -> Path:
    (tmp_path / "docs" / "architecture").mkdir(parents=True, exist_ok=True)
    (tmp_path / "docs" / "architecture" / "db_ownership.yml").write_text(contract, encoding="utf-8")
    target = tmp_path / "services" / "probe-service" / "store.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")
    monkeypatch.setattr(MOD, "ROOT", tmp_path)
    monkeypatch.setattr(MOD, "CONTRACT", tmp_path / "docs/architecture/db_ownership.yml")
    monkeypatch.setattr(MOD, "BASELINE", tmp_path / "baseline.json")
    return tmp_path


def _contract(**tables: str) -> str:
    """عقدٌ يتجاوز حدَّ المئة جدولٍ الذي يفرضه `load_contract`."""
    lines = ["tables:"]
    for name, body in tables.items():
        lines.append(f"  {name}:")
        lines.extend(f"    {ln}" for ln in body.strip().splitlines())
    for i in range(120):
        lines += [f"  filler_{i}:", "    owner: x", "    writers: [x]", "    readers: []"]
    return "\n".join(lines) + "\n"


_OWNED_ELSEWHERE = _contract(
    ledger="owner: other-service\nwriters: [other-service]\nreaders: [probe-service]"
)


def test_a_write_the_contract_does_not_permit_is_caught(tmp_path, monkeypatch):
    _sandbox(
        tmp_path,
        monkeypatch,
        contract=_OWNED_ELSEWHERE,
        source='SQL = "INSERT INTO ledger (a) VALUES ($1)"\n',
    )
    assert "ledger::probe-service" in MOD.survey()


def test_a_write_the_contract_permits_is_not_caught(tmp_path, monkeypatch):
    _sandbox(
        tmp_path,
        monkeypatch,
        contract=_contract(ledger="owner: probe-service\nwriters: [probe-service]\nreaders: []"),
        source='SQL = "INSERT INTO ledger (a) VALUES ($1)"\n',
    )
    assert MOD.survey() == {}


def _legacy_scope_sandbox(tmp_path, monkeypatch):
    _sandbox(
        tmp_path,
        monkeypatch,
        contract=_OWNED_ELSEWHERE,
        source='SQL = "INSERT INTO ledger (a) VALUES ($1)"\n',
    )
    document = MOD.yaml.safe_load(MOD.CONTRACT.read_text(encoding="utf-8"))
    document["tables"]["ledger"]["legacy_write_scope"] = {
        "status": "pending_owner_cutover",
        "authorizes_writes": False,
        "evidence_scope": "python_sql_literals",
        "finding_ids": ["DATA-01"],
        "observed_operations": {"services/probe-service/store.py": {"INSERT": 1}},
        "observed_writer_sites": {"probe-service": ["services/probe-service/store.py"]},
        "closure_criteria": [
            "Route writes through the owner API with tenant-scoped retry tests.",
            "Verify the target database rejects writes by the former writer role.",
        ],
    }
    MOD.BASELINE.write_text(
        json.dumps({"violations": {"ledger::probe-service": ["services/probe-service/store.py"]}}),
        encoding="utf-8",
    )
    return document


def _save_scope_contract(document):
    MOD.CONTRACT.write_text(MOD.yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


@pytest.mark.parametrize(
    "defect",
    [
        "new_writer",
        "new_path",
        "stale_path",
        "closed_status",
        "authorizes",
        "widened_writers",
        "mirror",
        "empty_closure",
        "malformed_sites",
    ],
)
def test_legacy_write_scope_cannot_hide_growth_or_grant_permission(tmp_path, monkeypatch, defect):
    document = _legacy_scope_sandbox(tmp_path, monkeypatch)
    table = document["tables"]["ledger"]
    scope = table["legacy_write_scope"]
    if defect in {"new_writer", "new_path"}:
        path = tmp_path / (
            "services/new-writer/store.py"
            if defect == "new_writer"
            else "services/probe-service/new_path.py"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('SQL = "UPDATE ledger SET a = 1"\n', encoding="utf-8")
    elif defect == "stale_path":
        scope["observed_writer_sites"]["probe-service"].append("services/probe-service/retired.py")
    elif defect == "closed_status":
        scope["status"] = "closed"
    elif defect == "authorizes":
        scope["authorizes_writes"] = True
    elif defect == "widened_writers":
        table["writers"].append("probe-service")
    elif defect == "mirror":
        table["mirror"] = "probe-service"
    elif defect == "empty_closure":
        scope["closure_criteria"] = []
    else:
        scope["observed_writer_sites"] = []
    _save_scope_contract(document)
    assert any(p.startswith("legacy_write_scope: ledger:") for p in MOD.findings())


def test_observed_legacy_scope_does_not_remove_the_unauthorized_writer(tmp_path, monkeypatch):
    document = _legacy_scope_sandbox(tmp_path, monkeypatch)
    _save_scope_contract(document)
    assert MOD.survey() == {"ledger::probe-service": ["services/probe-service/store.py"]}
    assert not [p for p in MOD.findings() if p.startswith("legacy_write_scope:")]


def test_field_and_weather_transitions_expose_debt_without_permission_expansion():
    contract = MOD.load_contract()
    expected_owners = {
        "fields": "field-management-service",
        "field_tasks": "field-management-service",
        "weather_signals": "weather-service",
    }
    for table, owner in expected_owners.items():
        meta = contract[table]
        assert "legacy_write_scope" in meta, table
        assert meta["owner"] == owner and meta["writers"] == [owner]
        assert meta.get("mirror") is None
        assert meta["legacy_write_scope"]["authorizes_writes"] is False
    violations = MOD.survey()
    assert (
        not {"fields::sahool-platform", "weather_signals::weather-signal-engine"}
        & violations.keys()
    )
    for table, owner in expected_owners.items():
        assert set(contract[table]["legacy_write_scope"]["observed_writer_sites"]) == {owner}
    for table in ("weather_automation_locations", "weather_automation_cache"):
        assert contract[table]["owner"] == "weather-service"
        assert contract[table]["writers"] == ["weather-service"]
        assert "legacy_write_scope" not in contract[table]
        assert f"{table}::sahool-platform" not in violations
    # DATA-01 PR-2: the platform no longer writes field_tasks; the owner does.
    assert "field_tasks::sahool-platform" not in violations


def test_a_documented_interim_bridge_is_not_a_violation(tmp_path, monkeypatch):
    """الحدُّ المُعلَن حقيقيّ: `mirror` إذنٌ صريحٌ في العقد لا انحراف.

    ولولا ذلك لأدان الحارسُ خمسةَ جسورٍ انتقاليّةٍ موثَّقة (`status: interim-bridge`)
    — وحارسٌ يُنذِر كذباً يُدرَّب الناسُ على تجاهله، فيموت وهو أخضر.
    """
    _sandbox(
        tmp_path,
        monkeypatch,
        contract=_contract(
            ledger=(
                "owner: other-service\nwriters: [other-service]\n"
                "mirror: probe-service\nstatus: interim-bridge\nreaders: []"
            )
        ),
        source='SQL = "INSERT INTO ledger (a) VALUES ($1)"\n',
    )
    assert MOD.survey() == {}


def test_a_table_outside_the_contract_is_out_of_scope(tmp_path, monkeypatch):
    """لا يُدان ما لم يُعلَن عنه — وإلّا طالب الحارسُ بإعلانِ كلّ جدولٍ مؤقّت."""
    _sandbox(
        tmp_path,
        monkeypatch,
        contract=_OWNED_ELSEWHERE,
        source='SQL = "INSERT INTO scratch_table (a) VALUES ($1)"\n',
    )
    assert MOD.survey() == {}


def test_the_detection_is_structural_so_a_comment_is_never_accused(tmp_path, monkeypatch):
    """درس درسٌ مقيسٌ في #951.

    تعليقٌ يشرح **لماذا** هُجِر مسارٌ يحوي نصَّ العبارة نفسِه. فبحثٌ نصّيٌّ يجعل
    **توثيقَ الإصلاح مُبطِلاً له**. الكشفُ من شجرة البناء لا يرى التعليقات.

    **والعبارةُ المقتبَسة كاملةُ النحو عمداً** (صُحِّحت 2026-09-21): كانت مقطوعةً
    (`INSERT INTO ledger — نُقِل`)، فلمّا صار الالتقاطُ يشترط استمراراً نحويّاً
    توقّف عن اتّهامها **حتّى تحت مسحٍ نصّيّ** — فمرّ الشاهدُ أخضرَ على طفرةٍ يُفترَض
    أن تقتله، وكشفه `guard_mutation_guard`. شاهدٌ يُثبِت خاصّيّةً يجب أن يكون
    نصُّه أضعفَ نقطةٍ ممكنة لها: هنا عبارةٌ يقبلها أيُّ ماسحٍ نصّيّ بلا تردّد.
    """
    _sandbox(
        tmp_path,
        monkeypatch,
        contract=_OWNED_ELSEWHERE,
        source="# تاريخيّاً كان هنا INSERT INTO ledger (a) VALUES ($1) — نُقِل إلى مالكه\nX = 1\n",
    )
    assert MOD.survey() == {}


def test_update_and_delete_are_writes_too(tmp_path, monkeypatch):
    """حارسٌ يرى `INSERT` وحدَه يُلتَفّ عليه بإعادة صياغةٍ لا تُغيّر شيئاً."""
    for statement in ("UPDATE ledger SET a=1", "DELETE FROM ledger WHERE a=1"):
        _sandbox(
            tmp_path / statement[:6],
            monkeypatch,
            contract=_OWNED_ELSEWHERE,
            source=f'SQL = "{statement} AND b=2"\n',
        )
        assert "ledger::probe-service" in MOD.survey(), statement


# ── الكتابةُ يُعرِّفها النحوُ لا الكلمة ──────────────────────────────────────────
#
# `A-WRITE-REGEX-CAPTURES-SQL-KEYWORDS-AS-TABLES-01` (قِيس 2026-09-21): كان يكفي أن تلي
# كلمةَ `UPDATE` أيُّ لفظةٍ لتُسجَّل جدولاً، فأنتج الماسحُ ٢٤ مفتاحاً جدولُه لفظةٌ لا
# جدول — ومصنوعةٌ تقول «هذه الخدمةُ تكتب الجدول `set`» تدّعي كتابةً لا وجود لها.


def _keys(tmp_path, monkeypatch, source: str) -> dict:
    _sandbox(tmp_path, monkeypatch, contract=_OWNED_ELSEWHERE, source=source)
    return MOD.write_sites()


def test_an_upsert_clause_does_not_name_a_table_called_set(tmp_path, monkeypatch):
    """`DO UPDATE SET` ذيلُ عبارةِ `INSERT` لا رأسُ عبارةٍ — وجدولُها `ledger` وحدَه.

    هذا أكثرُ الصفوف ضجيجاً في القياس: تسعةُ مفاتيحَ جدولُها `set` من تسع خدمات.
    """
    keys = _keys(
        tmp_path,
        monkeypatch,
        'SQL = "INSERT INTO ledger (a) VALUES ($1) ON CONFLICT (a) DO UPDATE SET b = 2"\n',
    )
    assert "set::probe-service" not in keys, "لفظةُ `SET` سُجِّلت جدولاً"
    assert "ledger::probe-service" in keys, "ضاع الجدولُ الحقيقيّ مع الضجيج"


def test_a_locking_read_is_never_counted_as_a_write(tmp_path, monkeypatch):
    """`FOR UPDATE …` قراءةٌ بقفل — ادّعاؤها كتابةً يقلب معنى الصفّ رأساً على عقب.

    ومنها جاء `skip` (من `FOR UPDATE SKIP LOCKED`) و`of` (من `FOR UPDATE OF o`).
    """
    keys = _keys(
        tmp_path,
        monkeypatch,
        'SQL = "SELECT id FROM ledger ORDER BY id LIMIT 1 FOR UPDATE OF o SKIP LOCKED"\n',
    )
    assert keys == {}, f"قراءةٌ بقفلٍ سُجِّلت كتابةً: {sorted(keys)}"


def test_english_prose_naming_a_statement_is_not_a_write_site(tmp_path, monkeypatch):
    """نثرُ التوثيق ليس SQL — ومنه جاء `the` و`to` و`a` و`one` و`must`.

    الماسحُ يلتقط **كلّ** سلسلةٍ طولُها ≥ `_MIN_SQL_LEN`، وفيها الـdocstrings. فبلا
    شرطِ استمرارٍ نحويّ يصير كلُّ سطرِ شرحٍ يذكر عبارةً موضعَ كتابةٍ مُدَّعى.
    """
    keys = _keys(
        tmp_path,
        monkeypatch,
        '"""Derive measured truth and update the water ledger idempotently.\n\n'
        "Under FORCE RLS, revoking INSERT/UPDATE/DELETE from the platform role is\n"
        "the complementary enforcement; INSERT INTO ledger was moved to its owner.\n"
        '"""\n',
    )
    assert keys == {}, f"نثرٌ سُجِّل مواضعَ كتابة: {sorted(keys)}"


#: صياغاتُ الكتابة التي يقبلها PostgreSQL — كلُّها يجب أن تبقى مرصودة.
_WRITE_FORMS = {
    "insert_columns": "INSERT INTO ledger (a) VALUES ($1)",
    "insert_values_only": "INSERT INTO ledger VALUES ($1)",
    "insert_only_keyword": "INSERT INTO ONLY ledger (a) VALUES ($1)",
    "insert_default_values": "INSERT INTO ledger DEFAULT VALUES",
    "insert_upsert_alias": (
        "INSERT INTO ledger AS l (a) VALUES ($1) ON CONFLICT (a) DO UPDATE SET b = 1"
    ),
    "insert_from_select": "INSERT INTO ledger (a, b)\n  SELECT x, y FROM src",
    "update_plain": "UPDATE ledger SET a = 1",
    "update_only_keyword": "UPDATE ONLY ledger SET a = 1",
    "update_alias_as": "UPDATE ledger AS l SET a = 1",
    "update_alias_bare": "UPDATE ledger l SET a = 1",
    "update_multiline": "UPDATE ledger\n   SET a = 1\n WHERE b = 2",
    "delete_bare": "DELETE FROM ledger\n",
    "delete_semicolon": "DELETE FROM ledger;",
    "delete_where": "DELETE FROM ledger WHERE a = 1",
    "delete_only_keyword": "DELETE FROM ONLY ledger WHERE a = 1",
    "delete_alias_as": "DELETE FROM ledger AS l WHERE a = 1",
    "delete_alias_bare": "DELETE FROM ledger l WHERE a = 1",
    "delete_using": "DELETE FROM ledger USING other WHERE a = 1",
    "delete_returning": "DELETE FROM ledger RETURNING id",
    "delete_in_cte": "WITH d AS (DELETE FROM ledger RETURNING id) SELECT * FROM d",
}


@pytest.mark.parametrize("statement", _WRITE_FORMS.values(), ids=_WRITE_FORMS.keys())
def test_every_real_write_form_is_still_captured(tmp_path, monkeypatch, statement):
    """**الشاهدُ الإيجابيّ — وبدونه يصير الشدُّ عمًى بثوبِ دقّة.**

    ماسحٌ لا يرى إلّا أبسطَ صياغةٍ يُلتَفّ عليه بكنيةٍ أو بـ`ONLY` أو بـCTE، ويُقرأ
    مع ذلك تغطيةً. فكلُّ صياغةٍ يقبلها PostgreSQL يجب أن تبقى موضعَ كتابةٍ مرصوداً.
    """
    keys = _keys(tmp_path, monkeypatch, f'SQL = """{statement}"""\n')
    assert "ledger::probe-service" in keys, f"صياغةُ كتابةٍ مشروعةٌ سقطت: {statement!r}"


def test_no_measured_table_in_the_live_tree_is_a_bare_sql_keyword():
    """**على الشجرة الحيّة لا في صندوقٍ** — الانحدارُ يُقاس حيث وقع العطل.

    قبل الشدّ (`0606bb67`): ٢٧٩ مفتاحاً منها ٢٤ لفظةً لا جدول. بعده: ٢٥٥، والفاقدُ
    كلُّه لفظات، والمكتسَبُ صفر، و`survey()` ثابتٌ عند ٧١ — الشدُّ لم يُسقِط كتابةً.
    """
    keywords = {
        "set",
        "on",
        "of",
        "or",
        "skip",
        "the",
        "to",
        "a",
        "an",
        "one",
        "must",
        "from",
        "where",
        "values",
        "select",
        "conflict",
        "returning",
        "using",
        "only",
        "locked",
        "nothing",
    }
    offenders = sorted(k for k in MOD.write_sites() if k.split("::", 1)[0] in keywords)
    assert offenders == [], f"لفظاتٌ سُجِّلت جداولَ يكتبها خدمات: {offenders}"


def test_the_scanner_declares_the_prose_it_still_cannot_tell_apart():
    """حدُّ صدقٍ مُعلَن: النثرُ الذي يُحاكي النحوَ حرفاً بحرف ما يزال يمرّ.

    شدٌّ يُقدَّم «حلّاً» وهو تضييقٌ يُنتِج الثقةَ التي أنتجها الضجيجُ من قبل.
    """
    source = _SCRIPT.read_text(encoding="utf-8")
    assert "يُضيّق البابَ ولا يُغلِقه" in source
    assert "A-WRITE-REGEX-CAPTURES-SQL-KEYWORDS-AS-TABLES-01" in source


def test_sqlite_only_file_is_outside_postgres_ownership_contract(tmp_path, monkeypatch):
    _sandbox(
        tmp_path,
        monkeypatch,
        contract=_OWNED_ELSEWHERE,
        source='import sqlite3\nSQL = "INSERT INTO ledger (a) VALUES (?)"\n',
    )
    assert MOD.write_sites() == {}
    assert MOD.survey() == {}


def test_postgres_import_remains_in_scope(tmp_path, monkeypatch):
    _sandbox(
        tmp_path,
        monkeypatch,
        contract=_OWNED_ELSEWHERE,
        source='import asyncpg\nSQL = "INSERT INTO ledger (a) VALUES ($1)"\n',
    )
    assert "ledger::probe-service" in MOD.survey()


def test_unknown_backend_remains_in_scope_fail_closed(tmp_path, monkeypatch):
    """Connection injection / helper imports are unknown, never an exemption."""
    _sandbox(
        tmp_path,
        monkeypatch,
        contract=_OWNED_ELSEWHERE,
        source='SQL = "INSERT INTO ledger (a) VALUES ($1)"\n',
    )
    assert "ledger::probe-service" in MOD.survey()


def test_sqlite_and_postgres_import_is_not_exempt(tmp_path, monkeypatch):
    """Positive SQLite evidence excludes only SQLite-only files."""
    _sandbox(
        tmp_path,
        monkeypatch,
        contract=_OWNED_ELSEWHERE,
        source='import sqlite3\nimport asyncpg\nSQL = "INSERT INTO ledger (a) VALUES ($1)"\n',
    )
    assert "ledger::probe-service" in MOD.survey()


# ── الراتشِت ────────────────────────────────────────────────────────────────


def test_the_ratchet_fails_in_both_directions(tmp_path, monkeypatch):
    """درس `AN-EXEMPTION-LIST-WITH-NO-DESCENDING-CEILING-01`.

    مخالفةٌ جديدة تُحمِّر — وكذلك **مدخلٌ بائتٌ لم يعد منحرفاً**. إعفاءٌ بلا سقفٍ
    نازل ليس ديناً مؤجَّلاً بل شطبٌ صامت.
    """
    root = _sandbox(
        tmp_path,
        monkeypatch,
        contract=_OWNED_ELSEWHERE,
        source='SQL = "INSERT INTO ledger (a) VALUES ($1)"\n',
    )
    base = root / "baseline.json"

    base.write_text(json.dumps({"violations": {}}), encoding="utf-8")
    assert any(f.startswith("مخالفةٌ جديدة") for f in MOD.findings())

    base.write_text(
        json.dumps({"violations": {"ledger::probe-service": ["x"], "ghost::gone": ["y"]}}),
        encoding="utf-8",
    )
    assert any(f.startswith("مدخلٌ بائت") for f in MOD.findings())


# ── الحارسُ يحرس نفسَه ──────────────────────────────────────────────────────


def test_an_unreadable_contract_fails_loudly_instead_of_passing_zero(tmp_path, monkeypatch):
    """**ثغرةٌ قِيست لا فُرِضت.** أوّلُ صياغةٍ لهذا الحارس قرأت جذرَ YAML بدل
    `tables`، فصار كلُّ جدولٍ «غيرَ مُصرَّحٍ عنه» وأبلغ **صفرَ مخالفات** على شجرةٍ
    تحمل خمساً وسبعين. حارسٌ يمرّ صفراً كاذباً أسوأُ من غيابه: يُقرَأ ضماناً
    ويُسجَّل تغطية.
    """
    empty = tmp_path / "empty.yml"
    empty.write_text("tables: {}\n", encoding="utf-8")
    monkeypatch.setattr(MOD, "CONTRACT", empty)
    with pytest.raises(SystemExit) as exc:
        MOD.load_contract()
    assert "OWNERSHIP_CONTRACT_UNREADABLE" in str(exc.value)


# ── هويّةُ الخدمة هي اسمُها في compose لا اسمُ مجلّدها ─────────────────────────


def test_a_directory_deployed_under_another_service_name_is_measured_under_that_name(
    tmp_path, monkeypatch
):
    """**المالكُ نفسُه كان يُدان بالكتابة إلى جداوله.**

    `services/odoo-bridge/` يُبنى خدمةً باسم `sahool-erp-bridge`، والعقدُ وخريطةُ الاستخراج
    يسمّيانها `erp-bridge`. فالماسحُ الذي يشتقّ الهويّةَ من المجلّد كان يقيس كاتباً اسمُه
    `odoo-bridge` لا يعرفه العقدُ، فسجّل مالكَ `odoo_sync_log` مخالفاً فيه (مدخلان في
    الأساس حتّى 2026-09-21). الربطُ يُعيد الكتابةَ إلى صاحبها لا يُعفيها.
    """
    _sandbox(
        tmp_path,
        monkeypatch,
        contract=_contract(odoo_sync_log="owner: erp-bridge\nwriters: [erp-bridge]\nreaders: []"),
        source="x = 1\n",
    )
    target = tmp_path / "services" / "odoo-bridge" / "erp_runtime.py"
    target.parent.mkdir(parents=True)
    target.write_text('SQL = "INSERT INTO odoo_sync_log (a) VALUES ($1)"\n', encoding="utf-8")
    assert "odoo_sync_log::erp-bridge" in MOD.write_sites()
    assert "odoo_sync_log::odoo-bridge" not in MOD.write_sites()
    assert MOD.survey() == {}


def test_the_directory_identity_map_is_backed_by_compose():
    """لا اسمٌ في الربط بلا كتلة compose تبنيه من ذلك المجلّد — وإلّا صار الربطُ إعفاءً بيد."""
    import yaml

    compose = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))
    assert MOD._DIRECTORY_IDENTITY, "الربطُ فارغ — الاختبارُ لا يقيس شيئاً"
    for directory, identity in MOD._DIRECTORY_IDENTITY.items():
        service = compose["services"].get(f"sahool-{identity}")
        assert service, (
            f"لا خدمةَ `sahool-{identity}` في compose تُسند الربط {directory} ⇒ {identity}"
        )
        dockerfile = (service.get("build") or {}).get("dockerfile")
        assert dockerfile == f"services/{directory}/Dockerfile", (
            f"`sahool-{identity}` لا يُبنى من `services/{directory}/` بل من {dockerfile!r}"
        )


# ── جهةُ القراءة: `readers` المُعلَنون مقابل القراءة المقيسة ──────────────────────
#
# العقدُ يعلن القرّاءَ أيضاً، وكان الحارسُ يقيس الكتابةَ وحدها. وشقُّ M-03 الأوّل قراءةٌ:
# `actuator_command_outbox` يُكتَب ولا قارئ له، و`sahool-platform` مُعلَنٌ قارئَه وهو كاتبُه.

_NO_READERS = _contract(ledger="owner: other-service\nwriters: [other-service]\nreaders: []")


def _reads(tmp_path, monkeypatch, *, contract: str, source: str) -> dict:
    _sandbox(tmp_path, monkeypatch, contract=contract, source=source)
    return MOD.read_survey()


def test_a_read_the_contract_does_not_permit_is_caught(tmp_path, monkeypatch):
    survey = _reads(
        tmp_path,
        monkeypatch,
        contract=_NO_READERS,
        source='SQL = "SELECT a FROM ledger WHERE b = $1"\n',
    )
    assert survey["undeclared"] == {"ledger::probe-service": ["services/probe-service/store.py"]}


@pytest.mark.parametrize(
    "declaration",
    [
        "owner: probe-service\nwriters: [probe-service]\nreaders: []",
        "owner: other-service\nwriters: [other-service, probe-service]\nreaders: []",
        "owner: other-service\nwriters: [other-service]\nreaders: [probe-service]",
        'owner: other-service\nwriters: [other-service]\nreaders: ["*"]',
        "owner: other-service\nwriters: [other-service]\nmirror: probe-service\nreaders: []",
    ],
    ids=["owner", "writer", "reader", "wildcard", "mirror"],
)
def test_every_declared_permission_to_read_is_honoured(tmp_path, monkeypatch, declaration):
    """قراءةٌ أذن بها العقدُ بأيّ وجهٍ ليست مخالفة — وإلّا أنذر الحارسُ كذباً على كلّ قارئٍ مُعلَن."""
    survey = _reads(
        tmp_path,
        monkeypatch,
        contract=_contract(ledger=declaration),
        source='SQL = "SELECT a FROM ledger WHERE b = $1"\n',
    )
    assert survey["undeclared"] == {}


def test_a_declared_reader_that_only_writes_is_the_m03_shape(tmp_path, monkeypatch):
    """الشكلُ الذي كشفه فحصٌ يدويّ: قارئٌ مُعلَنٌ يكتب ولا يقرأ، والجدولُ بلا قارئٍ أصلاً."""
    survey = _reads(
        tmp_path,
        monkeypatch,
        contract=_OWNED_ELSEWHERE,
        source='SQL = "INSERT INTO ledger (a) VALUES ($1)"\n',
    )
    assert "ledger::probe-service" in survey["declared_reader_unobserved"]
    assert survey["written_never_read"] == {
        "ledger": {"measured_writers": ["probe-service"], "table_name_value_sites": []}
    }


def test_a_reader_declared_by_directory_name_is_measured_under_its_compose_identity(
    tmp_path, monkeypatch
):
    """العقدُ يسمّي قارئاً `odoo-bridge` (اسمَ المجلّد) والماسحُ يقيسه `erp-bridge` — هويّةٌ واحدة."""
    _sandbox(
        tmp_path,
        monkeypatch,
        contract=_contract(
            ledger="owner: other-service\nwriters: [other-service]\nreaders: [odoo-bridge]"
        ),
        source="x = 1\n",
    )
    target = tmp_path / "services" / "odoo-bridge" / "reader.py"
    target.parent.mkdir(parents=True)
    target.write_text('SQL = "SELECT a FROM ledger WHERE b = $1"\n', encoding="utf-8")
    survey = MOD.read_survey()
    assert survey["undeclared"] == {}
    assert survey["declared_reader_unobserved"] == []


#: صياغاتُ القراءة التي يقبلها PostgreSQL — كلُّها يجب أن تبقى مرصودة.
_READ_FORMS = {
    "select": "SELECT a FROM ledger WHERE b = $1",
    "join": "SELECT o.a FROM other o JOIN ledger l ON l.id = o.id",
    "left_join_only_alias": "SELECT 1 FROM other o\n LEFT JOIN ONLY ledger AS l ON true",
    "schema_qualified": "SELECT a FROM public.ledger",
    "quoted": 'SELECT a FROM "ledger"',
    "update_from": "UPDATE other SET a = l.a FROM ledger l WHERE l.id = other.id",
    "insert_select": "INSERT INTO other (a) SELECT a FROM ledger",
    "locking_read": "SELECT id FROM ledger ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED",
}


@pytest.mark.parametrize("statement", _READ_FORMS.values(), ids=_READ_FORMS.keys())
def test_every_real_read_form_is_captured(tmp_path, monkeypatch, statement):
    """الشاهدُ الإيجابيّ: قراءةٌ يقبلها PostgreSQL ولا يراها الماسح تُقرأ «لا قارئ» كاذبة."""
    survey = _reads(
        # `'''` لا `"""`: صياغةُ `"ledger"` تُغلِق `"""` قبل أوانها فيسقط الملفُّ خطأَ صياغة.
        tmp_path,
        monkeypatch,
        contract=_NO_READERS,
        source=f"SQL = '''{statement}'''\n",
    )
    assert "ledger::probe-service" in survey["undeclared"], statement


def test_a_select_split_by_an_fstring_is_still_one_read(tmp_path, monkeypatch):
    """`f"SELECT {cols} FROM ledger"` تنقسم في شجرة البناء: `SELECT ` و` FROM ledger`.

    قراءةُ الأجزاء وحدَها تفصل `FROM ledger` عن رأس عبارته فتُسقِطها — قِيس على الشجرة:
    `custody_chain_events` يُقرأ هكذا في `harvest_traceability.py`.
    """
    survey = _reads(
        tmp_path,
        monkeypatch,
        contract=_NO_READERS,
        source='COLS = "a, b"\nSQL = f"SELECT {COLS} FROM ledger WHERE b = $1"\n',
    )
    assert "ledger::probe-service" in survey["undeclared"]


@pytest.mark.parametrize(
    "source",
    [
        'SQL = "DELETE FROM ledger WHERE a = 1 RETURNING id"\n',
        'SQL = "SELECT a IS DISTINCT FROM ledger FROM other"\n',
        '"""Rows from ledger are reconciled nightly by the owner service."""\n',
        'SQL = "SELECT a FROM ledger_history(1)"\n',
    ],
    ids=["delete_is_a_write", "distinct_from", "prose", "function_call"],
)
def test_what_only_looks_like_a_read_is_not_one(tmp_path, monkeypatch, source):
    contract = _contract(
        ledger="owner: other-service\nwriters: [other-service]\nreaders: []",
        ledger_history="owner: other-service\nwriters: [other-service]\nreaders: []",
    )
    survey = _reads(tmp_path, monkeypatch, contract=contract, source=source)
    assert survey["undeclared"] == {}, source


def test_a_runtime_table_name_is_counted_blind_not_read(tmp_path, monkeypatch):
    """حدُّ العمى مقيسٌ لا مذكور: جدولٌ يُركَّب وقتَ التشغيل لا يُدَّعى مقروءاً ولا يُبتلَع.

    واسمُ الجدول قيمةً في شيفرة الخدمة يُرفَق بصفّ «يُكتَب ولا يُقرأ» — فهو «لم يُرصَد»
    لا «لا قارئ» (هكذا يُطالَب `iot_command_dispatch` على الشجرة). ورسالةُ السجلّ بحروفٍ
    صغيرة ليست SQL فلا تُعدّ.
    """
    survey = _reads(
        tmp_path,
        monkeypatch,
        contract=_NO_READERS,
        source=(
            'W = "INSERT INTO ledger (a) VALUES ($1)"\n'
            'TABLE = "ledger"\n'
            "def q(t):\n"
            '    return f"SELECT a FROM {t} WHERE b = $1"\n'
            'LOG = f"failed to read from {TABLE}"\n'
        ),
    )
    assert survey["dynamic_table_sql_sites"] == {"services/probe-service/store.py": 1}
    assert survey["undeclared"] == {}
    assert survey["written_never_read"]["ledger"]["table_name_value_sites"] == [
        "services/probe-service/store.py"
    ]


def test_the_read_ratchet_fails_in_both_directions(tmp_path, monkeypatch):
    """كلُّ مجموعةٍ تُحمِّر بمدخلٍ جديد **وبمدخلٍ بائت** — وحدُّ العمى بأيّ تغيّر."""
    root = _sandbox(
        tmp_path,
        monkeypatch,
        contract=_OWNED_ELSEWHERE,
        source='SQL = "INSERT INTO ledger (a) VALUES ($1)"\n',
    )
    base = root / "baseline.json"
    empty = {
        "undeclared": {},
        "declared_reader_unobserved": [],
        "written_never_read": {},
        "dynamic_table_sql_sites": {},
    }
    base.write_text(json.dumps({"violations": {}, "reads": empty}), encoding="utf-8")
    grew = MOD.read_findings()
    assert any(f.endswith(": ledger::probe-service") for f in grew), grew
    assert any(f.endswith(": ledger") for f in grew), grew

    ghosts = {
        "undeclared": {"ghost::gone": ["x"]},
        "declared_reader_unobserved": ["ledger::probe-service", "ghost::gone"],
        "written_never_read": {"ledger": {}, "ghost": {}},
        "dynamic_table_sql_sites": {"gone.py": 1},
    }
    base.write_text(json.dumps({"violations": {}, "reads": ghosts}), encoding="utf-8")
    shrank = MOD.read_findings()
    assert sum(f.endswith(("ghost::gone", ": ghost")) for f in shrank) == 3, shrank
    assert any("حدُّ العمى" in f for f in shrank), shrank

    base.write_text(json.dumps({"violations": {}}), encoding="utf-8")
    assert MOD.read_findings() == ["قياسُ القراءة غائبٌ عن الأساس (`reads`) — أعِد --generate"]


def test_m03_producer_receipts_are_reads_and_worker_dynamic_sql_remains_visible():
    reads = json.loads(MOD.BASELINE.read_text(encoding="utf-8"))["reads"]
    for table in ("actuator_command_outbox", "iot_command_dispatch"):
        assert table + "::sahool-platform" not in reads["declared_reader_unobserved"]
        assert table not in reads["written_never_read"]
        # The scanner cannot see inside the SQL owner routines.
        assert reads["read_never_written"][table]["measured_readers"] == ["sahool-platform"]
    workers = "services/sahool-platform/api/phase_runtime_workers.py"
    assert workers in reads["read_never_written"]["iot_command_dispatch"]["table_name_value_sites"]
    assert workers in reads["dynamic_table_sql_sites"]


# ── W4-07: «يُقرأ ولا يُكتب» · «بلا مرجع» · «كاتبٌ مُعلَنٌ لا يكتب» ─────────────────


def test_a_table_read_with_no_writer_is_read_never_written_until_a_writer_appears(
    tmp_path, monkeypatch
):
    """الشكلُ الذي لم يكن يُرى: قراءةُ المالك مأذونة، ولا كتابةَ تُخالَف، و`written_never_read`
    يشترط كاتباً — فجدولٌ يُقرأ ولا كاتبَ له كان يمرّ من كلّ فحص."""
    read_only = 'SQL = "SELECT a FROM ledger WHERE b = $1"\n'
    contract = _contract(ledger="owner: probe-service\nwriters: [probe-service]\nreaders: []")
    survey = _reads(tmp_path, monkeypatch, contract=contract, source=read_only)
    assert survey["read_never_written"] == {
        "ledger": {"measured_readers": ["probe-service"], "table_name_value_sites": []}
    }
    assert "ledger" not in survey["unreferenced"]

    written = read_only + 'W = "INSERT INTO ledger (a) VALUES ($1)"\n'
    survey = _reads(tmp_path, monkeypatch, contract=contract, source=written)
    assert "ledger" not in survey["read_never_written"]


def test_a_contract_table_with_no_read_and_no_write_is_unreferenced(tmp_path, monkeypatch):
    contract = _contract(
        ledger="owner: probe-service\nwriters: [probe-service]\nreaders: []",
        journal="owner: probe-service\nwriters: [probe-service]\nreaders: []",
    )
    survey = _reads(
        tmp_path,
        monkeypatch,
        contract=contract,
        source='SQL = "SELECT a FROM ledger WHERE b = $1"\n',
    )
    assert "journal" in survey["unreferenced"]
    assert "ledger" not in survey["unreferenced"]


def test_a_declared_writer_that_never_writes_is_reported_and_does_not_block(tmp_path, monkeypatch):
    """مُبلَّغٌ لا حاجب (قرار المراجعة): يُخزَّن ويُطبَع عدُّه، ولا يُحمِّر الفحص."""
    root = _sandbox(
        tmp_path,
        monkeypatch,
        contract=_contract(ledger="owner: other-service\nwriters: [other-service]\nreaders: ['*']"),
        source='SQL = "SELECT a FROM ledger WHERE b = $1"\n',
    )
    survey = MOD.read_survey()
    assert "ledger::other-service" in survey["declared_writer_unobserved"]
    stored = dict(survey, declared_writer_unobserved=[])
    (root / "baseline.json").write_text(
        json.dumps({"violations": {}, "reads": stored}), encoding="utf-8"
    )
    assert MOD.read_findings() == []
    assert "declared_writer_unobserved=1 (report-only)" in MOD.read_coverage(survey, {})


def test_the_w4_07_read_sets_ratchet_in_both_directions(tmp_path, monkeypatch):
    root = _sandbox(
        tmp_path,
        monkeypatch,
        contract=_contract(ledger="owner: probe-service\nwriters: [probe-service]\nreaders: []"),
        source='SQL = "SELECT a FROM ledger WHERE b = $1"\n',
    )
    current = MOD.read_survey()
    base = root / "baseline.json"

    grew = dict(current, read_never_written={}, unreferenced=[])
    base.write_text(json.dumps({"violations": {}, "reads": grew}), encoding="utf-8")
    found = MOD.read_findings()
    assert "جدولٌ جديدٌ يُقرأ ولا كاتبَ له: ledger" in found, found
    assert "جدولٌ جديدٌ في العقد بلا قراءةٍ ولا كتابة: filler_0" in found, found

    stale = dict(
        current,
        read_never_written={**current["read_never_written"], "ghost": {}},
        unreferenced=[*current["unreferenced"], "ghost"],
    )
    base.write_text(json.dumps({"violations": {}, "reads": stale}), encoding="utf-8")
    found = MOD.read_findings()
    assert "جدولٌ في الأساس صار له كاتبٌ أو لم يعد يُقرأ — احذفه: ghost" in found, found
    assert "جدولٌ في الأساس صار مُشاراً إليه أو خرج من العقد — احذفه: ghost" in found, found


def test_crop_root_policies_is_read_never_written_until_w1_05_lands_a_writer():
    """قبولُ W4-07: الحارسُ يلتقط `crop_root_policies` على main قبل W1-05.

    يُقرأ في `canonical_root_zone_profile.py` ولا كاتبَ له إلّا اختبار، فكلُّ طلبٍ يعود
    `validated_crop_root_policy_missing`. **ويقلب نفسَه:** حين يضع W1-05 كاتباً محكوماً يخرج
    الجدولُ من المجموعة — والاختبارُ يشترط ذلك صراحةً كي لا يبقى فيها صامتاً بعد وجود الكاتب.
    """
    sites = MOD.write_sites()
    has_writer = any(key.startswith("crop_root_policies::") for key in sites)
    survey = MOD.read_survey(sites=sites)
    stored = json.loads(MOD.BASELINE.read_text(encoding="utf-8"))["reads"]
    if has_writer:
        assert "crop_root_policies" not in survey["read_never_written"]
        assert "crop_root_policies" not in stored["read_never_written"]
    else:
        assert survey["read_never_written"]["crop_root_policies"]["measured_readers"] == [
            "sahool-platform"
        ]
        assert "crop_root_policies" in stored["read_never_written"]


@pytest.mark.parametrize("change", ["duplicate", "replace", "missing", "boolean", "stale"])
def test_operation_drift_in_known_file(tmp_path, monkeypatch, change):
    document = _legacy_scope_sandbox(tmp_path, monkeypatch)
    scope = document["tables"]["ledger"]["legacy_write_scope"]
    path = "services/probe-service/store.py"
    source = tmp_path / path
    if change == "duplicate":
        source.write_text(source.read_text(encoding="utf-8") * 2, encoding="utf-8")
    elif change == "replace":
        source.write_text('SQL = "DELETE FROM ledger WHERE a = 1"', encoding="utf-8")
    elif change == "missing":
        del scope["observed_operations"]
    elif change == "boolean":
        scope["observed_operations"][path]["INSERT"] = True
    else:
        scope["observed_operations"][path]["INSERT"] = 2
    _save_scope_contract(document)
    assert MOD.write_sites() == {"ledger::probe-service": [path]}
    assert any("operation" in p for p in MOD.legacy_scope_findings())


def test_transition_operations_stay_in_reviewed_callables():
    """Detect same-file moves which leave the table/verb count unchanged.

    These are regression expectations, never permissions. Drop each legacy
    expectation on cutover together with its observed site in db_ownership.
    """
    import ast

    actual = []
    for table, meta in MOD.load_contract().items():
        scope = meta.get("legacy_write_scope")
        if not scope:
            continue
        for path in scope["observed_operations"]:
            rel = Path(path)
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
            parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
            for literal in ast.walk(tree):
                if not isinstance(literal, ast.Constant) or not isinstance(literal.value, str):
                    continue
                for key, verb in MOD._write_operations(rel, literal):
                    if key.split("::")[0] != table:
                        continue
                    node = literal
                    while node in parents and not isinstance(
                        node, (ast.FunctionDef, ast.AsyncFunctionDef)
                    ):
                        node = parents[node]
                    actual.append((table, verb, getattr(node, "name", "module")))
    assert sorted(actual) == sorted(
        [
            ("fields", "INSERT", "create_field"),
            ("fields", "DELETE", "delete_field"),
            ("fields", "UPDATE", "versioned_update"),
            ("fields", "UPDATE", "replace_geometry"),
            ("field_tasks", "INSERT", "store_create"),
            ("field_tasks", "INSERT", "assign_pin_inspection"),
            ("field_tasks", "UPDATE", "_transition"),
            # DATA-01 PR-2 (ADR-0044): the platform's three writes moved to the owner's task
            # authority (fm_task_authority.store_create and _update_sql).
            ("field_tasks", "INSERT", "store_create"),
            ("field_tasks", "UPDATE", "_update_sql"),
            ("weather_signals", "DELETE", "replace"),
            ("weather_signals", "DELETE", "replace"),
            ("weather_signals", "INSERT", "replace"),
        ]
    )


def test_findings_reads_source_once_and_detects_changes_on_next_invocation(tmp_path, monkeypatch):
    root = _sandbox(
        tmp_path,
        monkeypatch,
        contract=_OWNED_ELSEWHERE,
        source='SQL = "INSERT INTO ledger (a) VALUES ($1)"\n',
    )
    monkeypatch.setattr(MOD, "TRIAGE", root / "triage.json")
    MOD.generate()
    original = MOD._python_sources
    scans = []

    def counted(base):
        scans.append(base)
        yield from original(base)

    monkeypatch.setattr(MOD, "_python_sources", counted)
    assert MOD.findings() == []
    assert len(scans) == 1, "one ownership decision must share one source pass"
    scans.clear()
    (root / "services/probe-service/store.py").write_text(
        'SQL = "SELECT * FROM ledger"\n', encoding="utf-8"
    )
    assert MOD.findings(), "a second invocation must not reuse stale source evidence"
    assert len(scans) == 1


def test_snapshot_matches_standalone_scanners_for_all_evidence(tmp_path, monkeypatch):
    root = _sandbox(
        tmp_path,
        monkeypatch,
        contract=_OWNED_ELSEWHERE,
        source=(
            "import asyncpg\n"
            'QUERY = "SELECT * FROM ledger"\n'
            'UPDATE = "UPDATE ledger SET a=1"\n'
            'NAME = "ledger"\n'
            'DYNAMIC = f"SELECT * FROM {table}"\n'
        ),
    )
    service = root / "services/probe-service"
    (service / "a_sqlite.py").write_text(
        'import sqlite3\nSQL = "INSERT INTO ledger (a) VALUES (1)"\n', encoding="utf-8"
    )
    (service / "b_sqlite.py").write_text(
        'import aiosqlite\nSQL = "INSERT INTO ledger (a) VALUES (2)"\n', encoding="utf-8"
    )
    (service / "mixed.py").write_text(
        'import sqlite3, asyncpg\nSQL = "DELETE FROM ledger WHERE a=2"\n', encoding="utf-8"
    )
    contract = MOD.load_contract()
    sites, counts, excluded, raw_reads = MOD._scan_snapshot(root, contract)
    assert (sites, counts) == MOD._write_inventory(root)
    assert excluded == MOD.excluded_write_sites(root, contract)
    assert raw_reads == MOD.read_scan(root, contract)
    assert MOD.read_survey(root, contract, sites, scan=raw_reads) == MOD.read_survey(
        root, contract, sites
    )
    assert sites["ledger::probe-service"] == [
        "services/probe-service/mixed.py",
        "services/probe-service/store.py",
    ]
    assert len(excluded["ledger::probe-service"]["files"]) == 2


def test_generate_shares_one_source_pass(tmp_path, monkeypatch):
    root = _sandbox(
        tmp_path,
        monkeypatch,
        contract=_OWNED_ELSEWHERE,
        source='SQL = "INSERT INTO ledger (a) VALUES ($1)"\n',
    )
    monkeypatch.setattr(MOD, "TRIAGE", root / "triage.json")
    original = MOD._python_sources
    scans = []

    def counted(base):
        scans.append(base)
        yield from original(base)

    monkeypatch.setattr(MOD, "_python_sources", counted)
    MOD.generate()
    assert len(scans) == 1
    assert json.loads(MOD.BASELINE.read_text(encoding="utf-8"))["violation_count"] == 1
    assert json.loads(MOD.TRIAGE.read_text(encoding="utf-8"))["counts"]["total"] == 1


def test_snapshot_indexes_relevant_nodes_once_per_file(tmp_path, monkeypatch):
    root = _sandbox(
        tmp_path,
        monkeypatch,
        contract=_OWNED_ELSEWHERE,
        source=(
            "import asyncpg\n"
            'WRITE = "UPDATE ledger SET a=1"\n'
            'READ = f"SELECT {cols:{width}} FROM ledger"\n'
            'DYNAMIC = f"SELECT * FROM {table}"\n'
            'NAME = "ledger"\n'
        ),
    )
    original_walk = MOD.ast.walk
    module_walks = []

    def counted(node):
        if isinstance(node, MOD.ast.Module):
            module_walks.append(node)
        yield from original_walk(node)

    monkeypatch.setattr(MOD.ast, "walk", counted)
    contract = MOD.load_contract()
    sites, counts, excluded, (reads, dynamic, named) = MOD._scan_snapshot(root, contract)
    assert len(module_walks) == 1, "one full module traversal per parsed source"
    path = "services/probe-service/store.py"
    assert sites == {"ledger::probe-service": [path]}
    assert counts == {"ledger": {path: {"UPDATE": 1}}}
    assert excluded == {}
    assert reads == {"ledger::probe-service": [path]}
    assert dynamic == {path: 1}
    assert named == {"ledger": [path]}


@pytest.mark.parametrize(
    "imports,seen",
    [
        ("from sqlite3 import connect", False),
        ("from aiosqlite import connect", False),
        ("from psycopg.rows import dict_row", True),
        ("from sqlite3 import connect\nfrom asyncpg import Connection", True),
        ("from . import sqlite3", True),
    ],
)
def test_an_import_from_a_driver_names_its_backend(tmp_path, monkeypatch, imports, seen):
    root = _sandbox(
        tmp_path,
        monkeypatch,
        contract=_OWNED_ELSEWHERE,
        source=f'{imports}\nWRITE = "UPDATE ledger SET a=1"\n',
    )
    sites, _, excluded, _ = MOD._scan_snapshot(root, MOD.load_contract())
    assert (bool(sites), bool(excluded)) == (seen, not seen)


def test_p0_exclusive_writers_cover_water_and_execution():
    assert MOD._EXCLUSIVE_WRITERS.keys() <= MOD.load_contract().keys()


def test_p0_even_a_declared_second_water_writer_is_rejected(tmp_path, monkeypatch):
    _sandbox(
        tmp_path,
        monkeypatch,
        contract=_contract(
            irrigation_water_sources=(
                "owner: sahool-platform\nwriters: [sahool-platform, probe-service]\nreaders: []"
            )
        ),
        source='SQL = "DELETE FROM irrigation_water_sources"\n',
    )
    with pytest.raises(SystemExit, match="EXCLUSIVE_WRITER_REQUIRED: irrigation_water_sources"):
        MOD.load_contract()
