"""The state store reports only numeric memory gauges through the existing OTLP pipeline."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "monitoring/redis-state-memory.sh"
pytestmark = pytest.mark.unit


def test_state_probe_wiring_and_scrape():
    services = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))[
        "services"
    ]
    mount = "./monitoring/redis-state-memory.sh:/opt/monitoring/redis-state-memory.sh:ro"
    assert [name for name, service in services.items() if mount in service.get("volumes", [])] == [
        "sahool-redis-state"
    ]
    state = services["sahool-redis-state"]
    assert "--maxmemory-policy noeviction" in state["command"]
    check = state["healthcheck"]["test"][1]
    assert "ping | grep -qx PONG || exit 1" in check
    assert "timeout 2 sh /opt/monitoring/redis-state-memory.sh" in check
    assert check.endswith("|| true")
    collector = yaml.safe_load(
        (ROOT / "observability/otel-collector.yml").read_text(encoding="utf-8")
    )
    receiver = collector["receivers"]["otlp"]["protocols"]["http"]["endpoint"]
    assert receiver.endswith(":4318")
    pipeline = collector["service"]["pipelines"]["metrics"]
    assert "otlp" in pipeline["receivers"] and "prometheus" in pipeline["exporters"]
    port = collector["exporters"]["prometheus"]["endpoint"].split(":")[-1]
    prom = yaml.safe_load((ROOT / "prometheus/prometheus.yml").read_text(encoding="utf-8"))
    job = next(j for j in prom["scrape_configs"] if j["job_name"] == "otel-collector")
    assert f"sahool-otel-collector:{port}" in job["static_configs"][0]["targets"]
    assert "alerts.yml" in prom["rule_files"]


def _run(tmp_path, info):
    # Stub both tools. No Redis credentials, application keys or network are needed.
    for command, body in {
        "redis-cli": """
            [ "$REDISCLI_AUTH" = fixture ] || exit 1
            [ "$*" = "--user sahool-redis-admin --raw INFO memory" ] || exit 1
            printf '%s' "$INFO"
        """,
        "wget": """
            [ -z "${REDIS_PASSWORD:-}" ] && [ -z "${REDISCLI_AUTH:-}" ] || exit 1
            while [ "$#" -gt 0 ] && [ "$1" != --post-data ]; do shift; done
            [ "$3" = "http://sahool-otel-collector:4318/v1/metrics" ] || exit 1
            echo "$2"
        """,
    }.items():
        tool = tmp_path / command
        tool.write_text("#!/bin/sh\nset -eu\n" + body, encoding="utf-8")
        tool.chmod(0o700)
    return subprocess.run(
        ["sh", str(PROBE)],
        env={"PATH": f"{tmp_path}:{os.defpath}", "REDIS_PASSWORD": "fixture", "INFO": info},
        encoding="utf-8",
        capture_output=True,
        timeout=5,
    )


def test_only_memory_counts_and_source_timestamp_leave_redis(tmp_path):
    result = _run(tmp_path, "used_memory:76\r\nused_memory_rss:1000\r\nmaxmemory:100\r\n")
    assert result.returncode == 0
    assert "fixture" not in result.stdout
    metrics = json.loads(result.stdout)["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
    points = {m["name"]: m["gauge"]["dataPoints"][0] for m in metrics}
    seconds = points["sahool_redis_state_observed_seconds"]["asInt"]
    assert int(seconds) > 0
    assert {name: p["asInt"] for name, p in points.items()} == {
        "sahool_redis_state_used_bytes": "76",
        "sahool_redis_state_max_bytes": "100",
        "sahool_redis_state_observed_seconds": seconds,
    }
    assert all(p["timeUnixNano"] == seconds + "000000000" for p in points.values())


@pytest.mark.parametrize("info", ["NOAUTH", "used_memory:7", "used_memory:bad\nmaxmemory:8"])
def test_bad_read_never_refreshes_the_observation(tmp_path, info):
    result = _run(tmp_path, info)
    assert result.returncode != 0
    assert result.stdout == ""
