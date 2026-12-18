"""Check v27 Compose and stop unconfigured local optional services only by explicit opt-in.

No builds, container removal, secret generation or publisher activation. The
overlay gates the *next* Compose up. Profiles alone do not stop old containers.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import NamedTuple

if __package__:
    from . import env_doctor
else:
    import env_doctor

ROOT = Path(__file__).resolve().parents[2]
PLATFORM = "sahool-platform"
WORKER = "sahool-canonical-execution-learning-worker"
BOT = "sahool-telegram-bot"
PROFILES = {BOT: "v27-telegram", WORKER: "v27-learning"}
FLAG = "FEATURE_NATS_PUBLISHERS"
TOKEN = "TELEGRAM_BOT_TOKEN"


class Blocked(Exception):
    """Only constant, secret-free reason codes may leave this boundary."""


def docker(*args: str) -> str:
    # Compose and inspect may both return secrets, even on failure. Never echo
    # either stream or a raw exception. Only the redacted report goes to stdout.
    proc = subprocess.run(["docker", *args], cwd=ROOT, capture_output=True, timeout=60, check=False)
    if proc.returncode:
        raise Blocked("docker_command_failed")
    return proc.stdout.decode("utf-8").strip()


def local_host() -> str:
    if os.environ.get("DOCKER_HOST"):
        raise Blocked("unset_docker_host_use_local_context")
    host = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if not host.startswith(("unix:///", "npipe:////./pipe/")):
        raise Blocked("local_docker_required")
    return "--host=" + host


def enabled(env: dict, name: str) -> bool:
    if name == BOT:
        return bool((env.get(TOKEN) or "").strip())
    flag = str(env.get(FLAG, "")).lower()
    if flag not in {"true", "false", "1", "0"}:
        raise Blocked("missing_or_unknown_publisher_flag")
    return flag in {"true", "1"}


class Container(NamedTuple):
    id: str
    status: str
    enabled: bool
    health: str
    restarts: int = 0


def snapshot(host: str) -> dict[str, Container]:
    # This lookup must also work while Compose cannot interpolate the .env file.
    ids = []
    for name in (PLATFORM, BOT, WORKER):
        ids.extend(
            docker(
                host,
                "container",
                "ls",
                "--all",
                "--quiet",
                "--no-trunc",
                "--filter",
                "label=com.docker.compose.project=v27",
                "--filter",
                f"label=com.docker.compose.service={name}",
            ).split()
        )
    if not ids or not all(re.fullmatch("[a-f0-9]{64}", i) for i in ids):
        raise Blocked("missing_or_invalid_container_ids")
    rows = json.loads(docker(host, "container", "inspect", *ids))
    seen = {}
    for row in rows:
        labels = row["Config"]["Labels"]
        name = labels["com.docker.compose.service"]
        if (
            name not in {PLATFORM, WORKER, BOT}
            or name in seen
            or labels["com.docker.compose.project"] != "v27"
            or labels["com.docker.compose.oneoff"].lower() != "false"
            or not Path(labels["com.docker.compose.project.working_dir"]).is_absolute()
            or Path(labels["com.docker.compose.project.working_dir"]).resolve() != ROOT
            or row["Id"] not in ids
        ):
            raise Blocked("unexpected_project_directory_or_replica")
        env = dict(item.split("=", 1) for item in row["Config"]["Env"] if "=" in item)
        state = row["State"]
        seen[name] = Container(
            row["Id"],
            state["Status"],
            enabled(env, name),
            state.get("Health", {}).get("Status", ""),
            row.get("RestartCount", 0),
        )
    if PLATFORM not in seen or seen[PLATFORM].status != "running" or len(seen) != len(ids):
        raise Blocked("live_v27_platform_required")
    return seen


def candidate(name: str, live: dict[str, Container]) -> bool:
    if name not in live or live[name].enabled:
        return False
    if name == BOT:
        return live[BOT].status == "restarting"
    return (
        name == WORKER
        and not live[PLATFORM].enabled
        and live[WORKER].status == "running"
        and live[WORKER].health == "unhealthy"
    )


def stop_verified(host: str, live: dict[str, Container], report: dict) -> dict[str, Container]:
    targets = report["stop_candidates"]
    if not targets:
        return live
    # Pin IDs, so racing changes cannot stop a newly recreated service.
    report["stop_attempted"] = targets
    docker(host, "container", "stop", *(live[n].id for n in targets))
    after = snapshot(host)
    if after[PLATFORM].id != live[PLATFORM].id or any(
        n not in after or after[n].id != live[n].id or after[n].status != "exited" for n in targets
    ):
        raise Blocked("stop_not_confirmed")
    report["stopped"] = targets
    return after


def reconcile(args: argparse.Namespace, report: dict) -> None:
    paths = ["docker-compose.v9.yml"]
    if args.gpu:
        paths.append("docker-compose.v9.gpu.yml")
    paths.append("docker-compose.v27.local.yml")
    checks = []
    env_doctor.check_compose_required_vars(ROOT, checks, paths, args.env_file)
    report["failed_checks"] = [c.name for c in checks if c.status == "fail"]
    report["missing_names"] = sorted(
        {n for c in checks for n in (c.detail or {}).get("missing_names", [])}
    )
    if report["failed_checks"] and not args.stop_unconfigured:
        raise Blocked("compose_inputs_incomplete")
    host = local_host()
    current = snapshot(host)
    # A tokenless bot may be between restarts. Historical counts alone
    # cannot distinguish a past incident from an ongoing restart loop.
    bot = current.get(BOT)
    cycling = False
    if (
        bot
        and not bot.enabled
        and bot.status == "running"
        and bot.health == "starting"
        and type(bot.restarts) is int
        and bot.restarts >= 0
    ):
        time.sleep(2)
        again = snapshot(host)
        if {k: v.id for k, v in current.items()} != {k: v.id for k, v in again.items()}:
            raise Blocked("runtime_changed")
        current = again
        latest = current[BOT]
        cycling = (
            not latest.enabled
            and latest.status == "running"
            and latest.health == "starting"
            and type(latest.restarts) is int
            and latest.restarts > bot.restarts
        )
    report["stop_candidates"] = [
        n for n in PROFILES if candidate(n, current) or (n == BOT and cycling)
    ]
    if args.stop_unconfigured:
        # Only the two known runtime faults qualify. Never recreate a service
        # while configuration is incomplete. Preserve the independent failure.
        current = stop_verified(host, current, report)
        if report["failed_checks"]:
            raise Blocked("compose_inputs_incomplete")
    compose = ["compose", "-p", "v27", "--env-file", args.env_file]
    for path in paths:
        compose.extend(["-f", path])
    if args.gpu:
        compose.extend(["--profile", "gpu"])
    # An inherited COMPOSE_PROFILES=* can silently reactivate both services.
    active = set(docker(host, *compose, "config", "--services").splitlines())
    # Render both optional profiles for inspection, never for startup.
    for profile in PROFILES.values():
        compose.extend(["--profile", profile])
    specs = json.loads(docker(host, *compose, "config", "--format", "json"))["services"]
    wanted = {n: enabled(specs[n]["environment"], n) for n in (PLATFORM, BOT, WORKER)}
    if wanted[PLATFORM] != wanted[WORKER]:
        raise Blocked("publisher_flag_mismatch")
    report["configured_profiles"] = [p for n, p in PROFILES.items() if wanted[n]]
    if any(name in active and not wanted[name] for name in PROFILES):
        raise Blocked("unconfigured_profile_selected")
    if any(live.enabled != wanted[name] for name, live in current.items()):
        raise Blocked("live_config_mismatch_review_before_recreate")
    if args.apply:
        current = stop_verified(host, current, report)
    if any(
        n in current and not wanted[n] and current[n].status not in {"exited", "created"}
        for n in PROFILES
    ):
        raise Blocked("optional_service_still_active")
    if any(wanted[n] and (n not in current or current[n].status != "running") for n in PROFILES):
        raise Blocked("configured_service_not_running")
    if any(wanted[n] and current[n].health != "healthy" for n in PROFILES):
        raise Blocked("configured_service_not_healthy")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default=".env", help="relative to the v27 root or absolute")
    parser.add_argument("--gpu", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--apply", action="store_true", help="stop verified candidates after Compose validation"
    )
    mode.add_argument(
        "--stop-unconfigured",
        action="store_true",
        help="stop only the live tokenless restarting bot or unhealthy disabled worker even if Compose is broken",
    )
    args = parser.parse_args(argv)
    action = "stop-unconfigured" if args.stop_unconfigured else "apply" if args.apply else "check"
    report = {"project": "v27", "mode": action}
    try:
        reconcile(args, report)
    except Blocked as exc:
        report["blocked"] = str(exc)
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError, AttributeError):
        report["blocked"] = "docker_or_input_unavailable"
    print(json.dumps(report, sort_keys=True))
    return 1 if "blocked" in report else 0


if __name__ == "__main__":
    raise SystemExit(main())
