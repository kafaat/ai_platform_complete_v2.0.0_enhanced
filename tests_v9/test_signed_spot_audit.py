"""Audit an independently captured comparison against signed platform facts, not DB claims."""

import asyncio
import hashlib
import json
import os
import socket
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from test_field_measurement_events_live_pg import scenario, send, workspace
from test_measurement_connectors_live_pg import bind, profile, register

from scripts.devices import verify_spot_check as audit
from scripts.devices.field_probe import envelope

pytestmark = [pytest.mark.integration, pytest.mark.security]


def test_comparison_binds_current_signed_fact_and_two_separate_certificates(
    monkeypatch, tmp_path, capsys
):
    async def run():
        async with scenario(monkeypatch) as (client, db, actor, field, season):
            device = await register(db, actor, field, "weather_station")
            key = os.urandom(32)
            folder = tmp_path / actor.tenant_id
            folder.mkdir()
            (folder / (device + ".key")).write_bytes(key)
            monkeypatch.setenv("SAHOOL_CONNECTOR_KEY_DIR", str(tmp_path))
            p = profile(device)
            binding = await bind(client, actor, field, "C2", p)
            config = dict(
                tenant_id=actor.tenant_id,
                field_id=field,
                season_id=season,
                code="C2",
                device_id=device,
                channel=p["channel"],
                binding_id=binding,
                raw_unit=p["raw_unit"],
            )
            now = datetime.now(UTC)
            sample = dict(
                request_id=str(uuid4()),
                observed_at=now.isoformat().replace("+00:00", "Z"),
                raw="58",
            )
            await send(client, envelope(config, key, sample)["measurement"])
            owner = await workspace(client, field)
            stamp = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
            receipt = {k: v for k, v in config.items() if k not in {"raw_unit", "channel"}}
            receipt.update(
                schema="field_spot_check.v1",
                unit="%",
                certificate=p["certificate"],
                sample_ref="probe:" + sample["request_id"],
                measured=60,
                observed_at=stamp,
                reference=60.5,
                instrument="REF-C2",
                reference_at=stamp,
                absolute_error=0.5,
                tolerance=0.5,
                within_tolerance=True,
                authority="none",
            )
            records = {
                **config,
                "schema": "spot_check_register.v1",
                "unit": "%",
                "certificate": p["certificate"],
                "instrument": "REF-C2",
                "reference_certificate": "STD-01",
                "reference_valid_from": p["valid_from"],
                "reference_valid_until": p["valid_until"],
                "tolerance": 0.5,
                "certificate_sha256": hashlib.sha256(b"probe").hexdigest(),
                "reference_sha256": hashlib.sha256(b"standard").hexdigest(),
            }
            args = [
                tmp_path / name for name in ("receipt.json", "input.json", "sensor.bin", "ref.bin")
            ]
            for path, raw in zip(
                args,
                [json.dumps(receipt).encode(), json.dumps(records).encode(), b"probe", b"standard"],
                strict=True,
            ):
                path.write_bytes(raw)
            import uvicorn

            monkeypatch.setenv("FIELD_REVIEW_TOKEN", "injected")
            monkeypatch.setenv("no_proxy", "127.0.0.1")
            args = list(map(str, args))
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                monkeypatch.setenv("FIELD_PROBE_ORIGIN", origin)
                server = uvicorn.Server(
                    uvicorn.Config(client._transport.app, log_level="error", lifespan="off")
                )
                listener = asyncio.create_task(server.serve(sockets=[sock]))
                try:
                    for _ in range(100):
                        if server.started:
                            break
                        await asyncio.sleep(0.05)
                    assert server.started
                    assert await asyncio.to_thread(audit.main, args) == 0
                finally:
                    server.should_exit = True
                    await listener
            result = json.loads(capsys.readouterr().out)
            assert result["status"] == "MATCHED" and result["calibration_approved"] is False
            assert actor.tenant_id not in json.dumps(result) and field not in json.dumps(result)

            def check(row=receipt, policy=records):
                return audit.evaluate(
                    row,
                    owner,
                    policy,
                    records["certificate_sha256"],
                    records["reference_sha256"],
                    datetime.now(UTC),
                )

            assert (
                check({**receipt, "within_tolerance": False, "absolute_error": 2, "reference": 62})[
                    "status"
                ]
                == "HOLD"
            )
            for change in (
                {"authority": "permit"},
                {"measured": 61},
                {"within_tolerance": False},
                {"unit": "bar"},
                {"reference_at": "2000-01-01T00:00:00Z"},
                {"tolerance": 9},
                {"sample_ref": "probe:" + str(uuid4())},
                {"season_id": "old"},
                {"reference": True},
                {"reference": float("nan")},
            ):
                with pytest.raises(audit.Hold):
                    check({**receipt, **change})
            for change in (
                {"reference_sha256": "a" * 64},
                {"reference_valid_until": "2020-02-02T00:00:00Z"},
                {"certificate": "unverified"},
                {"reference_certificate": p["certificate"]},
            ):
                with pytest.raises(audit.Hold):
                    check(policy={**records, **change})
            (folder / (device + ".key")).write_bytes(os.urandom(32))
            owner = await workspace(client, field)
            with pytest.raises(audit.Hold):
                check()
            assert (
                await db.fetchval(
                    "SELECT count(*) FROM field_connector_events WHERE field_id=$1", field
                )
                == 3
            )

    asyncio.run(run())


@pytest.mark.unit
@pytest.mark.parametrize(
    "origin,field",
    [
        ("http://remote.invalid", "normal"),
        ("https://invalid@host.invalid", "normal"),
        ("https://localhost", "../another"),
        ("https://localhost", "z?section=other"),
    ],
)
def test_credential_origin_and_field_are_checked_before_read(origin, field):
    with pytest.raises(ValueError):
        audit.read_owner(origin, "test", field)
