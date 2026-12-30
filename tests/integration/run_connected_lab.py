"""Provision isolated PostgreSQL 17, Redis, weather, auth and platform for the HTTP lab.

Run this script from the repo root. Requires Docker with redis:7-alpine already
available and PostgreSQL binaries as for run_owner_lab.py. No external deployment.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
from run_owner_lab import ROOT, run


def ready(path, phase):
    sys.path.insert(0, str(ROOT / "tests_v9"))
    from test_live_mobile_role_lab import temporary_redis

    subprocess.run(["createdb", "-T", "postgres", "v8app"], check=True, timeout=50)
    env = {
        key: os.environ[key]
        for key in (
            "PATH",
            "PYTHONPATH",
            "LD_LIBRARY_PATH",
            "HOME",
            "LANG",
            "PGHOST",
            "PGPORT",
            "PGUSER",
        )
        if key in os.environ
    }
    with temporary_redis() as redis_url:
        service = subprocess.Popen(
            [
                sys.executable,
                str(ROOT / "tests/integration/field_service_lab/weather_loopback.py"),
                "--serve",
            ],
            env=env,
            cwd=ROOT,
        )
        try:
            with httpx.Client(timeout=1, trust_env=False) as client:
                for _ in range(120):
                    if service.poll() is not None:
                        raise RuntimeError("weather startup failed")
                    try:
                        check = client.get("http://127.0.0.1:32798/healthz")
                    except httpx.RequestError:
                        time.sleep(0.25)
                        continue
                    if (
                        check.status_code == 200
                        and check.headers.get("X-Sahool-Weather-Lab") == "synthetic"
                    ):
                        break
                    raise RuntimeError("non-lab weather listener")
                else:
                    raise RuntimeError("weather startup timeout")
            subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tests/integration/connected_api_lab.py"),
                    "--output",
                    str(path / "http.json"),
                    "--weather",
                    "--phase",
                    phase,
                ],
                env={**env, "PGDATABASE": "v8app", "REDIS_URL": redis_url.rsplit("/", 1)[0] + "/1"},
                check=True,
                timeout=1500,
                cwd=ROOT,
            )
        finally:
            if service.poll() is None:
                service.terminate()
                service.wait(timeout=20)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proof-dir", type=Path, required=True)
    parser.add_argument(
        "--phase",
        choices=["full", "roles", "reads", "anonymous", "business", "edits"],
        default="full",
    )
    options = parser.parse_args()
    run(options.proof_dir.resolve(), True, on_ready=lambda path: ready(path, options.phase))
