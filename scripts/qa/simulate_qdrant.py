"""Round-trip synthetic vectors between two disposable local Compose instances."""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import yaml

from scripts.qdrant.snapshot_manager import Client, QdrantError, backup, restore_drill, verify

ROOT = Path(__file__).resolve().parents[2]
POINTS = [
    {"id": i + 1, "vector": [float(i == j) for j in range(3)], "payload": {"crop": name}}
    for i, name in enumerate(("wheat", "maize", "barley"))
]


def production_image():
    config = yaml.safe_load((ROOT / "docker-compose.production.yml").read_text(encoding="utf-8"))
    image = config["services"]["sahool-qdrant"]["image"]
    if not re.fullmatch(r"qdrant/qdrant:v[0-9.]+@sha256:[0-9a-f]{64}", image):
        raise ValueError("expected a pinned Qdrant image")
    return image


@contextmanager
def instance(directory: Path, image: str):
    project = "sahool-recovery-" + secrets.token_hex(8)
    file = directory / (project + ".yml")
    key = secrets.token_hex(32)
    file.write_text(
        yaml.safe_dump(
            {
                "services": {
                    "db": {
                        "image": image,
                        "ports": ["127.0.0.1::6333"],
                        "environment": {
                            "QDRANT__SERVICE__API_KEY": key,
                            "QDRANT__TELEMETRY_DISABLED": "true",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    env = {
        k: os.environ[k]
        for k in ("HOME", "PATH", "DOCKER_CONFIG", "XDG_RUNTIME_DIR")
        if k in os.environ
    }
    env["DOCKER_HOST"] = "unix:///var/run/docker.sock"

    def compose(*args):
        return subprocess.check_output(
            ["docker", "compose", "-p", project, "-f", str(file), *args],
            cwd=directory,
            env=env,
            text=True,
            encoding="utf-8",
            timeout=240,
        ).strip()

    try:
        compose("up", "-d", "db")
        endpoint = compose("port", "db", "6333")
        if not re.fullmatch(r"127\.0\.0\.1:[0-9]+", endpoint):
            raise RuntimeError("expected an ephemeral loopback endpoint")
        client = Client("http://" + endpoint, key, timeout=10)
        for _ in range(50):
            try:
                payload, _ = client.call("GET", "/collections")
                if payload["result"]["collections"] != []:
                    raise RuntimeError("expected an empty target")
                break
            except (OSError, QdrantError):
                time.sleep(0.3)
        else:
            raise RuntimeError("disposable Qdrant did not become ready")
        yield client
    finally:
        compose("down", "--volumes", "--timeout", "5")


def check_points(client, target):
    data, _ = client.call(
        "POST",
        f"/collections/{target}/points",
        json.dumps({"ids": [1, 2, 3], "with_payload": True, "with_vector": True}).encode(),
        {"Content-Type": "application/json"},
    )
    points = [{key: row[key] for key in ("id", "vector", "payload")} for row in data["result"]]
    if sorted(points, key=lambda row: row["id"]) != POINTS:
        raise QdrantError("restored point data differs from fixture")


def simulate():
    image = production_image()
    with tempfile.TemporaryDirectory(prefix="sahool-vector-") as tmp:
        directory = Path(tmp)
        saved = directory / "preserved"
        with instance(directory, image) as source:
            for path, data in (
                ("", {"vectors": {"size": 3, "distance": "Dot"}}),
                ("/index?wait=true", {"field_name": "crop", "field_schema": "keyword"}),
                ("/points?wait=true", {"points": POINTS}),
            ):
                source.call(
                    "PUT",
                    "/collections/demo" + path,
                    json.dumps(data).encode(),
                    {"Content-Type": "application/json"},
                )
            check_points(source, "demo")
            backup(source, saved)

        # No source container, volume or API key is used to restore the bytes.
        manifest = verify(saved)
        row = manifest["snapshots"][0]
        if row["points_count"] != len(POINTS) or row["shape"]["payload_indexes"] != ["crop"]:
            raise QdrantError("fixture was not fully indexed")
        with instance(directory, image) as dest:
            started = time.monotonic()
            report = restore_drill(
                dest, saved, directory / "report.json", check_points=check_points
            )
            elapsed = time.monotonic() - started
            payload, _ = dest.call("GET", "/collections")
            if payload["result"]["collections"] or not report["collections"][0]["shape_verified"]:
                raise QdrantError("drill cleanup or schema check failed")
        return {
            "scope": "synthetic_only",
            "image": image,
            "snapshot_bytes": row["size_bytes"],
            "restore_seconds": round(elapsed, 3),
            "verified_points": len(POINTS),
            "vectors_payload_and_index": "passed",
            "clean_target_after_drill": True,
        }


if __name__ == "__main__":
    print(json.dumps(simulate(), sort_keys=True))
