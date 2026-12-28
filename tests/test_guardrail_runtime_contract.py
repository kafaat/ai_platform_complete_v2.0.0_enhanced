def test_runtime_flags_safe_defaults():
    from config.guardrail_feature_flags import (
        ENABLE_LEGACY_RECOMMENDATION_FALLBACK,
        ENABLE_PONYTAIL_GUARDRAILS,
        REQUIRE_CANONICAL_FIELD_STATE,
    )

    assert ENABLE_LEGACY_RECOMMENDATION_FALLBACK is True
    assert REQUIRE_CANONICAL_FIELD_STATE is True


def test_ponytail_irrigation_requires_weather_before_bypass():
    import importlib.util
    import sys
    from pathlib import Path

    core = (
        Path(__file__).resolve().parents[1]
        / "services"
        / "sahool-platform"
        / "core"
        / "guardrails.py"
    )
    spec = importlib.util.spec_from_file_location("guardrails_contract_order", core)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules["guardrails_contract_order"] = mod
    spec.loader.exec_module(mod)
    out = mod.RecommendationPonytail().filter(
        mod.PonytailIntent("irrigation", "simple_query", "F-1"),
        mod.FieldStateSnapshot(irrigation_state={"etc_mm": 40}, confidence=0.9),
        mod.EvidenceSummary(has_weather=False),
    )
    assert out.action == mod.PonytailAction.INSUFFICIENT_EVIDENCE


def test_ponytail_bypass_payload_is_hint_not_decision():
    import importlib.util
    import sys
    from pathlib import Path

    core = (
        Path(__file__).resolve().parents[1]
        / "services"
        / "sahool-platform"
        / "core"
        / "guardrails.py"
    )
    spec = importlib.util.spec_from_file_location("guardrails_contract_hint", core)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules["guardrails_contract_hint"] = mod
    spec.loader.exec_module(mod)
    out = mod.RecommendationPonytail().filter(
        mod.PonytailIntent("irrigation", "simple_query", "F-1"),
        mod.FieldStateSnapshot(
            irrigation_state={"etc_mm": 40}, weather_state={"et0": 5}, confidence=0.9
        ),
        mod.EvidenceSummary(has_weather=True),
    )
    assert out.action == mod.PonytailAction.BYPASS_LLM
    assert out.response["response_type"] == "computed_field_state_hint"
    assert "action" not in out.response


def test_ponytail_reads_values_not_keys():
    import importlib.util
    import sys
    from pathlib import Path

    core = Path(__file__).resolve().parents[1] / "services/sahool-platform/core/guardrails.py"
    spec = importlib.util.spec_from_file_location("guardrails_contract_values", core)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["guardrails_contract_values"] = mod
    spec.loader.exec_module(mod)

    def action(weather, confidence=0.9, etc_mm=40):
        return (
            mod.RecommendationPonytail()
            .filter(
                mod.PonytailIntent("irrigation", "simple_query", "F-1"),
                mod.FieldStateSnapshot(
                    irrigation_state={"etc_mm": etc_mm},
                    weather_state=weather,
                    confidence=confidence,
                ),
                mod.EvidenceSummary(has_weather=True),
            )
            .action
        )

    nan = float("nan")
    for empty in ({"et0": None}, {"et0": nan}, {"forecast": []}):
        assert action(empty) == mod.PonytailAction.INSUFFICIENT_EVIDENCE
    # A result that was asked for and has not come is no laboratory result.
    for waiting in (None, {}, {"ec": None}, {"ph": nan, "npk": {}}, {"ec": float("inf")}):
        assert not mod.FieldStateSnapshot(lab_state=waiting).has_lab_context()
    for measured in ("ec", "soil_ec", "ph", "npk", "nitrogen", "phosphorus", "potassium"):
        assert mod.FieldStateSnapshot(lab_state={measured: 0.0}).has_lab_context(), measured
    assert action({"et0": 0.0}) == mod.PonytailAction.BYPASS_LLM
    assert action({"et0": 5}, confidence=nan) == mod.PonytailAction.SIMPLIFY
    assert action({"et0": 5}, etc_mm=None) == mod.PonytailAction.PROCEED
