"""V8 acceptance retains service namespaces, caller evidence and separation of old results."""

import json

import pytest

from scripts.staging import route_acceptance as evidence

pytestmark = pytest.mark.unit


def row(file):
    return dict(service="mcp_servers", file=file, method="GET", path="/healthz", function="health")


def test_multihost_rows_are_not_collapsed_or_counted_twice():
    a, b, c = map(row, ("one.py", "two.py", "old.py"))
    prior = {evidence.key(c)}
    results = {
        evidence.key(a): {"asgi": {"kind": "denied", "status": 403}},
        evidence.key(b): {"asgi": {"kind": "success", "status": 200}},
    }
    rows, summary = evidence.combine([a, b, c], prior, results)
    assert summary["observed"] == 2
    assert summary["outcomes"] == {"success": 1, "denied": 1}
    assert rows[-1]["kind"] == "prior"
    assert summary["external_gateway"] is False
    with pytest.raises(ValueError, match="overlapping"):
        evidence.combine([a, b, c], prior, {**results, evidence.key(c): results[evidence.key(a)]})
    with pytest.raises(ValueError, match="incomplete"):
        evidence.combine([a, b, c], prior, {})


def test_masked_failure_or_anonymous_success_does_not_replace_auth_result():
    events = {"anonymous": {"kind": "success"}, "owner": {"kind": "dependency"}}
    assert evidence.primary(events)["kind"] == "dependency"
    events["viewer"] = {"kind": "error"}
    assert evidence.primary(events)["kind"] == "error"


def test_duplicate_scenario_and_wrong_handler_not_accepted(tmp_path):
    item = row("one.py")
    file = tmp_path / "test.json"
    file.write_text(
        json.dumps(
            [{**item, "events": {"owner": {"handler": "health", "kind": "success", "status": 200}}}]
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate"):
        evidence.read_events([file, file])
    with pytest.raises(ValueError, match="wrong handler"):
        evidence.combine([{**item, "function": "other"}], set(), evidence.read_events([file]))


@pytest.mark.parametrize("code", [401, 403, 404, 500, 503])
def test_error_status_cannot_be_recorded_as_success(code, tmp_path):
    file = tmp_path / "test.json"
    file.write_text(
        json.dumps([{**row("one.py"), "note": "test", "kind": "success", "status": code}]),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="success code"):
        evidence.read_events([file])


def test_crop_catalog_uses_one_pass_and_picks_up_new_parent(monkeypatch):
    from api.routers import crop_cards as cards

    parents = {"first": "wheat", "second": "wheat", "orphan": "unknown"}
    calls = []

    def load(key):
        calls.append(key)
        return {"parent_crop_id": parents[key]}

    monkeypatch.setattr(cards, "load_variety_card", load)
    monkeypatch.setattr(cards, "list_variety_cards", lambda: list(parents))
    monkeypatch.setattr(cards, "list_crop_cards", lambda: ["wheat", "barley"])
    monkeypatch.setattr(cards, "load_crop_card", lambda _: {})
    index = cards._crop_catalog()
    assert calls == list(parents)
    assert index["total_varieties"] == 3
    assert [c["varieties"] for c in index["crops"]] == [["first", "second"], []]
    parents["second"] = "barley"
    assert cards._crop_catalog()["crops"][1]["varieties"] == ["second"]
