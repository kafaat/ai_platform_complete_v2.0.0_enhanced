"""حارس (M1) — مخطّطات أدوات المزوّد تُعلن ``required`` صراحةً وتتّسق مع السجلّ الحيّ.

يوجَّه النموذج من البداية لإرسال tool calls كاملة (لا اعتماد على رفض الـharness وحده):
- كلّ أداة في المسار الحيّ (``shared/ai/tool_schema.tool_definitions``) تحمل ``required`` قائمةً.
- صيغتا المزوّد في ``ai_generation._provider_tools`` تحفظان required من المالك الحي.
- **لا انحراف:** الأدوات المعروضة ومتطلباتها تطابق قدرات المستأجر والسجل القانوني.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.ai_agronomist import ai_generation as G  # noqa: E402
from shared.ai import tool_registry as REG  # noqa: E402
from shared.ai import tool_schema as TS  # noqa: E402


def _live_defs() -> list[dict]:
    caps = sorted({t.capability for t in REG.TOOLS})
    return TS.tool_definitions(caps)


def _live_required_by_name() -> dict[str, set[str]]:
    return {d["name"]: set(d["parameters"].get("required", [])) for d in _live_defs()}


def test_live_tool_schemas_all_declare_required_list():
    defs = _live_defs()
    assert defs, "يجب أن تتوفّر تعريفات أدوات حيّة"
    for d in defs:
        req = d["parameters"].get("required")
        assert isinstance(req, list), f"{d['name']} بلا قائمة required في المخطّط الحيّ"
    # أداة الحقل الأساسيّة يجب أن تُلزِم field_id (لا استدعاء بلا حقل).
    assert "field_id" in _live_required_by_name().get("get_field_state", set())


def _native_schemas(wire: str) -> dict[str, dict]:
    cfg = G.GenConfig("openrouter" if wire == "openai_chat" else "anthropic", "u", {}, "m", wire)
    tools = G._provider_tools(cfg, sorted({tool.capability for tool in REG.TOOLS}))
    return {
        tool["function"]["name"] if wire == "openai_chat" else tool["name"]: tool["function"][
            "parameters"
        ]
        if wire == "openai_chat"
        else tool["input_schema"]
        for tool in tools
    }


@pytest.mark.parametrize("wire", ["openai_chat", "messages"])
def test_provider_tooling_schemas_declare_required_with_field_id(wire):
    schemas = _native_schemas(wire)
    assert set(schemas) == {tool.name for tool in REG.TOOLS}
    for spec in REG.TOOLS:
        required = schemas[spec.name].get("required")
        assert isinstance(required, list), spec.name
        if "field_id" in spec.params and not spec.params["field_id"].endswith("?"):
            assert "field_id" in required, spec.name


@pytest.mark.parametrize("wire", ["openai_chat", "messages"])
def test_provider_tooling_required_matches_live_registry_contract(wire):
    schemas = _native_schemas(wire)
    assert schemas
    for spec in REG.TOOLS:
        expected = {name for name, kind in spec.params.items() if not kind.endswith("?")}
        assert set(schemas[spec.name]["required"]) == expected, spec.name


def test_index_timeline_requires_index_and_days():
    for wire in ("openai_chat", "messages"):
        assert set(_native_schemas(wire)["get_index_timeline"]["required"]) == {
            "field_id",
            "index",
            "days",
        }
