"""Behavioral regressions from the source/research comparison; no live services."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from uuid import UUID

import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


B = load("cropwise_baseline", "services/vegetation-analysis-service/baseline_engine.py")
A = load("cropwise_anomaly", "services/vegetation-analysis-service/anomaly_engine.py")
T = load("cropwise_timeline", "services/indicators-service/observation_timeline.py")


def entries(values):
    return [
        {
            "observation_ref": f"obs{i}",
            "acquired_at": f"2026-07-{i:02}T00:00:00Z",
            "indicator": {"code": "ndvi"},
            "summary": {"mean": v},
            "observation_quality": {
                "gate_status": "passed",
                "valid_pixel_ratio": "0.9",
                "field_coverage_ratio": "0.9",
                "field_cloud_ratio": "0.1",
                "policy": {"use_case": "anomaly_detection", "policy_version": "2.0.0"},
                "score": "0.9",
            },
        }
        for i, v in enumerate(values, 1)
    ]


def test_missing_quality_never_qualifies_for_detection():
    rows = T.canonicalize_timeseries(
        field_id="fld_probe",
        tenant_id=UUID(int=1),
        season_id="sea_probe",
        indicator_code="ndvi",
        points=[{"datetime": "2026-07-01", "mean": 0.6}, {"datetime": "2026-07-02", "mean": 0.3}],
    )
    assert rows[0].observation_quality.valid_pixel_ratio is None
    assert rows[0].observation_quality.gate_status != "passed"
    assert (
        B.build_baselines(
            field_id="fld_probe",
            indicator="ndvi",
            entries=[x.model_dump(mode="json") for x in rows],
        )
        == []
    )


def test_stage_reference_precedes_larger_unmatched_deviation():
    comparisons = B.build_baselines(
        field_id="fld_probe",
        indicator="ndvi",
        entries=entries([0.2, 0.3, 0.8, 0.7]),
        current_stage="flowering",
        stage_by_observation={"obs3": "flowering"},
    )
    result = A.detect_signals(
        field_id="fld_probe", indicator="ndvi", comparisons=[x.to_dict() for x in comparisons]
    )
    assert result[0].signal_type == "ndvi_decline"
    assert float(result[0].deviation_percent) == -12.5


def test_baseline_identity_binds_members_and_policy():
    kwargs = dict(field_id="fld_probe", indicator="ndvi", entries=entries([0.2, 0.3, 0.8, 0.7]))
    full = B.build_baselines(**kwargs, max_history=3)[1]
    short = B.build_baselines(**kwargs, max_history=1)[1]
    assert full.baseline_run_ref != short.baseline_run_ref


def test_geometry_alone_cannot_claim_productivity():
    from services.ai_agronomist.productivity_zones import propose_productivity_zones

    result = propose_productivity_zones({"bbox": [44, 16, 44.4, 16.4]})
    assert result["productivity_zones"] == []
    assert result["status"] == "insufficient_data"


def test_confidence_does_not_increase_with_severity():
    from decimal import Decimal

    assert A._confidence(Decimal(".7"), "critical", 4) == A._confidence(Decimal(".7"), "low", 4)


def test_display_policy_cannot_enter_detection():
    rows = entries([0.6, 0.4])
    for row in rows:
        row["observation_quality"]["policy"]["use_case"] = "timeline_display"
    assert B.build_baselines(field_id="fld_probe", indicator="ndvi", entries=rows) == []


def test_quiet_matched_stage_does_not_fall_back_to_seasonal_growth():
    comparisons = B.build_baselines(
        field_id="fld_probe",
        indicator="ndvi",
        entries=entries([0.2, 0.3, 0.7, 0.71]),
        current_stage="flowering",
        stage_by_observation={"obs3": "flowering"},
    )
    assert (
        A.detect_signals(
            field_id="fld_probe", indicator="ndvi", comparisons=[x.to_dict() for x in comparisons]
        )
        == []
    )


@pytest.mark.parametrize("mean", ["NaN", "Infinity", None])
def test_invalid_latest_value_cannot_reuse_an_older_alert(mean):
    assert (
        B.build_baselines(field_id="fld_probe", indicator="ndvi", entries=entries([0.6, 0.3, mean]))
        == []
    )


def test_missing_latest_quality_cannot_reuse_an_older_alert():
    rows = entries([0.6, 0.3, 0.4])
    rows[-1]["observation_quality"]["field_cloud_ratio"] = None
    assert B.build_baselines(field_id="fld_probe", indicator="ndvi", entries=rows) == []


def test_future_stale_and_gapped_history_are_not_assessed():
    from datetime import UTC, datetime

    for as_of in [datetime(2026, 6, 1, tzinfo=UTC), datetime(2026, 9, 1, tzinfo=UTC)]:
        assert (
            B.build_baselines(
                field_id="fld_probe", indicator="ndvi", entries=entries([0.6, 0.3]), as_of=as_of
            )
            == []
        )
    rows = entries([0.6, 0.3])
    rows[-1]["acquired_at"] = "2026-10-01T00:00:00Z"
    assert B.build_baselines(field_id="fld_probe", indicator="ndvi", entries=rows) == []


def test_two_stages_for_the_current_observation_are_refused(monkeypatch):
    """The image was compared at one stage while the same request named another for it."""
    from datetime import UTC, datetime

    kwargs = dict(field_id="fld_probe", indicator="ndvi", entries=entries([0.6, 0.3]))
    stages = {"obs1": "flowering", "obs2": "maturity"}
    with pytest.raises(B.GrowthStageConflict):
        B.build_baselines(**kwargs, current_stage="flowering", stage_by_observation=stages)
    # Another stage at an earlier image is the season moving on, not a conflict.
    earlier = {"obs2": "flowering", "obs1": "vegetative"}
    B.build_baselines(**kwargs, current_stage="flowering", stage_by_observation=earlier)
    agreed = {**stages, "obs2": "flowering"}
    agreed_on = B.build_baselines(**kwargs, current_stage="flowering", stage_by_observation=agreed)
    assert "same_phenological_stage" in {item.baseline_type for item in agreed_on}
    # In the weekly report the conflict is this field's own; the next one still gets its week.
    monkeypatch.setitem(sys.modules, "baseline_engine", B)
    monkeypatch.setitem(sys.modules, "anomaly_engine", A)
    weekly = load(
        "cropwise_weekly_stage", "services/vegetation-analysis-service/weekly_insights.py"
    )
    field = {"season_id": "sea_probe", "entries": entries([0.6, 0.3])}
    result = weekly.build_weekly_insights(
        tenant_id=str(UUID(int=1)),
        week_end=datetime(2026, 7, 3, tzinfo=UTC),
        fields=[
            {
                **field,
                "field_id": "fld_conflict",
                "current_stage": "flowering",
                "stage_by_observation": stages,
            },
            {**field, "field_id": "fld_probe"},
        ],
    )
    status = {row["field_id"]: row["status"] for row in result["fields"]}
    assert status == {"fld_conflict": "not_assessable", "fld_probe": "review_requested"}
    conflicted = next(row for row in result["fields"] if row["field_id"] == "fld_conflict")
    assert "growth_stage_conflict_for_current_observation" in conflicted["reason_codes"]
    assert conflicted["period_change"] is None  # no comparison, so no change is told either


def test_zero_baseline_is_not_an_infinite_percentage_alert():
    comparisons = B.build_baselines(
        field_id="fld_probe", indicator="ndvi", entries=entries([0, 0.4])
    )
    assert (
        A.detect_signals(
            field_id="fld_probe", indicator="ndvi", comparisons=[x.to_dict() for x in comparisons]
        )
        == []
    )


def test_reprocessed_point_and_policy_change_identity():
    kwargs = dict(
        field_id="fld_probe", tenant_id=UUID(int=1), season_id="sea_probe", indicator_code="ndvi"
    )
    point = {
        "datetime": "2026-07-01",
        "mean": 0.6,
        "valid_pixel_ratio": 0.9,
        "coverage_ratio": 0.95,
        "cloud_pct": 2,
    }
    original = T.canonicalize_timeseries(**kwargs, points=[point])[0]
    changed = T.canonicalize_timeseries(**kwargs, points=[{**point, "mean": 0.61}])[0]
    assert original.observation_ref == changed.observation_ref
    assert original.lineage.processing_run_ref != changed.lineage.processing_run_ref
    assert original.lineage.input_hash != changed.lineage.input_hash


@pytest.mark.asyncio
async def test_timeline_uses_authorized_season_window(monkeypatch):
    import httpx

    calls = []

    async def handler(request):
        calls.append(request)
        if request.url.path.endswith("/seasons"):
            assert request.headers["Authorization"] == "Bearer owner"
            return httpx.Response(
                200,
                json=[
                    {
                        "field_id": "fld_probe",
                        "season_id": "sea_probe",
                        "sowing_date": "2026-07-01",
                        "season_end": "2026-07-10",
                    }
                ],
            )
        assert request.headers["X-Tenant-Id"] == str(UUID(int=1))
        return httpx.Response(
            200,
            json={
                "available": True,
                "real_data": True,
                "points": [
                    {"datetime": "2026-06-30", "mean": 0.9},
                    {"datetime": "2026-07-03", "mean": 0.5},
                    {"datetime": "2026-07-11", "mean": 0.2},
                ],
            },
        )

    original = httpx.AsyncClient
    monkeypatch.setattr(T, "RASTER_SERVICE_TOKEN", "test-token")
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw)
    )
    rows = await T.fetch_canonical_timeline(
        field_id="fld_probe",
        tenant_id=UUID(int=1),
        season_id="sea_probe",
        indicators=["ndvi"],
        authorization="Bearer owner",
    )
    assert [x.acquired_at.day for x in rows] == [3]
    assert len(calls) == 2
    with pytest.raises(T.TimelineSourceError, match="canonical_season_not_found") as error:
        await T.fetch_canonical_timeline(
            field_id="fld_probe",
            tenant_id=UUID(int=1),
            season_id="invented",
            indicators=["ndvi"],
            authorization="Bearer owner",
        )
    assert error.value.status_code == 404
    assert len(calls) == 3  # Reject before any raster read.


def test_weekly_report_is_replayable_and_marks_unknown(monkeypatch):
    from datetime import UTC, datetime

    monkeypatch.setitem(sys.modules, "baseline_engine", B)
    monkeypatch.setitem(sys.modules, "anomaly_engine", A)
    weekly = load("cropwise_weekly", "services/vegetation-analysis-service/weekly_insights.py")
    rows = entries([0.6, 0.3])
    fields = [
        {"field_id": "fld_probe", "season_id": "sea_probe", "entries": rows},
        {"field_id": "fld_unknown", "season_id": "sea_probe", "entries": []},
    ]
    kwargs = dict(
        tenant_id=str(UUID(int=1)), week_end=datetime(2026, 7, 3, tzinfo=UTC), fields=fields
    )
    result = weekly.build_weekly_insights(**kwargs)
    assert [x["status"] for x in result["fields"]] == ["review_requested", "not_assessable"]
    assert result["fields"][0]["summary"]["ar"] and result["fields"][0]["summary"]["en"]
    rows[0]["observed_at"] = "2026-07-03T01:00:00Z"
    assert result["snapshot_sha256"] == weekly.build_weekly_insights(**kwargs)["snapshot_sha256"]
    assert result["delivery_status"] == "not_requested"
    assert result["persistence"] == "response_snapshot_only"


def test_change_grid_requires_spatial_identity_not_only_shape():
    from pydantic import ValidationError

    model = load("cropwise_raster_models", "services/raster-service/raster_api_models.py")
    identity = {
        "crs": "EPSG:32638",
        "transform": [10, 0, 400000, 0, -10, 1600000],
        "geometry_revision": 1,
        "rows": 2,
        "cols": 2,
    }
    data = dict(
        field_id="fld_probe",
        date_before="2026-07-01",
        date_after="2026-07-03",
        grid_before=[[0.5, 0.5], [0.5, None]],
        grid_after=[[0.3, 0.3], [0.3, None]],
        grid_before_identity=identity,
        grid_after_identity=identity,
    )
    model.ChangeDetectRequest(**data)
    for changes in [
        {"crs": "EPSG:4326"},
        {"geometry_revision": 2},
        {"transform": [10, 0, 400010, 0, -10, 1600000]},
    ]:
        with pytest.raises(ValidationError, match="spatial_identity_mismatch"):
            model.ChangeDetectRequest(**{**data, "grid_after_identity": {**identity, **changes}})
    legacy = model.ChangeDetectRequest(
        **{k: v for k, v in data.items() if not k.endswith("_identity")}
    )
    assert legacy.grid_before_identity is None


def test_change_percent_denominator_is_common_valid_pixels():
    change = load("cropwise_change", "services/raster-service/change_detection.py")
    result = change.detect_change([[0.8, None], [None, None]], [[0.2, 0.2], [0.2, 0.2]])
    assert result["percentage_denominator"] == "common_valid_pixels"
    assert result["degraded_grid_pct"] == 25.0


@pytest.mark.asyncio
async def test_task_acknowledgement_requires_persistence_evidence(monkeypatch):
    import httpx

    bridge = load(
        "cropwise_task_bridge", "services/vegetation-analysis-service/ground_verification_bridge.py"
    )
    original = httpx.AsyncClient

    async def handler(request):
        return httpx.Response(202, json={"task_id": "tsk_queued"})

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw)
    )
    # W1-20: the bridge calls the owner with service credentials, not the user's bearer.
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "agent-token")
    monkeypatch.setenv(
        "FIELD_SERVICE_TENANT_ASSERTION_KEY", "assertion-signing-key-at-least-32-chars"
    )
    with pytest.raises(RuntimeError, match="persistence_unconfirmed"):
        await bridge.GroundVerificationBridge("http://task-service").create_scouting_task(
            anomaly={"anomaly_ref": "anm_probe", "field_id": "fld_probe", "season_id": "sea_probe"},
            tenant_id="11111111-1111-4111-8111-111111111111",
            idempotency_key="key",
        )


def test_weekly_report_http_authorization_and_wire_contract(tmp_path):
    """Boot the actual ASGI app in isolation; only external HTTP is replaced."""
    import os
    import subprocess

    script = r"""
import asyncio, json, time
import httpx, jwt
from fastapi.testclient import TestClient
import main
from routers import insights
secret = 's' * 64
token = jwt.encode({'sub': 'usr_test', 'tenant_id': '00000000-0000-0000-0000-000000000001',
    'iss': 'sahool-auth', 'aud': 'sahool', 'exp': int(time.time()) + 300,
    'iat': int(time.time()), 'token_type': 'access'}, secret, algorithm='HS256')
original = httpx.AsyncClient
seen = []
async def upstream(request):
    seen.append(request)
    assert request.headers['Authorization'] == 'Bearer ' + token
    assert request.headers['X-Tenant-Id'] == '00000000-0000-0000-0000-000000000001'
    if 'fld_foreign' in request.url.path:
        return httpx.Response(403)
    if 'fld_unavailable' in request.url.path:
        return httpx.Response(503)
    if 'fld_quality' in request.url.path:
        return httpx.Response(200,json={'entries':[{'observation_ref':'obs1','acquired_at':'2026-07-01T00:00:00Z','indicator':{'code':'ndvi'},'summary':{'mean':.5},'observation_quality':{'gate_status':'passed','policy':{'policy_version':'1.0.0','use_case':'anomaly_detection'}}}]})
    return httpx.Response(200, json={'entries': []})
httpx.AsyncClient = lambda **kw: original(transport=httpx.MockTransport(upstream), **kw)
client = TestClient(main.app)
url = '/v1/reports/weekly-field-insights'
body = {'fields': [{'field_id': 'fld_probe', 'season_id': 'sea_probe'}],
        'week_end': '2026-07-03T00:00:00Z'}
assert client.post(url, json=body).status_code == 401
assert not seen
headers = {'Authorization': 'Bearer ' + token}
response = client.post(url, json=body, headers=headers)
assert response.status_code == 200, response.text
assert response.json()['fields'][0]['status'] == 'not_assessable'
body['fields'][0]['field_id'] = 'fld_foreign'
assert client.post(url, json=body, headers=headers).status_code == 403
body['fields'][0]['field_id'] = 'fld_unavailable'
response = client.post(url, json=body, headers=headers)
assert response.json()['fields'][0]['reason_codes'] == ['canonical_source_unavailable', 'insufficient_qualified_history']
baseline = client.post('/v1/fields/fld_quality/baseline-comparisons',headers=headers,json={'season_id':'sea_probe'})
assert baseline.status_code == 424
assert 'unsupported_quality_policy_version' in baseline.json()['detail']['reason_codes']
assert 'valid_pixel_ratio_unavailable' in baseline.json()['detail']['reason_codes']
body['fields'] *= 2
assert client.post(url, json=body, headers=headers).status_code == 422
"""
    env = {
        **os.environ,
        "JWT_SECRET": "s" * 64,
        "JWT_PUBLIC_KEY": "",
        "SAHOOL_ENV": "test",
        "VEGETATION_ANOMALY_STORE": "sqlite",
        "VEGETATION_ANOMALY_DB_PATH": str(tmp_path / "anomalies.db"),
        "PYTHONPATH": str(ROOT / "services/vegetation-analysis-service") + os.pathsep + str(ROOT),
    }
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_scouting_evaluation_counts_abstentions_and_rejects_field_leakage():
    module = load(
        "cropwise_evaluation", "services/vegetation-analysis-service/scouting_evaluation.py"
    )
    rows = [
        {"field_id": "a", "week": "2026-W28", "eligible": True, "score": 9, "needs_scouting": True},
        {
            "field_id": "b",
            "week": "2026-W28",
            "eligible": True,
            "score": 8,
            "needs_scouting": False,
        },
        {"field_id": "c", "week": "2026-W28", "eligible": False, "needs_scouting": True},
        {
            "field_id": "d",
            "week": "2026-W28",
            "eligible": True,
            "score": 10,
            "needs_scouting": None,
        },
    ]
    result = module.evaluate_scouting(field_weeks=rows, training_fields={"train"}, k=2)
    assert result["selected"] == 2 and result["selected_labeled"] == 1
    assert result["recall_at_k_labeled"] == 0.5
    assert result["eligible_coverage"] == 0.75
    assert result["selected_label_coverage"] == 0.5
    assert result["calibration_measured"] is False
    with pytest.raises(ValueError, match="training_field"):
        module.evaluate_scouting(field_weeks=rows, training_fields={"a"}, k=2)
    # One week written two ways has one budget of k visits, not two, and no field twice.
    compact = [{**row, "week": "2026W28"} if row["field_id"] in "bd" else row for row in rows]
    again = module.evaluate_scouting(field_weeks=compact, training_fields={"train"}, k=2)
    assert again == result
    with pytest.raises(ValueError, match="duplicate"):
        module.evaluate_scouting(
            field_weeks=[*rows, {**rows[0], "week": "2026W28"}], training_fields=set(), k=2
        )
    # The same week of another year is another week.
    years = [*rows, {**rows[0], "week": "2025-W28"}]
    assert module.evaluate_scouting(field_weeks=years, training_fields=set(), k=2)["selected"] == 3
    for week in ("2026-W54", "2025-W53", "2026-28", "W28", "٢٠٢٦-W٢٨", 202628, None):
        with pytest.raises(ValueError, match="iso_week"):
            module.evaluate_scouting(
                field_weeks=[{**rows[0], "week": week}], training_fields=set(), k=2
            )


def test_default_tiler_cannot_bypass_tenant_storage_authorization():
    import yaml

    services = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))[
        "services"
    ]
    wrapper = services["raster-tiler-service"]
    assert not wrapper.get("volumes")
    env = dict(item.split("=", 1) for item in wrapper["environment"])
    assert not any(key.startswith("AWS_") for key in env)
    assert services["sahool-titiler"]["profiles"] == ["legacy-tiler"]


def test_invalid_latest_raster_point_cannot_expose_an_older_alert():
    rows = T.canonicalize_timeseries(
        field_id="fld_probe",
        tenant_id=UUID(int=1),
        season_id="sea_probe",
        indicator_code="ndvi",
        points=[
            {"datetime": "2026-07-01", "mean": 0.6},
            {"datetime": "2026-07-02", "mean": 0.3},
            {"datetime": "2026-07-03", "mean": float("nan")},
        ],
    )
    assert rows == []


def test_old_gap_keeps_the_recent_contiguous_history():
    rows = entries([0.95, 0.6, 0.3])
    rows[0]["acquired_at"] = "2026-01-01T00:00:00Z"
    result = B.build_baselines(field_id="fld_probe", indicator="ndvi", entries=rows)
    assert result and result[0].expected_value == __import__("decimal").Decimal("0.6")
    assert all("obs1" not in item.member_observation_refs for item in result)


@pytest.mark.parametrize("version", [None, "1.0.0", "3.0.0"])
def test_unrecognized_policy_version_is_not_admitted(version):
    from shared.contracts.remote_sensing.admission import admissible

    quality = entries([0.6])[0]["observation_quality"]
    quality["policy"]["policy_version"] = version
    assert not admissible(quality)


def test_observation_aggregate_identity_survives_policy_upgrade():
    import hashlib

    args = dict(
        field_id="fld_probe", tenant_id=UUID(int=1), season_id="sea_probe", indicator_code="ndvi"
    )
    point = {
        "datetime": "2026-07-01",
        "mean": 0.6,
        "valid_pixel_ratio": 0.9,
        "coverage_ratio": 0.9,
        "cloud_pct": 5,
    }
    obs = T.canonicalize_timeseries(**args, points=[point])[0]
    legacy = hashlib.sha256(
        f"{UUID(int=1)}|fld_probe|sea_probe|ndvi|2026-07-01T00:00:00+00:00".encode()
    ).hexdigest()[:24]
    assert obs.observation_ref == f"urn:sahool:observation:obs_{legacy}"


@pytest.mark.parametrize("bad_date", [None, "nonsense", "2026-07-02T00:00:00"])
def test_bad_report_row_cannot_crash_other_fields(monkeypatch, bad_date):
    from datetime import UTC, datetime

    monkeypatch.setitem(sys.modules, "baseline_engine", B)
    monkeypatch.setitem(sys.modules, "anomaly_engine", A)
    weekly = load(
        "cropwise_weekly_bad_date", "services/vegetation-analysis-service/weekly_insights.py"
    )
    bad = entries([0.6, 0.3])
    bad[-1]["acquired_at"] = bad_date
    result = weekly.build_weekly_insights(
        tenant_id=str(UUID(int=1)),
        week_end=datetime(2026, 7, 3, tzinfo=UTC),
        fields=[
            {"field_id": "fld_bad", "season_id": "sea_probe", "entries": bad},
            {"field_id": "fld_good", "season_id": "sea_probe", "entries": entries([0.6, 0.3])},
        ],
    )
    rows = {r["field_id"]: r for r in result["fields"]}
    assert rows["fld_bad"]["status"] == "not_assessable"
    assert "invalid_observation_timestamp" in rows["fld_bad"]["reason_codes"]
    assert rows["fld_good"]["status"] == "review_requested"


def _week(monkeypatch, values):
    from datetime import UTC, datetime

    monkeypatch.setitem(sys.modules, "baseline_engine", B)
    monkeypatch.setitem(sys.modules, "anomaly_engine", A)
    weekly = load(
        "cropwise_weekly_period", "services/vegetation-analysis-service/weekly_insights.py"
    )
    return weekly.build_weekly_insights(
        tenant_id=str(UUID(int=1)),
        week_end=datetime(2026, 7, len(values), tzinfo=UTC),
        fields=[{"field_id": "fld_a", "season_id": "sea_probe", "entries": entries(values)}],
    )


def test_a_slow_fall_over_the_week_is_told_though_no_pair_alerts(monkeypatch):
    """0.80 to 0.588 in seven images: every step is about 5 %, the week lost 26 %."""
    report = _week(monkeypatch, [0.80, 0.76, 0.722, 0.686, 0.652, 0.619, 0.588])
    (row,) = report["fields"]
    assert (row["status"], row["signals"]) == ("no_material_change", [])  # the policy is unchanged
    assert float(row["period_change"]["deviation_percent"]) == pytest.approx(-26.5)
    assert row["period_change"]["observations"] == 7
    assert "period_change_above_policy_threshold" in row["reason_codes"]
    assert "عبر الأسبوع" in row["summary"]["ar"]
    assert "reaches the policy threshold" in row["summary"]["en"]
    assert report["limits"] == ["field_mean_only", "growth_stage_not_used"]


def test_the_period_starts_in_the_week_and_a_steady_week_says_nothing_more(monkeypatch):
    fall_before = [0.90, 0.85, 0.81] + [0.80, 0.80, 0.80, 0.80, 0.80, 0.80, 0.80, 0.80]
    (row,) = _week(monkeypatch, fall_before)["fields"]
    assert row["period_change"]["first_observation_ref"] == "obs4"
    assert float(row["period_change"]["deviation"]) == 0
    assert "period_change_above_policy_threshold" not in row["reason_codes"]
    assert "عبر الأسبوع" not in row["summary"]["ar"]
    (alone,) = _week(monkeypatch, [0.8])["fields"]
    assert (alone["status"], alone["period_change"]) == ("not_assessable", None)


def test_a_week_with_one_image_is_compared_with_the_last_week_and_tells_no_change_within(
    monkeypatch,
):
    """The one image of the week has an earlier neighbour and no first image to start from."""
    two = entries([0.80, 0.79])
    two[1]["acquired_at"] = "2026-07-08T00:00:00Z"
    _week(monkeypatch, [0.8])
    report = sys.modules["cropwise_weekly_period"].build_weekly_insights(
        tenant_id=str(UUID(int=1)),
        week_end=_july(9),
        fields=[
            {"field_id": "fld_one", "season_id": "s", "entries": two},
            {"field_id": "fld_two", "season_id": "s", "entries": entries([0.8] * 9)},
        ],
    )
    one, other = report["fields"]
    assert (one["status"], one["period_change"]) == ("no_material_change", None)
    assert not [code for code in one["reason_codes"] if code.startswith("period_change")]
    assert other["period_change"]["observations"] == 8


def test_a_change_from_zero_is_not_told_as_no_change(monkeypatch):
    """0 to 0.6: no percentage exists, and the week read as "below the policy threshold"."""
    undefined = "period_change_percent_undefined"
    for values in ([0.0, 0.4], [0.0, 0.6, 0.6]):
        (row,) = _week(monkeypatch, values)["fields"]
        assert row["period_change"]["deviation_percent"] is None
        assert undefined in row["reason_codes"], row
        assert "صفر" in row["summary"]["ar"] and "zero" in row["summary"]["en"]
        assert "لم يتجاوز" not in row["summary"]["ar"]
    # Nothing changed, a small change with a percentage, and two alerts, one in a week from zero.
    for values in ([0.0, 0.0], [0.5, 0.5], [0.5, 0.49], [0.8, 0.5], [0.0, 0.8, 0.5]):
        (row,) = _week(monkeypatch, values)["fields"]
        assert undefined not in row["reason_codes"], row


def test_the_change_over_the_week_is_judged_as_the_pair_is(monkeypatch):
    reached = "period_change_above_policy_threshold"
    (row,) = _week(monkeypatch, [0.5, 0.482, 0.465])["fields"]  # exactly 7 %
    assert float(row["period_change"]["deviation_percent"]) == -7 and reached in row["reason_codes"]
    (row,) = _week(monkeypatch, [0.5, 0.483, 0.466])["fields"]
    assert reached not in row["reason_codes"]
    (row,) = _week(monkeypatch, [-0.1, -0.104, -0.108])["fields"]  # a fall below zero is a fall
    assert float(row["period_change"]["deviation_percent"]) == pytest.approx(-8)
    (row,) = _week(monkeypatch, [0.8, 0.5])["fields"]  # an alert keeps its own words
    assert row["status"] == "review_requested" and reached not in row["reason_codes"]
    assert "عبر الأسبوع" not in row["summary"]["ar"]
    # Two weeks without an image is no week's change.
    gap = entries([0.8, 0.8]) + [{**entries([0.5])[0], "observation_ref": "late"}]
    gap[-1]["acquired_at"] = "2026-07-12T00:00:00Z"
    weekly = sys.modules["cropwise_weekly_period"]
    assert weekly._period_change(gap, since=_july(1), until=_july(12)) is None


def _july(day):
    from datetime import UTC, datetime

    return datetime(2026, 7, day, tzinfo=UTC)


def test_the_week_starts_at_its_first_image_however_many_it_has(monkeypatch):
    many = entries([0.8 - i / 100 for i in range(28)])
    for index, item in enumerate(many):
        item["acquired_at"] = f"2026-07-{1 + index // 4:02}T{index % 4 * 6:02}:00:00Z"
    _week(monkeypatch, [0.8])
    report = sys.modules["cropwise_weekly_period"].build_weekly_insights(
        tenant_id=str(UUID(int=1)),
        week_end=_july(8),
        fields=[
            {"field_id": "a", "season_id": "s", "entries": many},
            {"field_id": "b", "season_id": "s", "entries": [], "current_stage": "tillering"},
        ],
    )
    assert report["fields"][0]["period_change"]["first_observation_ref"] == "obs1"
    assert "growth_stage_not_used" in report["limits"]  # not used for one of the two


def test_null_evidence_is_validation_error_not_type_error():
    from pydantic import ValidationError

    module = load(
        "cropwise_review_requests", "services/vegetation-analysis-service/anomaly_requests.py"
    )
    with pytest.raises(ValidationError):
        module.VerificationCompletion(
            expected_version=1,
            task_ref="task1",
            verification_result="confirmed",
            evidence=None,
            completed_at="2026-07-03T00:00:00Z",
        )


@pytest.mark.parametrize("legacy_baseline_type", ["previous_valid", "historical_robust_median"])
def test_legacy_anomaly_is_reused_and_evidence_can_be_recovered(tmp_path, legacy_baseline_type):
    """Real route/store roundtrip for old aggregate keys and trusted metadata repair."""
    import os
    import subprocess

    script = r"""
import asyncio, hashlib, os, time
from datetime import UTC, datetime
from uuid import UUID
import jwt
from fastapi.testclient import TestClient
import main
from routers import anomalies
from anomaly_store import AnomalyStore
from anomaly_runtime import AnomalyStoreFacade
from baseline_engine import build_baselines
from diagnosis_engine import build_diagnosis
from observation_timeline import canonicalize_timeseries

tenant = str(UUID(int=1))
secret = 's' * 64
claims = {'sub':'usr_test', 'tenant_id':tenant, 'iss':'sahool-auth', 'aud':'sahool', 'exp':int(time.time())+300, 'iat':int(time.time()), 'token_type':'access'}
token = jwt.encode(claims,secret,algorithm='HS256')
headers = {'Authorization':'Bearer '+token}
store = AnomalyStore()
anomalies._store = AnomalyStoreFacade(store)
anomalies._TASK_CALLBACK_TOKEN = 'trusted-callback'
points = [{'datetime':'2026-07-01','mean':.6}, {'datetime':'2026-07-02','mean':.3}]
for point in points:
    point.update(valid_pixel_ratio=.9, coverage_ratio=.9, cloud_pct=5)
entries = [x.model_dump(mode='json') for x in canonicalize_timeseries(field_id='fld_probe',tenant_id=UUID(tenant),season_id='sea_probe',indicator_code='ndvi',points=points)]
comparisons = [x.to_dict() for x in build_baselines(field_id='fld_probe',indicator='ndvi',entries=entries)]
# The actual pre-v2 aggregate formula, independent of the new detector.
obs_hash = hashlib.sha256(f'{tenant}|fld_probe|sea_probe|ndvi|2026-07-02T00:00:00+00:00'.encode()).hexdigest()[:24]
obs_ref = 'urn:sahool:observation:obs_'+obs_hash
kind = os.environ['LEGACY_BASELINE_TYPE']
old_baseline = 'urn:sahool:processing-run:run_'+hashlib.sha256(f'fld_probe|ndvi|{obs_ref}|{kind}'.encode()).hexdigest()[:24]
old_ref = 'urn:sahool:anomaly:anomaly_'+hashlib.sha256(f'fld_probe|ndvi|{obs_ref}|{old_baseline}|-0.3'.encode()).hexdigest()[:24]
evidence_ref = 'urn:sahool:evidence:evd_original'
payload = dict(anomaly_ref=old_ref,tenant_id=tenant,field_id='fld_probe',season_id='sea_probe',primary_observation_ref=obs_ref,baseline_run_ref=old_baseline,signal_type='ndvi_decline',confidence='0.7')
store.upsert_detected(payload)
store.transition(old_ref,'verification_requested',expected_version=1,task_ref='task_original')
store.transition(old_ref,'confirmed',expected_version=2,patch={'verification_evidence_refs':[evidence_ref], 'verification_completed_at':'2026-07-03T00:00:00+00:00'})
async def baselines(*args): return comparisons
anomalies._baselines = baselines
class NeverCreate:
    async def create_scouting_task(self, **kwargs): raise AssertionError('duplicate scouting task')
anomalies._bridge = NeverCreate()
client = TestClient(main.app)
response = client.post('/v1/fields/fld_probe/signal-anomalies/detect',headers=headers,json={'season_id':'sea_probe','auto_request_verification':True})
assert response.status_code == 200, response.text
assert response.json()['anomalies'][0]['anomaly_ref'] == old_ref
assert response.json()['anomalies'][0]['status'] == 'confirmed'
assert len(store.list(tenant,'fld_probe','sea_probe')) == 1
metadata = {'evidence_ref':evidence_ref,'tenant_id':tenant,'source_system':'task-service','evidence_type':'ground_verification','relation_type':'corroborating','captured_at':'2026-07-02T10:00:00Z','content_hash':'a'*64,'verification_state':'verified'}
body = {'expected_version':3,'task_ref':'task_original','verification_result':'confirmed','evidence_refs':[evidence_ref],'evidence':[metadata],'completed_at':'2026-07-03T00:00:00Z'}
url = '/v1/anomalies/'+old_ref+'/verification-results'
assert client.post(url,headers={**headers,'X-Task-Service-Token':'wrong'},json=body).status_code == 403
trusted = {**headers,'X-Task-Service-Token':'trusted-callback'}
assert client.post(url,headers=trusted,json={**body,'evidence':None}).status_code == 422
assert client.post(url,headers=trusted,json={**body,'task_ref':'task_other'}).status_code == 409
assert client.post(url,headers=trusted,json={**body,'evidence':[{**metadata,'tenant_id':str(UUID(int=2))}]}).status_code == 403
assert client.post(url,headers=trusted,json={**body,'expected_version':2}).status_code == 409
assert store.get(old_ref)['aggregate_version'] == 3
response = client.post(url,headers=trusted,json=body)
assert response.status_code == 200, response.text
record = response.json()
assert record['status'] == 'confirmed' and record['aggregate_version'] == 4
assert record['payload']['verification_completed_at'] == '2026-07-03T00:00:00+00:00'
diagnosis = build_diagnosis(anomaly_record=record,tenant_id=UUID(tenant))
assert diagnosis.evidence_bundle.evidence[0].content_hash == 'a'*64
assert diagnosis.evidence_bundle.evidence[0].captured_at == datetime(2026,7,2,10,tzinfo=UTC)
assert client.post(url,headers=trusted,json={**body,'expected_version':4}).status_code == 409
"""
    env = {
        **os.environ,
        "JWT_SECRET": "s" * 64,
        "JWT_PUBLIC_KEY": "",
        "SAHOOL_ENV": "test",
        "LEGACY_BASELINE_TYPE": legacy_baseline_type,
        "VEGETATION_ANOMALY_STORE": "sqlite",
        "VEGETATION_ANOMALY_DB_PATH": str(tmp_path / "legacy.db"),
        "PYTHONPATH": os.pathsep.join(
            str(ROOT / p)
            for p in ["services/vegetation-analysis-service", "services/indicators-service", ""]
        ),
    }
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.asyncio
async def test_timeline_encodes_field_id_as_one_url_segment(monkeypatch):
    import httpx

    seen = []
    field = "fld_a/b?query=1#fragment"
    real = httpx.AsyncClient

    async def upstream(request):
        seen.append(request)
        assert b"fld_a%2Fb%3Fquery%3D1%23fragment/" in request.url.raw_path
        if request.url.path.endswith("/seasons"):
            return httpx.Response(
                200,
                json=[{"field_id": field, "season_id": "sea_probe", "sowing_date": "2026-07-01"}],
            )
        asked = dict(request.url.params)
        assert asked.pop("before") > asked.pop("since") == "2026-07-01"
        assert asked == {"index": "ndvi"}
        return httpx.Response(200, json={"available": False, "real_data": False})

    monkeypatch.setattr(T, "RASTER_SERVICE_TOKEN", "test-token")
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(upstream), **kw)
    )
    assert (
        await T.fetch_canonical_timeline(
            field_id=field,
            tenant_id=UUID(int=1),
            season_id="sea_probe",
            indicators=["ndvi"],
            authorization="Bearer owner",
        )
        == []
    )
    assert len(seen) == 2


def _revision_point(day, mean, algorithm, qa, geometry=4):
    return {
        "datetime": day,
        "mean": mean,
        "valid_pixel_ratio": 0.95,
        "coverage_ratio": 0.95,
        "cloud_pct": 0,
        "scene_id": f"S2B_FIXTURE_{day}",
        "geometry_revision": geometry,
        "algorithm_version": algorithm,
        "qa_mask_version": qa,
    }


def _timeline_signals(points):
    rows = T.canonicalize_timeseries(
        field_id="fld_probe",
        tenant_id=UUID(int=1),
        season_id="sea_probe",
        indicator_code="ndvi",
        points=points,
    )
    comparisons = B.build_baselines(
        field_id="fld_probe", indicator="ndvi", entries=[x.model_dump(mode="json") for x in rows]
    )
    signals = A.detect_signals(
        field_id="fld_probe", indicator="ndvi", comparisons=[x.to_dict() for x in comparisons]
    )
    return comparisons, signals


def test_processing_version_transition_is_not_a_crop_decline():
    # RS-F05 at 435be0f6: 0.60 under band_math/1 + scl/1 then 0.42 under band_math/2 +
    # scl/2 produced a -30% "critical" NDVI decline; the algorithm identity was collapsed
    # into the generic "raster-timeseries-real-only".
    comparisons, signals = _timeline_signals(
        [
            _revision_point("2026-11-01", 0.60, "sahool.band_math/1", "sentinel2_scl/1"),
            _revision_point("2026-11-11", 0.42, "sahool.band_math/2", "sentinel2_scl/2"),
        ]
    )
    assert comparisons == [] and signals == []


@pytest.mark.parametrize(
    "change",
    [
        {"algorithm_version": "sahool.band_math/2"},
        {"qa_mask_version": "landsat_qa_pixel/2"},
        {"geometry_revision": 5},
    ],
)
def test_any_single_revision_change_splits_the_series(change):
    old = _revision_point("2026-11-01", 0.60, "sahool.band_math/1", "sentinel2_scl/1")
    new = {**_revision_point("2026-11-11", 0.42, "sahool.band_math/1", "sentinel2_scl/1"), **change}
    assert _timeline_signals([old, new]) == ([], [])


def test_same_revision_series_still_signals_a_decline():
    # Positive control: the identical drop under one product revision is still detected.
    comparisons, signals = _timeline_signals(
        [
            _revision_point("2026-11-01", 0.60, "sahool.band_math/2", "sentinel2_scl/2"),
            _revision_point("2026-11-11", 0.42, "sahool.band_math/2", "sentinel2_scl/2"),
        ]
    )
    assert comparisons and signals and signals[0].signal_type == "ndvi_decline"
    assert "comparable_processing_revision" in comparisons[0].reason_codes


def test_mixed_history_compares_only_the_current_revision():
    comparisons, _ = _timeline_signals(
        [
            _revision_point("2026-10-20", 0.90, "sahool.band_math/1", "sentinel2_scl/1"),
            _revision_point("2026-10-28", 0.58, "sahool.band_math/2", "sentinel2_scl/2"),
            _revision_point("2026-11-05", 0.60, "sahool.band_math/2", "sentinel2_scl/2"),
        ]
    )
    robust = next(c for c in comparisons if c.baseline_type == "historical_robust_median")
    assert robust.sample_size == 1 and str(robust.expected_value) == "0.58"
