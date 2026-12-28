"""حارس ركيزة وكيل الذكاء الزراعيّ (V55 — Agricultural Agent Harness).

يفرض سلامة العقود الخلفيّة للركيزة:
- سجلّ الأدوات مُحكَم (خطورة/قدرة قانونيّة، العالية تحتاج موافقة، المُعدِّلة ليست low).
- مصفوفة القدرات مغلقة + التطبيع fail-closed.
- عقد التدقيق يشتقّ الخطورة/القدرة من السجلّ ويُنقّح الأسرار.
- جدول المستأجِر (ai_agronomist) متطابق مع عقد القدرات + ترحيل v125 موجود ومُدرَج.

منطق صرف بلا قاعدة/تنفيذ (``-m unit``).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared.ai import capabilities as CAP  # noqa: E402
from shared.ai import tool_audit as AUDIT  # noqa: E402
from shared.ai import tool_registry as REG  # noqa: E402


def _load(rel_path: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, ROOT / rel_path)
    assert spec and spec.loader, f"cannot load {rel_path}"
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


TP = _load("services/ai_agronomist/tenant_policies.py", "sahool_tenant_policies_v55")


# ── سجلّ الأدوات ───────────────────────────────────────────────────────────
def test_registry_is_well_formed():
    names = [t.name for t in REG.TOOLS]
    assert len(names) == len(set(names)), "أسماء أدوات مكرّرة"
    assert len(REG.TOOLS) >= 12
    for t in REG.TOOLS:
        assert t.risk in REG.RISK_LEVELS, t.name
        assert t.capability in CAP.CAPABILITIES, t.name
        assert isinstance(t.params, dict), t.name
        # ثابت الحوكمة: العالية تحتاج موافقة؛ المُعدِّلة ليست low؛ القراءة بلا موافقة.
        if t.risk == REG.RISK_HIGH:
            assert t.requires_approval, f"عالية بلا موافقة: {t.name}"
        if t.mutating:
            assert t.risk != REG.RISK_LOW, f"مُعدِّلة low: {t.name}"
        else:
            assert not t.requires_approval, f"قراءة تحتاج موافقة: {t.name}"


def test_registry_covers_all_risk_tiers():
    for risk in REG.RISK_LEVELS:
        assert REG.tools_by_risk(risk), f"لا أداة بخطورة {risk}"


def test_read_tools_use_read_capabilities():
    read_caps = {CAP.CAN_READ_FIELD_DATA, CAP.CAN_READ_HISTORICAL_IMAGERY}
    for t in REG.TOOLS:
        if not t.mutating:
            assert t.capability in read_caps, t.name


def test_construction_rejects_invalid_tool():
    with pytest.raises(ValueError):
        REG.ToolSpec("bad", "x", "high", CAP.CAN_CREATE_TASKS, True, False)  # high بلا موافقة
    with pytest.raises(ValueError):
        REG.ToolSpec("bad2", "x", "low", "not_a_capability", False, False)  # قدرة مجهولة


def test_requires_human_approval_fail_closed():
    assert REG.requires_human_approval("send_recommendation") is True
    assert REG.requires_human_approval("get_field_state") is False
    assert REG.requires_human_approval("unknown_tool") is True  # مجهولة ⇒ مطلوبة


# ── مصفوفة القدرات ─────────────────────────────────────────────────────────
def test_capabilities_closed_set_and_defaults():
    assert len(CAP.CAPABILITIES) == len(set(CAP.CAPABILITIES)) == 11
    assert set(CAP.DEFAULT_CAPABILITIES) <= set(CAP.CAPABILITIES)
    # الافتراضيّ قراءة فقط (لا قدرة مُعدِّلة).
    assert not (set(CAP.DEFAULT_CAPABILITIES) & CAP.MUTATING_CAPABILITIES)


def test_capability_normalize_fail_closed():
    assert CAP.normalize_capabilities(None) == CAP.DEFAULT_CAPABILITIES
    assert CAP.normalize_capabilities(["can_read_field_data", "bogus"]) == (
        CAP.CAN_READ_FIELD_DATA,
    )
    assert CAP.has_capability(["can_create_tasks"], CAP.CAN_CREATE_TASKS)
    assert not CAP.has_capability(["bogus"], CAP.CAN_CREATE_TASKS)


# ── عقد التدقيق ────────────────────────────────────────────────────────────
def test_audit_record_derives_risk_from_registry():
    rec = AUDIT.build_audit_record(
        tool_name="send_recommendation",
        params={"field_id": "f1", "recommendation_id": "r1"},
        tenant_id="t1",
        actor="user:1",
        outcome=AUDIT.OUTCOME_PENDING_APPROVAL,
        timestamp="2026-07-01T00:00:00Z",
    )
    assert rec["risk"] == "high"
    assert rec["requires_approval"] is True
    assert rec["known_tool"] is True
    assert rec["outcome"] == "pending_approval"


def test_audit_unknown_tool_is_fail_closed():
    rec = AUDIT.build_audit_record(
        tool_name="mystery",
        params=None,
        tenant_id="t1",
        actor="ai",
        outcome="weird",  # غير قانونيّ ⇒ failed
        timestamp="2026-07-01T00:00:00Z",
    )
    assert rec["known_tool"] is False
    assert rec["risk"] == "high" and rec["requires_approval"] is True
    assert rec["outcome"] == AUDIT.OUTCOME_FAILED


def test_audit_redacts_secrets_and_identifiers():
    red = AUDIT.redact_params(
        {
            "api_token": "SECRET123",
            "note": "راسلني a@b.com المعرّف 12345678-1234-1234-1234-123456789abc",
            "days": 730,
        }
    )
    assert red["api_token"] == "[redacted]"
    assert "a@b.com" not in red["note"] and "[redacted-email]" in red["note"]
    assert "12345678-1234-1234-1234-123456789abc" not in red["note"]
    assert red["days"] == 730


def test_two_secret_names_that_read_the_same_once_masked_both_stay():
    red = AUDIT.redact_params({"token a@b.com": "x", "token c@d.org": "y", "e@f.net": "z"})
    assert red == {
        "token [redacted-email]": "[redacted]",
        "token [redacted-email]#2": "[redacted]",
        "[redacted-email]": "z",
    }


def test_a_long_text_without_an_address_does_not_hold_the_service():
    """The question may be short while a tool's arguments, or a stored note, are not. Twice the
    text took four times as long: 200 000 characters, half a minute."""
    import random
    import re
    import time

    from services.ai_agronomist import ai_generation

    started = time.process_time()
    assert ai_generation._redact_text("a" * 200_000) == "a" * 200_000
    for text in ("a" * 200_000, "a" * 200_000 + "@", "a@" + "1." * 100_000):
        assert AUDIT.redact_params({"note": text}) == {"note": text}
    # Nor do many names that all read the same once masked: 20 000 took half a minute.
    names = AUDIT.redact_params({f"u{n}@farm.org": n for n in range(20_000)})
    assert list(names)[::19_999] == ["[redacted-email]", "[redacted-email]#20000"]
    assert list(names.values()) == list(range(20_000))
    assert time.process_time() - started < 5
    # What is masked is what one plain pattern masks, at whatever character it begins.
    plain = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
    choice = random.Random(5)
    for _ in range(20_000):
        text = "".join(choice.choice("ab1.@-+ %_عZ") for _ in range(choice.randint(1, 16)))
        assert AUDIT.mask_emails(text) == plain.sub("[redacted-email]", text), text


def test_a_secret_below_the_first_level_is_in_no_record_of_a_tool_call():
    from services.ai_agronomist import tool_executor

    params = {"filter": {"api_key": "DEEP", "by": ["x@y.org"]}, "days": 7}
    clean = {"filter": {"api_key": "[redacted]", "by": ["[redacted-email]"]}, "days": 7}
    who = {"tenant_id": "t", "actor": "a", "timestamp": "2026-12-28T00:00:00Z"}
    record = AUDIT.build_audit_record(tool_name="x", params=params, outcome="denied", **who)
    assert record["params"] == clean
    asked = ("create_scouting_task", params, ["can_create_tasks"], None)
    held = tool_executor.execute_read_tool(*asked, **who)
    assert held["outcome"] == "pending_approval"
    assert held["audit"]["params"] == held["candidate"]["params"] == clean


def _asked(name, params, **more):
    from services.ai_agronomist import tool_loop

    who = {"tenant_id": "t", "actor": "a", "timestamp": "2026-12-28T00:00:00Z"}
    call = {"tool": name, "params": params}
    may = {"allowed_capabilities": ["can_create_tasks"], "fetcher": None}
    return tool_loop.run_tool_calls([call, call], dedupe_seen=set(), **may, **who, **more)


def test_the_answer_of_a_held_call_carries_no_secret():
    from services.ai_agronomist.approval import input_hash

    params = {"field_id": "f1", "zone": "z1", "filter": {"api_key": "DEEP"}, " Token ": "TOP"}
    shown = params | {"filter": {"api_key": "[redacted]"}, " Token ": "[redacted]"}

    def not_stored(_request):
        raise RuntimeError("down")

    for saver, outcome in ((None, "pending_approval"), (not_stored, "failed")):
        records = []
        answer = _asked(
            "create_scouting_task", params, approval_saver=saver, audit_saver=records.append
        )
        held, again = answer["tool_calls"]
        assert (held["outcome"], again["outcome"]) == (outcome, "duplicate_tool_call")
        assert "DEEP" not in str([answer, records]) and "TOP" not in str([answer, records])
        # The mark of the call is taken over what was asked: two secrets are two calls.
        for call in (held, again, *answer["pending_approvals"], *records):
            assert call["params"] == shown
            assert call["input_hash"] == input_hash(params) != input_hash(shown)


def test_a_field_that_is_no_identifier_is_not_shown():
    params = {"field_id": {"api_key": "DEEP"}, "zone": "z1"}
    for allowed in (None, set()):
        records = []
        answer = _asked(
            "create_scouting_task", params, allowed_tools=allowed, audit_saver=records.append
        )
        assert answer["tool_calls"] and "DEEP" not in str([answer, records])


def test_an_argument_longer_than_a_question_is_refused():
    from services.ai_agronomist import tool_governance as rules
    from services.ai_agronomist.advisor_request import AdvisorQuery

    (question,) = [
        rule.max_length
        for rule in AdvisorQuery.model_fields["question"].metadata
        if hasattr(rule, "max_length")
    ]
    assert rules.MAX_ARGUMENT_CHARS == question == 4000
    long = "a" * (rules.MAX_ARGUMENT_CHARS + 1)
    for zone in (long, [long], {"a": [{"b": long}]}, {long: 1}):
        refused = _asked("create_scouting_task", {"field_id": "f1", "zone": zone})
        assert [c["reason"] for c in refused["tool_calls"]] == ["argument_too_long"] * 2
        assert refused["pending_approvals"] == []
    held = _asked("create_scouting_task", {"field_id": "f1", "zone": long[1:]})
    assert held["tool_calls"][0]["outcome"] == "pending_approval"


def test_what_is_nested_is_shown_to_the_approver_and_what_is_deeper_is_cut():
    shape = {"type": "MultiPolygon", "coordinates": [[[[44.1, 15.3], [44.2, 15.3]]]]}
    assert AUDIT.redact_params({"boundary": shape}) == {"boundary": shape}
    assert AUDIT.redact_params({"by": ("x@y.org",)}) == {"by": ["[redacted-email]"]}
    for wrap in (lambda inner: {"a": inner}, lambda inner: [inner]):
        deep = {"token": "DEEP"}
        for _ in range(20):
            deep = wrap(deep)
        shown = str(AUDIT.redact_params({"filter": deep}))
        assert "[redacted-depth]" in shown and "DEEP" not in shown
        kept = "seen"
        for _ in range(6):  # as deep as is still shown
            kept = wrap(kept)
        assert AUDIT.redact_params({"filter": kept}) == {"filter": kept}
        assert "seen" not in str(AUDIT.redact_params({"filter": wrap(kept)}))


def test_an_address_used_as_an_argument_name_is_masked_and_no_argument_is_lost():
    red = AUDIT.redact_params(
        {
            "ali@farm.example": 1,
            "sara@farm.example": {"omar@farm.example": 2},
            "0f8fad5b-d9cb-469f-a165-70867728950e": 3,
            "ali@farm.example token": "k",
            "days": 7,
        }
    )
    assert red == {
        "[redacted-email]": 1,
        "[redacted-email]#2": {"[redacted-email]": 2},
        "[redacted-id]": 3,
        "[redacted-email] token": "[redacted]",
        "days": 7,
    }


def test_the_other_patterns_that_read_an_argument_do_not_hold_the_service():
    import random
    import re
    import time

    from services.ai_agronomist import tool_governance as rules
    from services.ai_agronomist import vra_prescription_engine as vra
    from shared.precision_agriculture import rtk_survey

    started = time.process_time()
    vra._has_npk_grade("1" * 100_000)
    vra._has_npk_grade("1-" * 50_000)
    vra._names_liming_material(["lot " * 1000] * 40, "batch 1 " * 20_000)
    vra._product_grades("1-2 kg " * 20_000)
    vra._names_liming_material("1-2 كيلو " * 20_000)
    vra._product_grades("1-2 " * 100_000)
    rules._clean_str("<" * 200_000)
    rtk_survey._field_and_unit("( " * 50_000)
    assert time.process_time() - started < 5
    # Both still take out what one plain pattern takes out.
    unit = r"(?:[%٪]|(?:mesh|kg|t|tons?|tonnes?)\b|مش\b|كغ|كجم|طن)"
    amount = re.compile(r"\d[\d.]*(?:[-:]\d[\d.]*)+\s*" + unit)
    choice = random.Random(3)
    parts = ["1", "20", "0", ".", "-", ":", " ", "t", "kg", "%", "x", "mesh", "كغ", "ton"]
    parts += ["lot", "batch", "دفعه", "|", "/"]
    for _ in range(20_000):
        name = "".join(choice.choice(parts) for _ in range(choice.randint(1, 12)))
        assert vra._without_quantities(name) == amount.sub(" ", name), name
        assert vra._without_batch_numbers(name) == vra._BATCH_NUMBER.sub(" ", name), name
        ranges = [n[0] for n in vra._NUMBERS.finditer(name) if re.search("[-:]", n[0])]
        assert ranges == re.findall(r"\d[\d.]*(?:[-:]\d[\d.]*)+", name), name
        text = "".join(choice.choice("<>a/ ") for _ in range(choice.randint(1, 12)))
        assert rules._clean_str(text) == re.sub(r"<[^>]+>", "", text), text


def test_a_product_name_is_one_short_text():
    from services.ai_agronomist.vra_prescription_engine import generate_vra_prescription

    zones = [{"zone_id": "z1", "productivity_class": "low", "area_ha": 1}]
    base = {"zones": zones, "product_type": "fertilizer", "base_rate": 100, "allow_estimated": True}

    def reason(**given):
        return generate_vra_prescription({**base, **given})["readiness_gate"].get("reason")

    refused = "product_name_is_not_a_short_text"
    for field in ("product_type", "product_ref", "product_name", "nutrient"):
        for value in (["TSP 0-46-0"], {"name": "TSP"}, "x" * 501):
            assert reason(**{field: value}) == refused, (field, value)
    for value in ("TSP 0-46-0", "x" * 500, None, 7):
        assert reason(product_name=value) != refused, value
    # Lime is held to the same names, and an empty one is no name.
    assert reason(product_type="lime", product_name=["lime"]) == refused
    for field in ("product_type", "product_ref", "product_name", "nutrient"):
        for nothing in ("", [], {}):
            assert reason(**{field: nothing}) == reason(**{field: None}) != refused, field


def test_a_weight_range_is_a_grade_only_when_the_name_says_nutrients():
    from services.ai_agronomist.vra_prescription_engine import _product_grades

    assert _product_grades("x 50-100 kg") == set()
    assert _product_grades("x 50-100 كيلو") == set()
    assert _product_grades("np 18-46 kg") == {"18-46"}
    assert _product_grades("18-46 kg | compound") == {"18-46"}
    assert _product_grades("2-4 mm | np") == set()
    assert _product_grades("18-46%") == {"18-46"}


# ── تطابق جدول المستأجِر مع العقد + الترحيل ────────────────────────────────
def test_tenant_capabilities_match_contract():
    assert tuple(TP.AGENT_CAPABILITIES) == CAP.CAPABILITIES
    assert tuple(TP.DEFAULT_AGENT_CAPABILITIES) == CAP.DEFAULT_CAPABILITIES
    # التطبيع في مخزن السياسة fail-closed مثل العقد.
    assert TP.normalize_capabilities(["can_create_tasks", "bogus"]) == ["can_create_tasks"]
    assert TP.normalize_policy({})["allowed_capabilities"] == list(CAP.DEFAULT_CAPABILITIES)


def test_migration_v125_exists_and_registered():
    sql = (ROOT / "migrations/v125_tenant_ai_capabilities.sql").read_text(encoding="utf-8")
    assert "ALTER TABLE tenant_ai_policies" in sql
    assert "allowed_capabilities" in sql
    assert "ADD COLUMN IF NOT EXISTS" in sql
    manifest = (ROOT / "migrations/MANIFEST.txt").read_text(encoding="utf-8")
    assert "v125_tenant_ai_capabilities.sql" in manifest
