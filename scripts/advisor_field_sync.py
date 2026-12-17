"""Synchronize selected local v27 fields via the authenticated /api/v1 gateway.

Read-only unless --apply. SAHOOL_ACCESS_TOKEN must hold a user access token.
Never uploads field data to the shared reference corpus. Output is a scoped
evidence check, never a certification or permission to act.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import ssl
import subprocess
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

GATEWAY_TIMEOUT_SECONDS = 65


class Blocked(Exception):
    """Only fixed codes, never response text or credentials."""


def require(ok, code):
    if not ok:
        raise Blocked(code)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise Blocked("redirect_refused")


def gateway(url, token, ca_file=None):
    origin = urlsplit(url)
    require(
        origin.scheme in {"http", "https"}
        and origin.hostname in {"localhost", "127.0.0.1", "::1"}
        and origin.username is None
        and origin.password is None
        and origin.path in ("", "/")
        and not origin.query
        and not origin.fragment
        and "\\" not in url
        and not any(c.isspace() for c in url),
        "local_gateway_origin_required",
    )
    require(token and not any(c.isspace() for c in token), "SAHOOL_ACCESS_TOKEN_required")
    ssl_context = ssl.create_default_context(cafile=ca_file)
    opener = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler(context=ssl_context))

    def call(path, *, params=None, body=None, method="GET", key=None):
        target = url.rstrip("/") + "/api/v1" + path
        if params:
            target += "?" + urlencode(params)
        headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
        if key:
            headers["Idempotency-Key"] = key
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, allow_nan=False).encode()
        request = Request(target, data=data, method=method, headers=headers)
        try:
            with opener.open(request, timeout=GATEWAY_TIMEOUT_SECONDS) as response:
                raw = response.read(2_000_001)
                require(len(raw) <= 2_000_000, "response_too_large")
                return json.loads(raw)
        except HTTPError as exc:
            if exc.code == 404 and path == "/automation/weather/cached":
                return {"found": False}
            raise Blocked("http_" + str(exc.code)) from None
        except (ValueError, OSError) as exc:
            raise Blocked("gateway_unavailable_or_invalid") from exc

    return call


def number(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def day(value):
    try:
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        return None


def scoped(payload, tenant, field):
    require(
        isinstance(payload, dict)
        and payload.get("field_id") == field
        and payload.get("tenant_id", tenant) == tenant,
        "scope_mismatch",
    )


def valid_season(season, today):
    crops = season.get("crops")
    sow = day(season.get("sowing_date"))
    end = season.get("season_end")
    return (
        isinstance(crops, list)
        and len(crops) == 1
        and all(
            isinstance(v, str) and v.strip()
            for v in (crops[0], season.get("cultivar"), season.get("irrigation_type"))
        )
        and sow is not None
        and sow <= today
        and (end is None or (day(end) is not None and today <= day(end)))
    )


def add_season(call, path, tenant, field, record, today):
    """Stage first. The ordinary active POST closes the previous season even on a race."""
    scoped(record, tenant, field)
    require(record.get("tenant_id") == tenant, "season_tenant_required")
    spec = {k: v for k, v in record.items() if k not in {"tenant_id", "field_id"}}
    require(
        set(spec) <= {"crops", "cultivar", "sowing_date", "irrigation_type", "season_end"}
        and valid_season(spec, today),
        "invalid_season_spec",
    )
    existing = call(path + "/seasons")
    require(isinstance(existing, list), "unknown_seasons")
    for item in existing:
        scoped(item, tenant, field)
        if item.get("status") == "active" and all(item.get(k) == v for k, v in spec.items()):
            return item["season_id"]
    require(not existing, "existing_seasons_review_required")
    key = uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(record, sort_keys=True))
    staged = call(
        path + "/seasons", body={**spec, "initial_status": "planned"}, method="POST", key=str(key)
    )
    scoped(staged, tenant, field)
    sid = staged.get("season_id")
    require(
        staged.get("status") == "planned"
        and re.fullmatch(r"ssn_[0-9a-f]{12}", sid or "")
        and all(staged.get(k) == v for k, v in spec.items()),
        "planned_season_not_confirmed",
    )
    # v64 initializes row_version to 1. PATCH refuses supersession (409).
    active = call(
        f"{path}/seasons/{sid}", body={"status": "active", "base_version": 1}, method="PATCH"
    )
    scoped(active, tenant, field)
    require(
        active.get("season_id") == sid and active.get("status") == "active",
        "active_season_not_confirmed",
    )
    return sid


def local_platform(container):
    from runtime.v27_optional_services import PLATFORM, docker, local_host, snapshot

    host = local_host()
    require(re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9._-]*", container), "bad_container")
    cid = snapshot(host)[PLATFORM].id
    require(
        docker(host, "container", "inspect", "--format", "{{.Id}}", container) == cid,
        "wrong_platform_container",
    )
    return host, cid


def platform_job(target, script, selectors):
    """Send only job selectors via stdin to the verified local platform."""
    host, cid = target
    source = Path(__file__).with_name(script).read_text(encoding="utf-8")
    proc = subprocess.run(
        ["docker", host, "exec", "-i", cid, "python", "-c", source],
        input=json.dumps(selectors, allow_nan=False).encode(),
        capture_output=True,
        timeout=75,
        check=False,
    )
    require(proc.returncode == 0, "platform_job_not_verified")
    return json.loads(proc.stdout)


def run_weather(target, field, point):
    return platform_job(target, "advisor_weather_cell.py", {"field_id": field, **point})


def run_projection(target, tenant, field, scene):
    result = platform_job(
        target,
        "advisor_ndvi_projection.py",
        {
            "tenant_id": tenant,
            "field_id": field,
            "scene_id": scene["scene_id"],
            "acquisition_date": scene["acquisition_date"],
        },
    )
    require(
        isinstance(result, dict)
        and result.get("result")
        in ("projected", "already_current", "owner_function_or_role_unavailable"),
        "projection_failed",
    )
    return result["result"]


def check_scene(pack, today):
    timeline = pack.get("imagery_timeline") or {}
    quality = timeline.get("ndvi_grid_quality") or {}
    acquired = day(quality.get("acquisition_date"))
    sid = quality.get("scene_id")
    ndvi = (timeline.get("per_indicator") or {}).get("ndvi") or {}
    # The date catalogue collapses multiple COGs into a daily representative.
    # Only the signed grid supplies the scene, cloud and source-pixel statistics.
    identity = quality.get("grid_identity")
    revision = identity.get("geometry_revision") if isinstance(identity, dict) else None
    matched = any(
        isinstance(row, dict)
        and row.get("has_cog") is True
        and row.get("date") == quality.get("acquisition_date")
        for row in ndvi.get("dates") or []
    )
    if (
        not matched
        or not acquired
        or not 0 <= (today - acquired).days <= 5
        or not re.fullmatch(r"cdse:sh:[0-9]+", sid or "")
        or quality.get("signed_ndvi_verified") is not True
        or type(revision) is not int
        or revision < 0
        or not re.fullmatch(
            r"cdse-evalscript-sha256:[0-9a-f]{64}", quality.get("algorithm_version") or ""
        )
        or quality.get("qa_mask_version")
        not in ("cdse-native-scl-datamask/2", "cdse-native-scl-datamask/3")
        or not number(quality.get("valid_pixel_ratio"), 0.0000001, 1)
        or not number(quality.get("coverage_ratio"), 0.0000001, 1)
        or not number(quality.get("cloud_pct"), 0, 100)
        or not number(quality.get("source_pixel_mean"), -1, 1)
        or not any(number(v, -1, 1) for row in timeline.get("ndvi_grid") or [] for v in row)
    ):
        return None
    return {
        key: quality[key]
        for key in (
            "scene_id",
            "acquisition_date",
            "algorithm_version",
            "qa_mask_version",
            "source_pixel_mean",
            "cloud_pct",
            "valid_pixel_ratio",
            "coverage_ratio",
        )
    }


def check_weather(observation, point, now):
    if observation.get("found") is not True or observation.get("is_stale") is not False:
        return False
    try:
        dt = datetime.fromisoformat(observation["observed_at"].replace("Z", "+00:00"))
        return (
            dt.tzinfo is not None
            and 0 <= (now - dt).total_seconds() <= 3600
            and observation.get("quality_status") == "validated"
            and all(round(observation[k], 3) == round(point[k], 3) for k in ("lat", "lon"))
            and (observation.get("data") or {}).get("source") == "weather-service"
            and bool(observation["data"].get("canonical_state_id"))
        )
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return False


def forecast_dates(view, point, now):
    offset = view.get("utc_offset_seconds")
    if not number(offset, -43200, 50400):
        return []
    today = (now + timedelta(seconds=offset)).date()
    days = [day(row.get("date")) for row in view.get("days") or []]
    if (
        view.get("quality_status") != "validated"
        or not view.get("canonical_state_id")
        or view.get("product") != "forecast"
        or any((view.get("location") or {}).get(k) != v for k, v in point.items())
        or len(days) < 2
        or days != [today + timedelta(days=i) for i in range(len(days))]
    ):
        return []
    return [d.isoformat() for d in days]


def sync_field(call, args, field, record, report):
    tenant = args.tenant_id
    require(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", field), "invalid_field_id")
    path = "/fields/" + field
    info = call(path)
    scoped(info, tenant, field)
    point = {k: info.get(k) for k in ("lat", "lon")}
    require(
        number(point["lat"], -90, 90)
        and number(point["lon"], -180, 180)
        and info.get("farm_id")
        and (info.get("geometry") or {}).get("coordinates"),
        "missing_field_metadata_or_geometry",
    )

    def memory():
        pack = call(path + "/ai-context-pack", params={"days": 30, "include_events": "false"})
        scoped(pack, tenant, field)
        require(pack.get("tenant_id") == tenant, "missing_tenant")
        # The owner assembles this pack on demand within one gateway request.
        try:
            generated = datetime.fromisoformat(pack.get("generated_at"))
            age = (datetime.now(UTC) - generated).total_seconds()
        except (TypeError, ValueError, OverflowError) as exc:
            raise Blocked("unverified_memory_timestamp") from exc
        require(0 <= age <= GATEWAY_TIMEOUT_SECONDS, "unverified_memory_timestamp")
        profile = pack.get("field_profile")
        scoped(profile, tenant, field)
        require(
            all(profile.get(k) == v for k, v in point.items())
            and profile.get("farm_id", info["farm_id"]) == info["farm_id"],
            "field_profile_changed",
        )
        if pack.get("active_season") is not None:
            scoped(pack["active_season"], tenant, field)
        return pack

    pack = memory()
    today = datetime.now(UTC).date()
    if record is not None:
        require(args.apply, "season_requires_apply")
        report["season_requested"] = add_season(call, path, tenant, field, record, today)
    if args.apply:
        status = call(
            "/automation/weather/register", method="POST", params={"field_id": field, **point}
        )
        scoped(status, tenant, field)
        require(
            status.get("registered") is True and all(status.get(k) == v for k, v in point.items()),
            "weather_registration_failed",
        )
        report["weather_registered"] = True
        if not check_scene(pack, today):
            action = call(path + "/imagery/refresh", method="POST", body={})
            scoped(action, tenant, field)
            report["cdse_queued"] = (
                action.get("provider") == "cdse" and action.get("queued") is True
            )
            if not report["cdse_queued"]:
                report["missing"].append("cdse_not_queued")
    observation = None
    if args.weather_container:
        try:
            observation = run_weather(args.weather_target, field, point)
            report["weather_db_readback"] = True
        except (Blocked, subprocess.TimeoutExpired, OSError, ValueError):
            report["weather_db_readback"] = False
            report["missing"].append("weather_job_unconfirmed")
    deadline = time.monotonic() + args.wait_seconds
    if args.apply:
        pack = memory()
    scene = check_scene(pack, today)
    while not scene and time.monotonic() < deadline and report.get("cdse_queued", True):
        time.sleep(min(10, max(0, deadline - time.monotonic())))
        pack = memory()
        scene = check_scene(pack, today)

    missing = report["missing"]
    readiness = pack.get("readiness") or {}
    report["memory_warning_count"] = len(readiness.get("warnings") or [])
    if readiness.get("complete") is not True or report["memory_warning_count"]:
        missing.append("partial_field_memory")
    region = pack["field_profile"].get("region")
    if not isinstance(region, str) or not region.strip():
        missing.append("owner_region")
    report["cdse_ndvi"] = scene
    if not scene:
        missing.append("recent_signed_ndvi_with_scene_cloud_coverage")
    elif getattr(args, "project_ndvi", False):
        require(
            args.apply and args.weather_container and report.get("weather_registered") is True,
            "projection_requires_registration",
        )
        try:
            result = run_projection(args.weather_target, tenant, field, scene)
            report["ndvi_projection"] = result
            if result == "owner_function_or_role_unavailable":
                missing.append(result)
        except (Blocked, subprocess.TimeoutExpired, OSError, ValueError):
            missing.append("ndvi_projection_unconfirmed")
    season = pack.get("active_season") or {}
    report["active_season_id"] = season.get("season_id")
    if (
        not valid_season(season, today)
        or season.get("status") != "active"
        or not season.get("season_id")
        or season.get("tenant_id") != tenant
        or report.get("season_requested", season.get("season_id")) != season.get("season_id")
    ):
        missing.append("verified_active_season")
    knowledge = pack.get("crop_knowledge") or {}
    sources = [
        s
        for s in knowledge.get("source_ids") or []
        if isinstance(s, str) and re.match(r"^source:FAO[- _]?56\b", s, re.I)
    ]
    report["fao_catalog_sources"] = sources
    report["owner_crop_id"] = knowledge.get("crop_id")
    if (
        not sources
        or not isinstance(knowledge.get("crop_id"), str)
        or not knowledge["crop_id"].strip()
        or knowledge.get("status") != "reference_only"
        or knowledge.get("decision_authority") != "none"
        or not knowledge.get("knowledge_digest")
    ):
        missing.append("fao_crop_reference")
    if observation is None:
        observation = call("/automation/weather/cached", params=point)
    report["observed_at"] = observation.get("observed_at")
    now = datetime.now(UTC)
    if not check_weather(observation, point, now):
        missing.append("validated_current_weather")
    if (pack.get("weather_history") or {}).get("available") is not True:
        missing.append("weather_history")
    try:
        forecast = call("/weather/forecast", params={**point, "days": 7})
    except Blocked:
        forecast = {}
    report["forecast_dates"] = forecast_dates(forecast, point, now)
    report["forecast_snapshot"] = forecast.get("canonical_state_id")
    if not report["forecast_dates"]:
        missing.append("dated_weather_forecast")
    if args.apply:
        # This GET recomputes and persists the platform read model.
        state = call(path + "/state")
        scoped(state, tenant, field)
        if not number((state.get("inputs") or {}).get("weather_age_hours"), 0, 1):
            missing.append("persistent_weather_for_field")
        remote = state.get("remote_sensing") or {}
        if (
            not scene
            or remote.get("ndvi_date") != scene["acquisition_date"]
            or remote.get("available") is not True
            or not number(remote.get("ndvi_mean"), -1, 1)
            # raster-service source_pixel_stats publishes four decimal places.
            or round(remote["ndvi_mean"], 4) != scene["source_pixel_mean"]
        ):
            missing.append("matching_persisted_ndvi")
        report["field_state"] = state.get("validity")
        if state.get("validity") not in ("valid", "degraded"):
            missing.append("field_state_incomplete")
    report["memory_generated_at"] = pack.get("generated_at")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="https://localhost")
    parser.add_argument("--ca-file", help="Trusted local CA file for the HTTPS gateway")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--field-id", required=True, action="append")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--season-json", type=Path, help="One verified record, one selected field")
    parser.add_argument("--weather-container", help="Local v27 platform container, apply only")
    parser.add_argument(
        "--project-ndvi",
        action="store_true",
        help="Project a verified CDSE mean via the existing v307 owner. Requires --apply and --weather-container.",
    )
    parser.add_argument("--wait-seconds", type=int, default=0)
    args = parser.parse_args()
    report = {"tenant_id": args.tenant_id, "apply": args.apply, "fields": [], "certified": False}
    try:
        require(str(uuid.UUID(args.tenant_id)) == args.tenant_id, "invalid_tenant")
        require(0 <= args.wait_seconds <= 600, "invalid_wait")
        require(not args.weather_container or args.apply, "weather_job_requires_apply")
        require(
            not args.project_ndvi or (args.apply and args.weather_container),
            "projection_requires_apply_and_local_platform",
        )
        require(
            not args.season_json or (args.apply and len(args.field_id) == 1), "one_season_per_apply"
        )
        record = (
            json.loads(args.season_json.read_text(encoding="utf-8-sig"))
            if args.season_json
            else None
        )
        require(not args.season_json or isinstance(record, dict), "invalid_season_record")
        call = gateway(args.base_url, os.getenv("SAHOOL_ACCESS_TOKEN"), args.ca_file)
        require(
            call("/auth/me")["user"]["tenant_id"] == args.tenant_id, "wrong_authenticated_tenant"
        )
        args.weather_target = (
            local_platform(args.weather_container) if args.weather_container else None
        )
        for field in dict.fromkeys(args.field_id):
            row = {"field_id": field, "missing": []}
            report["fields"].append(row)
            try:
                sync_field(call, args, field, record, row)
            except Blocked as exc:
                row["missing"].append(str(exc))
            except Exception as exc:
                row["missing"].append("unverified_" + type(exc).__name__)
    except Blocked as exc:
        report["reason"] = str(exc)
    except Exception as exc:
        report["reason"] = "preflight_" + type(exc).__name__
    passed = "reason" not in report and all(not row["missing"] for row in report["fields"])
    report["status"] = ("PASS_SCOPED" if args.apply else "READ_ONLY_SCOPED") if passed else "HOLD"
    print(json.dumps(report, allow_nan=False))
    return 0 if passed else 2


if __name__ == "__main__":
    raise SystemExit(main())
