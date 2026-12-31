"""Start a uniquely named Compose database, run local ASGI checks and remove only this instance."""

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path


def simulate():
    base = Path(__file__).resolve().parent
    root = Path.cwd()
    if not (root / "migrations/v229_market_mcp_schema.sql").is_file():
        sys.exit("Run from the SAHOOL checkout root.")
    if not __debug__:
        sys.exit("Run Python with assertions enabled.")
    project = "sahool-sim-" + secrets.token_hex(7)
    password = secrets.token_hex(22)
    docker_env = {k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")}
    docker_env["SAHOOL_SIM_PASS"] = password
    cmd = [
        "docker",
        "compose",
        "--env-file",
        os.devnull,
        "-p",
        project,
        "-f",
        str(base / "compose.yaml"),
    ]

    def compose(*args):
        return subprocess.check_output(cmd + list(args), env=docker_env, encoding="utf-8").strip()

    def exercise(module, **inputs):
        # Never inherit a deployed service's database endpoint, identity, token or key.
        env = {
            k: v
            for k, v in os.environ.items()
            if k
            in (
                "PATH",
                "HOME",
                "LANG",
                "LD_LIBRARY_PATH",
                "PYTHONHOME",
                "SYSTEMROOT",
                "VIRTUAL_ENV",
            )
        }
        env.update(
            inputs,
            PYTHONPATH=str(root) + os.pathsep + str(root / "services/sahool-platform"),
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONIOENCODING="utf-8",
            SAHOOL_ENV="test",
        )
        result = subprocess.run(
            [sys.executable, str(base / module)],
            timeout=180,
            env=env,
            encoding="utf-8",
            check=True,
            stdout=subprocess.PIPE,
        )
        return json.loads(result.stdout.splitlines()[-1])

    try:
        compose("up", "--wait", "--wait-timeout", "120", "-d", "mvp-sim-postgis")
        host, port = compose("port", "mvp-sim-postgis", "5432").split(":")
        if host != "127.0.0.1" or not port.isdigit():
            raise RuntimeError("Invalid local port binding")
        sales = exercise("sales.py", LOCAL_SIM_PASSWORD=password, LOCAL_SIM_PORT=port)
        simulation = exercise("optimization.py")
        print(
            json.dumps(
                {"market": sales, "upstream_stubs": simulation}, ensure_ascii=False, indent=2
            )
        )
    finally:
        compose("down", "--volumes")


if __name__ == "__main__":
    simulate()
