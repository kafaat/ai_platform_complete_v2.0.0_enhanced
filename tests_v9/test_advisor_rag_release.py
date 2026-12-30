"""Only synthetic fixtures. Never add records to the shipped approval manifest."""

import json
import time
from copy import deepcopy

import pytest

from scripts.staging import advisor_rag_release as release
from shared.ai import rag_rollout as gate
from shared.ai.seed_claims import partition_generation_references
from tests_v9.test_advisor_retrieval_quality import QUERY, SCOPE, sample  # noqa: F401

pytestmark = pytest.mark.unit
PROFILE = "d" * 64


def transport(observations):
    rows = observations["queries"][0]["search"]["annotations"]
    return {
        "observed_at_unix": int(time.time()),
        "readiness": {"operational": True},
        "status": "PASS_TRANSPORT",
        "read_only": True,
        "transport": [
            {
                "query_sha256": QUERY,
                "status": "PASS",
                "read_only": True,
                "evidence_scope": "runtime_transport",
                **observations["scope"],
                "checks": [
                    {
                        "name": "rag_hybrid_query",
                        "status": "PASS",
                        "evidence": {
                            "profile_sha256": PROFILE,
                            "hit_count": len(rows),
                            "annotations_sha256": gate.digest(rows),
                            "hybrid_chunk_ids": ["unit-hit"],
                            "ranking_trace": [{"chunk_id": "unit-hit"}],
                        },
                    }
                ],
            }
        ],
    }


@pytest.fixture
def pilot(sample, tmp_path, monkeypatch):
    judgments, observations, approvals = sample
    observations["queries"][0]["search"]["profile_sha256"] = PROFILE
    monkeypatch.setattr(gate.reviews, "shipped_approvals", lambda: approvals)
    path = tmp_path / "ledger.json"
    monkeypatch.setenv("ADVISOR_RAG_ROLLOUT_FILE", str(path))
    hit = observations["queries"][0]["search"]["annotations"][0]
    approved, held = partition_generation_references(
        [hit],
        approvals=approvals,
        crop=SCOPE["crop"],
        region=SCOPE["region"],
        jurisdiction=SCOPE["jurisdiction"],
    )
    assert approved == [hit] and not held
    args = (judgments, observations, transport(observations), approvals)
    return path, hit, args


def verify_held(hit, scope=SCOPE, profile=PROFILE):
    usable, held = gate.restrict([hit], [], scope, profile)
    assert not usable and held == [
        {"chunk_id": hit["chunk_id"], "generation_hold_reason": gate.HELD}
    ]


def test_shadow_canary_second_independent_field_then_withdrawal(pilot):
    path, hit, args = pilot
    first = release.prepare(*args, 3600, time.time())
    release.change(path, "shadow")
    verify_held(hit)
    with pytest.raises(ValueError):
        release.change(path, "expanded", first)
    assert release.change(path, "pilot", first)["fields"] == 1
    assert gate.restrict([hit], [], SCOPE, PROFILE) == ([hit], [])
    for key in SCOPE:
        verify_held(hit, {**SCOPE, key: "other"})
    verify_held(hit, profile="b" * 64)
    verify_held(hit, profile=None)
    verify_held({**hit, "source_revision": "other"})
    verify_held({**hit, "document_id": "other"})
    with pytest.raises(ValueError):
        release.change(path, "expanded", first)
    second_scope = {**SCOPE, "field_id": "field-b"}
    j, o, _, approvals = deepcopy(args)
    j["scope"] = o["scope"] = second_scope
    pair = o["queries"][0]
    pair["advisor"]["field_id"] = "field-b"
    second_hit = pair["search"]["annotations"][0]
    second_hit["field_id"] = pair["advisor"]["annotations"]["rag"][0]["field_id"] = "field-b"
    verify_held(second_hit, second_scope)
    second = release.prepare(j, o, transport(o), approvals, 3600, time.time())
    assert release.change(path, "expanded", second)["fields"] == 2
    assert gate.restrict([second_hit], [], second_scope, PROFILE)[0] == [second_hit]
    assert gate.restrict([hit], [], SCOPE, PROFILE)[0] == [hit]
    assert hit["text"] not in path.read_text(encoding="utf-8") and SCOPE[
        "tenant_id"
    ] not in path.read_text(encoding="utf-8")
    assert release.change(path, "shadow")["fields"] == 0
    verify_held(second_hit, second_scope)
    verify_held(hit)


@pytest.mark.parametrize(
    "bad", ["no_file", "bad_json", "duplicate", "oversize", "future", "expired", "changed_manifest"]
)
def test_configured_pilot_fails_closed(pilot, bad, monkeypatch):
    path, hit, args = pilot
    if bad == "no_file":
        verify_held(hit)
        return
    if bad == "bad_json":
        path.write_text("not JSON", encoding="utf-8")
    elif bad == "duplicate":
        path.write_text('{"schema":{},"schema":{}}', encoding="utf-8")
    elif bad == "oversize":
        path.write_bytes(b"x" * (gate.MAX_BYTES + 1))
    else:
        release.change(path, "shadow")
        release.change(path, "pilot", release.prepare(*args, 3600, time.time()))
        if bad == "changed_manifest":
            monkeypatch.setattr(gate.reviews, "shipped_approvals", lambda: {})
        else:
            stamp = time.time() + (-3600 if bad == "future" else 7200)
            monkeypatch.setattr(gate.time, "time", lambda: stamp)
    verify_held(hit)


@pytest.mark.parametrize(
    "bad",
    [
        "stale",
        "future",
        "no_approval",
        "no_support",
        "no_profile",
        "profile_changed",
        "transport",
        "readiness",
    ],
)
def test_cannot_expand_from_unproven_or_expired_inputs(pilot, bad):
    path, _, (j, o, t, a) = pilot
    release.change(path, "shadow")
    if bad == "stale":
        t["observed_at_unix"] -= 5400
    elif bad == "future":
        t["observed_at_unix"] += 180
    elif bad == "no_approval":
        a = {}
    elif bad == "no_support":
        j["queries"][0]["labels"][0]["supports_answer"] = False
    elif bad == "no_profile":
        t["transport"][0]["checks"][0]["evidence"]["profile_sha256"] = None
    elif bad == "profile_changed":
        o["queries"][0]["search"]["profile_sha256"] = "a" * 64
    elif bad == "transport":
        t["status"] = "HOLD"
    elif bad == "readiness":
        t["readiness"]["operational"] = False
    with pytest.raises(ValueError):
        release.prepare(j, o, t, a, 3600, time.time())
    assert gate.read(path)["entries"] == {}


def test_cli_refuses_corrupt_input_without_clobbering_pilot(pilot, capsys):
    path, hit, args = pilot
    cmd = ["--ledger", str(path)]
    assert release.main(["shadow", *cmd]) == 0
    for name, payload in zip(("judgments", "observations", "transport"), args[:3], strict=True):
        p = path.with_name(name + ".json")
        p.write_text(json.dumps(payload), encoding="utf-8")
        cmd.extend(["--" + name, str(p)])
    assert release.main(["pilot", *cmd]) == 0
    before = path.read_bytes()
    p.write_text('{"invalid":', encoding="utf-8")
    assert release.main(["expanded", *cmd]) == 3
    assert path.read_bytes() == before
    out = capsys.readouterr().out
    assert hit["text"] not in out and SCOPE["tenant_id"] not in out


def test_withdrawal_also_closes_cached_prose_with_no_second_invocation(pilot):
    path, hit, args = pilot
    release.change(path, "shadow")
    release.change(path, "pilot", release.prepare(*args, 3600, time.time()))
    receipt = {}
    rows, _ = gate.restrict([hit], [], SCOPE, PROFILE, receipt=receipt)
    cached = {"annotations": {"rag": rows, "rag_retrieval": receipt}}
    assert rows == [hit] and gate.replay_allowed(cached)
    assert not gate.replay_allowed({"annotations": {"rag": rows}})
    release.change(path, "shadow")
    assert not gate.replay_allowed(cached)
    assert gate.replay_allowed({"annotations": {"rag": []}})


def test_unconfigured_service_preserves_legacy_approved_only_policy(pilot, monkeypatch):
    _, hit, _ = pilot
    monkeypatch.delenv("ADVISOR_RAG_ROLLOUT_FILE")
    held = [{"chunk_id": "unapproved"}]
    assert gate.restrict([hit], held, SCOPE, None) == ([hit], held)
    assert gate.replay_allowed({"annotations": {"rag": [hit]}})


def test_shadow_cannot_overwrite_approval_source_or_follow_link(tmp_path):
    source = tmp_path / "approvals.json"
    source.write_text('{"approvals":[]}', encoding="utf-8")
    ledger = tmp_path / "ledger.json"
    ledger.symlink_to(source)
    for path in (source, ledger):
        with pytest.raises(ValueError):
            release.change(path, "shadow")
        assert source.read_text(encoding="utf-8") == '{"approvals":[]}'


def test_expansion_never_extends_first_field_or_switches_profile(pilot):
    path, _, args = pilot
    prepared = release.prepare(*args, 3600, time.time())
    release.change(path, "shadow")
    release.change(path, "pilot", prepared)
    original = path.read_bytes()
    other = ("a" * 64, {**prepared[1], "profile": "b" * 64})
    with pytest.raises(ValueError, match="pilot_stale_or_changed"):
        release.change(path, "expanded", other)
    assert path.read_bytes() == original
