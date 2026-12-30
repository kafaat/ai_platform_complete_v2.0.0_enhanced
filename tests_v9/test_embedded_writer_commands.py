"""The 32 source relocations remain visible to runtime qualification."""

import ast
import json
import os
from collections import Counter
from pathlib import Path

import pytest

from scripts.ci import db_writer_ownership_guard as owners
from scripts.staging import verify_writer_boundaries as probe

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.unit
def test_each_record_is_measured_in_its_single_declared_owner():
    contract = owners.load_contract()
    records = probe.embedded_commands()
    assert Counter(r["runtime"] for r in records) == {
        "sahool-platform": 22,
        "auth": 4,
        "raster-service": 4,
        "actuator-service": 1,
        "weather-signal-engine": 1,
    }
    files = {p for row in records for p in row["commands"]}
    measured = owners._write_inventory(
        sources=[(Path(p), ast.parse((ROOT / p).read_text(encoding="utf-8"))) for p in files]
    )[0]
    for row in records:
        table, owner = row["table"], row["owner"]
        assert contract[table]["owner"] == owner
        assert contract[table]["writers"] == [owner] and not contract[table].get("mirror")
        assert measured[f"{table}::{owner}"] == row["commands"]


@pytest.mark.unit
def test_missing_runtime_scope_is_never_a_pass(tmp_path, monkeypatch):
    doc = json.loads(probe.EMBEDDED.read_text(encoding="utf-8"))
    doc["records"].pop()
    replacement = tmp_path / "incomplete.json"
    replacement.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(probe, "EMBEDDED", replacement)
    with pytest.raises(ValueError, match="embedded_writer_inventory"):
        probe.embedded_commands()


@pytest.mark.unit
def test_source_and_runtime_have_separate_closure_criteria():
    assert probe.triage() == {}
    ledger = probe.embedded_commands()
    assert not set(r["table"] for r in ledger).intersection(probe.PRODUCERS)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_scoped_probe_does_not_drop_the_last_32_when_source_reaches_zero():
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("requires a migrated, isolated non-elevated test DB")
    from tests_v9.live_connection import rolled_back_connection

    async with rolled_back_connection(restrict_session=True) as db:
        login = await db.fetchval("SELECT current_user")
        records = probe.embedded_commands()
        checked = {}
        for runtime in sorted({r["runtime"] for r in records}):
            report = await probe.assess(db, runtime, login)
            checked[runtime] = report
            assert report["status"] == "HOLD" and not report["cutover_authorized"]
            assert {
                r["table"]: r["embedded_owner"]
                for r in report["tables"]
                if "in_process_owner_requires_runtime_cutover" in r["blockers"]
            } == {r["table"]: r["owner"] for r in records if r["runtime"] == runtime}
        if path := os.getenv("WRITER_PROBE_PROOF_DIR"):
            (Path(path) / "sahool-runtime-v6.json").write_text(
                json.dumps(
                    {
                        "environment": "one shared restricted test login, not production service identities",
                        "authority_promotion": False,
                        "reports": checked,
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
