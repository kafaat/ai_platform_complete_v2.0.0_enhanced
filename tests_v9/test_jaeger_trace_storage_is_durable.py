"""DATA-07: the Jaeger service selects a durable store instead of relying on a mounted volume.

``jaegertracing/all-in-one:1.62.0`` keeps spans in memory when ``SPAN_STORAGE_TYPE`` is unset,
and Badger defaults to ephemeral. The compose file mounted ``/badger`` and set neither, so a
recreated container lost every trace. The restart witness (a known trace written, the container
recreated on the same volume, the trace read back; and the same steps losing it under the old
settings) is recorded in ``docs/evidence/data07_jaeger_restart_witness.md``. This test keeps
the settings that witness depends on.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

COMPOSE = yaml.safe_load(
    (Path(__file__).resolve().parents[1] / "docker-compose.v9.yml").read_text(encoding="utf-8")
)
JAEGER = COMPOSE["services"]["sahool-jaeger"]
INIT = COMPOSE["services"]["sahool-jaeger-storage-init"]


def test_jaeger_selects_persistent_badger_inside_the_mounted_volume():
    env = JAEGER["environment"]
    assert env["SPAN_STORAGE_TYPE"] == "badger"
    assert str(env["BADGER_EPHEMERAL"]).lower() == "false"
    mounts = [str(v).split(":")[1] for v in JAEGER["volumes"]]
    flags = dict(arg.lstrip("-").split("=", 1) for arg in JAEGER["command"])
    for flag in ("badger.directory-value", "badger.directory-key"):
        assert any(flags[flag].startswith(mount + "/") for mount in mounts), flag
    assert "JAEGER_TRACE_RETENTION" in env["BADGER_SPAN_STORE_TTL"]


def test_the_volume_is_handed_to_the_jaeger_uid_before_it_starts():
    # A fresh named volume is root-owned and the image runs as uid 10001: without this job
    # Badger fails with "mkdir /badger/key: permission denied" and the service never starts.
    assert JAEGER["depends_on"]["sahool-jaeger-storage-init"] == {
        "condition": "service_completed_successfully"
    }
    assert INIT["image"] == JAEGER["image"] and str(INIT["user"]) == "0"
    assert INIT["volumes"] == JAEGER["volumes"]
    assert "chown -R 10001:0 /badger" in INIT["entrypoint"][-1]
    assert INIT["network_mode"] == "none"
