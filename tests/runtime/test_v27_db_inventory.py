"""No Docker or database dependency. Exercise redaction, scope and query barriers."""

from __future__ import annotations

import json
import subprocess

import pytest

from scripts.runtime import v27_db_inventory as inventory

pytestmark = pytest.mark.unit
SECRET = "not-for-output"
CID = "a" * 64


@pytest.fixture
def payload():
    return {
        "read_only": True,
        "database_matches": True,
        "observed_at_utc": "2026-12-17T12:00:00Z",
        "tables": {
            t: {"status": "counted", "count": 0, "rls_enabled": False, "payload": SECRET}
            for t in inventory.TABLES
        },
        "unknown": SECRET,
    }


def test_read_only_transaction_and_reported_set():
    assert set(inventory.REPORTED) == {
        "fields",
        "seasons",
        "field_state",
        "field_indicators",
        "ndvi_timeseries",
        "weather_observations",
        "weather_forecasts",
        "crop_stages",
    }
    assert {
        "raster_assets",
        "stac_item_registry",
        "weather_automation_cache",
        "weather_automation_locations",
        "imagery_automation_fields",
    } <= set(inventory.ADDITIONAL)
    assert len(set(inventory.TABLES)) == len(inventory.TABLES)
    sql = inventory.SQL.strip()
    assert sql.startswith("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;")
    assert sql.endswith("ROLLBACK;")
    assert sql.index("row_security_active(") < sql.index("SELECT count(*) FROM ONLY public.%I")
    assert "has_table_privilege" in sql and "has_schema_privilege" in sql
    for name in inventory.TABLES:
        assert f"'{name}'" in sql


@pytest.fixture
def docker_calls(monkeypatch, payload):
    calls = []
    labels = {
        "com.docker.compose.project": "v27",
        "com.docker.compose.service": "sahool-postgres",
        "com.docker.compose.oneoff": "False",
        "com.docker.compose.project.working_dir": str(inventory.ROOT),
    }

    def docker(host, *args):
        assert host == "--host=unix:///var/run/docker.sock"
        calls.append(args)
        if args[:2] == ("container", "ls"):
            assert "label=com.docker.compose.project=v27" in args
            assert "label=com.docker.compose.service=sahool-postgres" in args
            return CID
        if args[:2] == ("container", "inspect"):
            assert args[-1] == CID
            return json.dumps(labels)
        assert args[:4] == ("exec", CID, "psql", "-XqAtw")
        assert args[-2:] == ("-c", inventory.SQL)
        assert args[args.index("-h") + 1] == "/var/run/postgresql"
        assert args[args.index("-d") + 1] == "sahool"
        return json.dumps(payload)

    monkeypatch.setattr(inventory, "local_host", lambda: "--host=unix:///var/run/docker.sock")
    monkeypatch.setattr(inventory, "docker", docker)
    return calls, labels


def test_zero_is_a_real_count_and_not_a_field_claim(docker_calls, payload, capsys):
    payload["tables"]["fields"]["count"] = 10
    assert inventory.main() == 0
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    report = json.loads(captured.out)
    assert report["reported"]["fields"]["count"] == 10
    assert report["reported"]["seasons"]["count"] == 0
    assert not report["field_evidence_verified"]
    assert report["incomplete"] == []
    assert len([c for c in docker_calls[0] if c[0] == "exec"]) == 1


@pytest.mark.parametrize(
    "reason", ["missing", "inaccessible", "rls_active", "unsupported_relation", "locked"]
)
def test_incomplete_counts_keep_reason_and_null(docker_calls, payload, capsys, reason):
    data = payload["tables"]["field_state"]
    data.update(status=reason, count=None, rls_enabled=reason == "rls_active")
    assert inventory.main() == 1
    report = json.loads(capsys.readouterr().out)
    assert report["reported"]["field_state"]["count"] is None
    assert report["reported"]["field_state"]["status"] == reason
    assert report["incomplete"] == ["field_state"]


@pytest.mark.parametrize("key", ["project", "service", "oneoff", "project.working_dir"])
def test_wrong_container_is_never_queried(docker_calls, capsys, key):
    calls, labels = docker_calls
    labels["com.docker.compose." + key] = SECRET
    assert inventory.main() == 1
    assert not any(c[0] == "exec" for c in calls)
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err


@pytest.mark.parametrize(
    "defect", ["flag", "database", "false_zero", "non_numeric", "timestamp", "missing_key"]
)
def test_malformed_output_is_rejected(docker_calls, payload, capsys, defect):
    if defect == "flag":
        payload["read_only"] = False
    if defect == "database":
        payload["database_matches"] = False
    if defect == "false_zero":
        payload["tables"]["fields"]["status"] = "rls_active"
    if defect == "non_numeric":
        payload["tables"]["fields"]["count"] = SECRET
    if defect == "timestamp":
        payload["observed_at_utc"] = SECRET
    if defect == "missing_key":
        del payload["tables"]["fields"]
    assert inventory.main() == 1
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert "blocked" in json.loads(captured.out)


def test_changed_container_and_timeout_are_redacted(docker_calls, monkeypatch, capsys):
    ids = iter([CID, "b" * 64])
    monkeypatch.setattr(inventory, "container_id", lambda host: next(ids))
    assert inventory.main() == 1
    assert json.loads(capsys.readouterr().out)["blocked"] == "postgres_container_changed"

    def timeout(host):
        raise subprocess.TimeoutExpired(SECRET, 60)

    monkeypatch.setattr(inventory, "container_id", timeout)
    assert inventory.main() == 1
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
