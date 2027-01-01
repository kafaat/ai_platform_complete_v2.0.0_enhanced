"""The five review candidates must remain exact, complete and non-installable."""

import ast
import json
from copy import deepcopy

import pytest

from scripts.ci import owner_call_contract as guard
from scripts.staging import writer_cutover

pytestmark = pytest.mark.unit


@pytest.fixture
def manifest():
    return json.loads(guard.MANIFEST.read_text(encoding="utf-8"))


def set_manifest(monkeypatch, tmp_path, doc):
    candidate = tmp_path / "owner_calls.json"
    candidate.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(guard, "MANIFEST", candidate)
    monkeypatch.setattr(writer_cutover, "MANIFEST", candidate)


def test_exact_pending_five_no_acl_change():
    assert guard.verify_pending_energy() == 5
    ops = writer_cutover.records()
    assert len(ops) == 127
    rights = writer_cutover.permissions(ops.values())
    assert "irrigation_battery_systems" not in rights
    assert "canonical_energy_capabilities" not in rights


@pytest.mark.parametrize("site", guard._PENDING_ENERGY_SITES)
def test_each_missing_binding_rejected(monkeypatch, tmp_path, manifest, site):
    del manifest["pending_energy_operations"]["operations"][site[1]]
    set_manifest(monkeypatch, tmp_path, manifest)
    with pytest.raises(ValueError, match="incomplete or activated"):
        guard.verify_pending_energy()


@pytest.mark.parametrize("mutation", ["unknown", "status", "sql", "call", "purpose", "active"])
def test_non_exact_candidate_rejected(monkeypatch, tmp_path, manifest, mutation):
    pending = manifest["pending_energy_operations"]
    ops = pending["operations"]
    name = next(iter(ops))
    if mutation == "unknown":
        ops["op_extra"] = deepcopy(ops[name])
    elif mutation == "status":
        pending["status"] = "active"
    elif mutation == "sql":
        ops[name]["sql"] += "\n"
    elif mutation == "call":
        ops[name]["calls"].append("unreviewed.py::call")
    elif mutation == "purpose":
        ops[name]["purpose"] = "unreviewed"
    else:
        manifest["operations"][name] = deepcopy(ops[name])
    set_manifest(monkeypatch, tmp_path, manifest)
    with pytest.raises(ValueError):
        guard.verify_pending_energy()
    if mutation == "active":
        with pytest.raises(ValueError, match="not_installable"):
            writer_cutover.records()


@pytest.mark.parametrize("site", guard._PENDING_ENERGY_SITES)
def test_each_missing_source_call_rejected(monkeypatch, site):
    _, _, path, _fn, constant, method, receiver, _ = site
    original = guard.source

    def changed(p):
        tree = deepcopy(original(p))
        if p == path:
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                if (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == method
                    and ast.unparse(node.func.value) == receiver
                    and (
                        (
                            constant is None
                            and isinstance(node.args[0], ast.Constant)
                            and isinstance(node.args[0].value, str)
                            and "FROM irrigation_battery_systems" in node.args[0].value
                        )
                        or (isinstance(node.args[0], ast.Name) and node.args[0].id == constant)
                    )
                ):
                    node.args[0] = ast.Constant("unreviewed binding")
        return tree

    monkeypatch.setattr(guard, "source", changed)
    with pytest.raises(ValueError, match="[Pp]ending energy"):
        guard.verify_pending_energy()


@pytest.mark.parametrize(
    "path,fn",
    [
        (guard._BMS_PATH, "load_certified_battery_observation"),
        (guard._RESERVATION_PATH, "_shared_battery_current_owner"),
    ],
)
def test_strict_denial_cannot_disappear(monkeypatch, path, fn):
    original = guard.source

    def changed(p):
        tree = deepcopy(original(p))
        if p == path:
            for node in tree.body:
                if isinstance(node, ast.AsyncFunctionDef) and node.name == fn:
                    node.body = [
                        stmt
                        for stmt in node.body
                        if not (
                            isinstance(stmt, ast.If)
                            and ast.unparse(stmt.test) == "owner_calls_required()"
                        )
                    ]
        return tree

    monkeypatch.setattr(guard, "source", changed)
    with pytest.raises(ValueError, match="[Pp]ending energy"):
        guard.verify_pending_energy()


def test_reordered_scope_arguments_rejected(monkeypatch):
    original = guard.source

    def changed(path):
        tree = deepcopy(original(path))
        if path == guard._RESERVATION_PATH:
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and node.args
                    and isinstance(node.args[0], ast.Name)
                    and node.args[0].id == "_SHARED_BATTERY_WRITE_LOCK_SQL"
                ):
                    node.args[1], node.args[2] = node.args[2], node.args[1]
        return tree

    monkeypatch.setattr(guard, "source", changed)
    with pytest.raises(ValueError, match="call-site drift"):
        guard.verify_pending_energy()
