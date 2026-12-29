"""Operational pilot controls, using synthetic approvals and no actual deployment."""

import json
import os
import stat
import time
from copy import deepcopy

import pytest
from test_advisor_rag_release import PROFILE, SCOPE, pilot, transport  # noqa: F401

from scripts.staging import advisor_rag_release as release
from shared.ai import rag_rollout as gate
from tests_v9.test_advisor_retrieval_quality import sample  # noqa: F401

pytestmark = pytest.mark.unit


def test_withdraw_one_scope_preserves_group_and_other_field(pilot, capsys):
    path, hit, args = pilot
    release.change(path, "shadow", reader_gid=os.getgid())
    assert gate.release_health(path, None)["status"] == "withheld"
    first = release.change(path, "pilot", release.prepare(*args, 3600, time.time()))
    assert gate.release_health(path, "a" * 64)["status"] == "hold"
    assert gate.release_health(path, PROFILE)["status"] == "eligible"
    scope = {**SCOPE, "field_id": "second"}
    judgment, obs, _, approvals = deepcopy(args)
    judgment["scope"] = obs["scope"] = scope
    pair = obs["queries"][0]
    pair["advisor"]["field_id"] = "second"
    second = pair["search"]["annotations"][0]
    second["field_id"] = pair["advisor"]["annotations"]["rag"][0]["field_id"] = "second"
    entry = release.prepare(judgment, obs, transport(obs), approvals, 3600, time.time())
    receipt = release.change(path, "expanded", entry)
    assert gate.release_health(path, PROFILE)["active"] == 2
    assert (
        release.main(["withdraw", "--ledger", str(path), "--scope-digest", first["scope_digest"]])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["fields"] == 1
    assert not gate.restrict([hit], [], SCOPE, PROFILE)[0]
    assert gate.restrict([second], [], scope, PROFILE)[0] == [second]
    assert stat.S_IMODE(path.stat().st_mode) == 0o640 and path.stat().st_gid == os.getgid()
    original = path.read_bytes()
    with pytest.raises(ValueError):
        release.change(path, "withdraw", withdraw_key=first["scope_digest"])
    assert original == path.read_bytes()
    assert (
        release.change(path, "withdraw", withdraw_key=receipt["scope_digest"])["stage"] == "shadow"
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


@pytest.mark.parametrize("kind", ["fifo", "symlink", "missing", "corrupt"])
def test_nonregular_or_invalid_mount_is_held(tmp_path, kind):
    path = tmp_path / "ledger.json"
    if kind == "fifo":
        os.mkfifo(path)
    if kind == "symlink":
        valid = tmp_path / "other.json"
        release.change(valid, "shadow")
        path.symlink_to(valid)
    if kind == "corrupt":
        path.write_text("null", encoding="utf-8")
    assert gate.release_health(path, PROFILE) == {"stage": "unknown", "status": "hold", "active": 0}
    assert gate.active_entry(path, "x") is None


def test_bad_reader_group_cannot_replace_existing_ledger(tmp_path, monkeypatch):
    path = tmp_path / "ledger.json"
    release.change(path, "shadow")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    before = path.stat().st_ino

    def refused(*args):
        raise PermissionError()

    monkeypatch.setattr(os, "fchown", refused)
    assert release.main(["shadow", "--reader-gid", "42", "--ledger", str(path)]) == 3
    assert path.stat().st_ino == before
    assert {x.name for x in tmp_path.iterdir()} == {"ledger.json", "ledger.json.lock"}
