"""Local v27 profile and recovery contract. Docker calls are simulated."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from scripts.runtime import v27_optional_services as tool

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]
BOT, WORKER, PLATFORM = tool.BOT, tool.WORKER, tool.PLATFORM
SECRET = "must-never-be-disclosed"


def test_overlay_is_registered_and_changes_only_profiles():
    local = "docker-compose.v27.local.yml"
    roster = json.loads(
        (ROOT / "docs/architecture/compose_file_roster.json").read_text(encoding="utf-8")
    )
    assert roster["files"][local]["role"] == "overlay"
    assert "scripts/runtime/v27_optional_services.py" in roster["files"][local]["consumers"]
    overlay = yaml.safe_load((ROOT / local).read_text(encoding="utf-8"))
    assert overlay == {"services": {n: {"profiles": [p]} for n, p in tool.PROFILES.items()}}
    base = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))["services"]
    for name in (BOT, WORKER):
        assert base[name]["healthcheck"]
        assert not any(name in spec.get("depends_on", {}) for spec in base.values())
    for name in (PLATFORM, WORKER):
        assert base[name]["environment"][tool.FLAG] == "${FEATURE_NATS_PUBLISHERS:-false}"


def test_missing_env_names_aggregated_without_leaking_values(tmp_path, monkeypatch, capsys):
    (tmp_path / ".env").write_text(f"X={SECRET}\n", encoding="utf-8")
    (tmp_path / "docker-compose.v9.yml").write_text(
        "services:\n  api:\n    image: ${X:?X}:${ABSENT_ONE:?X}\n", encoding="utf-8"
    )
    (tmp_path / "docker-compose.v27.local.yml").write_text(
        "services:\n  api:\n    image: ${ABSENT_TWO:?Y}\n", encoding="utf-8"
    )
    monkeypatch.setattr(tool, "ROOT", tmp_path)
    monkeypatch.setattr(tool, "docker", lambda *args: pytest.fail("must not call Docker"))
    assert tool.main(["--apply"]) == 1
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert json.loads(captured.out)["missing_names"] == ["ABSENT_ONE", "ABSENT_TWO"]


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(tool.env_doctor, "check_compose_required_vars", lambda *args: None)
    fixture = SimpleNamespace(
        host="npipe:////./pipe/dockerDesktopLinuxEngine",
        desired={
            PLATFORM: {tool.FLAG: "false"},
            BOT: {tool.TOKEN: ""},
            WORKER: {tool.FLAG: "false"},
        },
        rows={},
        calls=[],
        active=[PLATFORM],
        confirm=True,
        reject=False,
    )
    for i, (name, env) in enumerate(fixture.desired.items(), 1):
        fixture.rows[name] = {
            "Id": str(i) * 64,
            "State": {
                "Status": "restarting" if name == BOT else "running",
                "Health": {"Status": "unhealthy" if name == WORKER else "healthy"},
            },
            "Config": {
                "Labels": {
                    "com.docker.compose.project": "v27",
                    "com.docker.compose.oneoff": "False",
                    "com.docker.compose.service": name,
                    "com.docker.compose.project.working_dir": str(ROOT),
                },
                "Env": [f"{k}={v}" for k, v in env.items()] + [f"OTHER={SECRET}"],
            },
        }

    def fake(*cmd):
        fixture.calls.append(cmd)
        if cmd[0] == "context":
            return fixture.host
        assert cmd[0] == "--host=" + fixture.host
        if "compose" in cmd:
            assert cmd[1:4] == ("compose", "-p", "v27")
            assert "docker-compose.v27.local.yml" in cmd
            if "--services" in cmd:
                assert not any(p in cmd for p in tool.PROFILES.values())
                return "\n".join(fixture.active)
            assert all(p in cmd for p in tool.PROFILES.values())
            if "config" in cmd:
                if fixture.reject:
                    raise ValueError(SECRET)
                return json.dumps(
                    {"services": {n: {"environment": e} for n, e in fixture.desired.items()}}
                )
            pytest.fail("unexpected Compose command")
        if cmd[1:3] == ("container", "ls"):
            assert "label=com.docker.compose.project=v27" in cmd
            name = cmd[-1].split("=")[-1]
            return fixture.rows.get(name, {}).get("Id", "")
        if cmd[1:3] == ("container", "inspect"):
            return json.dumps(list(fixture.rows.values()))
        assert cmd[1:3] == ("container", "stop")
        assert fixture.rows[PLATFORM]["Id"] not in cmd
        if fixture.confirm:
            for row in fixture.rows.values():
                if row["Id"] in cmd:
                    row["State"]["Status"] = "exited"
        return ""

    monkeypatch.setattr(tool, "docker", fake)
    return fixture


def test_dry_run_and_apply_are_scoped_idempotent_and_redacted(runtime, capsys):
    assert tool.main(["--gpu"]) == 1
    assert not any("stop" in cmd for cmd in runtime.calls)
    assert any("docker-compose.v9.gpu.yml" in cmd for cmd in runtime.calls)
    assert set(json.loads(capsys.readouterr().out)["stop_candidates"]) == {BOT, WORKER}
    assert tool.main(["--apply"]) == 0
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert set(json.loads(captured.out)["stopped"]) == {BOT, WORKER}
    assert tool.main(["--apply"]) == 0
    assert len([cmd for cmd in runtime.calls if "stop" in cmd]) == 1


@pytest.mark.parametrize(
    "defect", ["host", "oneoff", "project", "directory", "mismatch", "config", "missing", "unknown"]
)
def test_mismatches_never_trigger_writes(runtime, capsys, defect):
    labels = runtime.rows[BOT]["Config"]["Labels"]
    if defect == "host":
        runtime.host = "ssh://elsewhere"
    elif defect == "oneoff":
        labels["com.docker.compose.oneoff"] = "true"
    elif defect == "project":
        labels["com.docker.compose.project"] = "elsewhere"
    elif defect == "directory":
        labels["com.docker.compose.project.working_dir"] = str(ROOT.parent)
    elif defect == "mismatch":
        runtime.rows[BOT]["Config"]["Env"].append(f"{tool.TOKEN}={SECRET}")
    elif defect == "config":
        runtime.reject = True
    elif defect == "missing":
        runtime.rows.pop(PLATFORM)
    elif defect == "unknown":
        runtime.desired[PLATFORM][tool.FLAG] = "error"
    assert tool.main(["--apply"]) == 1
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert not any("stop" in cmd for cmd in runtime.calls)


def test_existing_configured_services_are_left_running(runtime, capsys):
    for name, env in runtime.desired.items():
        key, value = (tool.TOKEN, SECRET) if name == BOT else (tool.FLAG, "true")
        env[key] = value
        runtime.rows[name]["Config"]["Env"] = [f"{key}={value}"]
        runtime.rows[name]["State"]["Status"] = "running"
        runtime.rows[name]["State"]["Health"]["Status"] = "healthy"
    assert tool.main(["--apply"]) == 0
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert set(json.loads(captured.out)["configured_profiles"]) == set(tool.PROFILES.values())
    assert not any("stop" in cmd for cmd in runtime.calls)


def test_false_success_after_stop_is_rejected(runtime, capsys):
    runtime.confirm = False
    assert tool.main(["--apply"]) == 1
    assert json.loads(capsys.readouterr().out)["blocked"] == "stop_not_confirmed"


def test_emergency_mode_can_stop_known_faults_but_cannot_pass_broken_compose(
    runtime, capsys, monkeypatch
):
    def missing(root, checks, paths, env):
        checks.append(
            SimpleNamespace(
                name="compose-required-vars",
                status="fail",
                detail={"missing_names": ["PLATFORM_EDGE_TOKEN"]},
            )
        )

    monkeypatch.setattr(tool.env_doctor, "check_compose_required_vars", missing)
    assert tool.main(["--stop-unconfigured"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["blocked"] == "compose_inputs_incomplete"
    assert report["missing_names"] == ["PLATFORM_EDGE_TOKEN"]
    assert set(report["stopped"]) == {BOT, WORKER}
    assert not any("compose" in cmd for cmd in runtime.calls)


@pytest.mark.parametrize("case", ["starting", "published", "token", "not_restarting"])
def test_emergency_mode_must_match_the_live_fault(runtime, capsys, case):
    if case == "starting":
        runtime.rows[WORKER]["State"]["Health"]["Status"] = "starting"
    elif case == "published":
        runtime.rows[PLATFORM]["Config"]["Env"] = [f"{tool.FLAG}=true"]
    elif case == "token":
        runtime.rows[BOT]["Config"]["Env"] = [f"{tool.TOKEN}={SECRET}"]
    else:
        runtime.rows[BOT]["State"]["Status"] = "running"
    assert tool.main(["--stop-unconfigured"]) == 1
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert json.loads(captured.out)["stopped"] == (
        [BOT] if case in {"starting", "published"} else [WORKER]
    )


def test_inherited_profiles_must_not_enable_unconfigured_services(runtime, capsys):
    runtime.active.append(BOT)
    assert tool.main(["--apply"]) == 1
    assert json.loads(capsys.readouterr().out)["blocked"] == "unconfigured_profile_selected"
    assert not any("stop" in cmd for cmd in runtime.calls)


def test_configured_running_but_unhealthy_worker_fails(runtime, capsys):
    runtime.rows.pop(BOT)
    for name in (PLATFORM, WORKER):
        runtime.desired[name][tool.FLAG] = "true"
        runtime.rows[name]["Config"]["Env"] = [f"{tool.FLAG}=true"]
    assert tool.main(["--apply"]) == 1
    assert json.loads(capsys.readouterr().out)["blocked"] == "configured_service_not_healthy"
    assert not any("stop" in cmd for cmd in runtime.calls)


@pytest.mark.parametrize(
    "case", ["first_restart", "loop", "stable", "replaced", "healthy", "token"]
)
def test_bot_startup_needs_current_restart_evidence(runtime, monkeypatch, capsys, case):
    import time

    runtime.rows.pop(WORKER)
    bot = runtime.rows[BOT]
    bot["State"] = {"Status": "running", "Health": {"Status": "starting"}}
    bot["RestartCount"] = 0 if case == "first_restart" else 751

    def tick(seconds):
        if case != "stable":
            bot["RestartCount"] += 1
        if case == "replaced":
            bot["Id"] = "a" * 64
        if case == "healthy":
            bot["State"]["Health"]["Status"] = "healthy"
        if case == "token":
            bot["Config"]["Env"] = [f"{tool.TOKEN}={SECRET}"]

    monkeypatch.setattr(time, "sleep", tick)
    code = tool.main(["--stop-unconfigured"])
    should_stop = case in {"first_restart", "loop"}
    assert code == (0 if should_stop else 1)
    assert any("stop" in cmd for cmd in runtime.calls) is should_stop
    assert SECRET not in capsys.readouterr().out
