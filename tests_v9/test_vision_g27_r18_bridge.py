"""Offline Vision bridge contracts. No services or installed SDK required."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools.vision_twin import vision_g27_r18_bridge as bridge

pytestmark = pytest.mark.unit

REV = "a" * 40
FILES = {path: (anchor + "\n").encode() for path, anchor in bridge.SOURCES.values()}


def sample():
    return bridge.build_model(REV, lambda rev, path: FILES[path])


def test_vision_graph_preserves_declarations_and_evidence():
    model = sample()
    graph = bridge.convert_g27_to_r18(model)
    assert len(graph["nodes"]) == 13
    assert len(graph["edges"]) == 17
    assert len(graph["data_assets"]) == 4
    assert len(graph["evidence"]) == 9
    assert graph["project"]["revision"] == REV
    assert graph["project"]["production_verified"] is False
    assert all(n["owner"] == "UNKNOWN" for n in graph["nodes"])
    assert all(e["authority"] == "G27_DECLARED_UNVERIFIED" for e in graph["edges"])
    assert all(a["sor_id"] is a["owner_id"] is None for a in graph["data_assets"])
    for ev in graph["evidence"]:
        path = bridge.SOURCES[ev["id"].removeprefix("ev:")][0]
        assert ev["pointer"].endswith(f"/{REV}/{path}#L1")
        assert ev["source_sha256"] == hashlib.sha256(FILES[path]).hexdigest()
    edges = {(e["source"], e["target"], e["kind"]) for e in graph["edges"]}
    assert ("indicators", "spectral_observation", "PRODUCES_DECLARED") in edges
    assert ("spectral_observation", "vegetation", "CONSUMES_DECLARED") in edges


@pytest.mark.parametrize(
    "collection,key,bad,reason",
    [
        ("relationships", "target", "phantom", "DANGLING_RELATION"),
        ("relationships", "id", "rel:2", "RELATION_ID"),
        ("entities", "id", "indicators", "ENTITY_ID"),
        ("evidence", "id", "ev:edge", "EVIDENCE_ID"),
        ("evidence", "verification", "PASS", "UNEXPECTED_VERIFICATION"),
        ("data_assets", "sor_id", "decision", "AUTHORITY_REFERENCE"),
        ("data_assets", "owner_id", "phantom", "AUTHORITY_REFERENCE"),
        ("data_assets", "producer_ids", "scout", "ROLE_INVALID"),
        ("data_assets", "consumer_ids", ["phantom"], "ASSET_RELATION"),
        *[
            (k, "evidence_ids", v, "DANGLING_EVIDENCE")
            for k in ("entities", "relationships", "data_assets")
            for v in ([], ["missing"])
        ],
    ],
)
def test_rejects_corrupt_declarations(collection, key, bad, reason):
    m = sample()
    m[collection][0][key] = bad
    with pytest.raises(ValueError, match=reason):
        bridge.convert_g27_to_r18(m)


@pytest.mark.parametrize("count", [0, 2])
def test_source_drift_fails_closed(count):
    with pytest.raises(ValueError, match="anchor"):
        bridge.build_model(REV, lambda rev, path: FILES[path] * count)


def test_cli_reads_commit_not_dirty_files(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path).decode().strip()

    git("init", "-q")
    for path, raw in FILES.items():
        p = tmp_path / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
    git("add", ".")
    git(
        "-c",
        "user.name=fixture",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "fixture",
    )
    rev = git("rev-parse", "HEAD")
    p.write_bytes(b"dirty")
    cmd = [sys.executable, str(Path(bridge.__file__).resolve())]
    for fmt in ("r18", "g27"):
        out = json.loads(subprocess.check_output([*cmd, "--format", fmt], cwd=tmp_path))
        assert out["project"]["revision"] == rev
        assert ("nodes" if fmt == "r18" else "entities") in out
    bad = subprocess.run(
        [*cmd, "--revision", "main"], check=False, cwd=tmp_path, capture_output=True
    )
    assert bad.returncode and not bad.stdout


def test_source_anchors_match_checked_out_vision_files():
    root = Path(__file__).resolve().parents[1]
    model = bridge.build_model(REV, lambda rev, path: (root / path).read_bytes())
    assert len(bridge.convert_g27_to_r18(model)["evidence"]) == 9


@pytest.mark.parametrize("fmt", ["g27", "r18"])
def test_rejects_stale_content_even_when_anchor_survives(fmt):
    def render(model):
        return model if fmt == "g27" else bridge.convert_g27_to_r18(model)

    expected = render(sample())
    bridge.verify_snapshot(json.dumps(expected, sort_keys=True), expected)
    old = bridge.build_model(REV, lambda rev, path: FILES[path] + b"# changed\n")
    with pytest.raises(ValueError, match="differs"):
        bridge.verify_snapshot(json.dumps(render(old)), expected)


def test_rejects_tampered_proof():
    graph = bridge.convert_g27_to_r18(sample())
    raw = json.dumps(graph)
    for modified in (
        raw.replace(REV, "b" * 40),
        raw.replace('"production_verified": false', '"production_verified": 0'),
        raw.replace(
            '"production_verified": false',
            '"production_verified": true, "production_verified": false',
        ),
        raw.replace("#L1", "#L9"),
        raw.replace("PRODUCES_DECLARED", "OBSERVED"),
    ):
        with pytest.raises(ValueError):
            bridge.verify_snapshot(modified, graph)


def _assert_catalog(imported, model):
    project = imported["project"]
    assert project["source_repository"] == bridge.REPO
    assert project["production_verified"] is False
    catalog = project["g27_declarations"]
    assert catalog["authority"] == "DECLARED_UNVERIFIED"
    assert catalog["data_assets"] == model["data_assets"]
    assert catalog["evidence"] == model["evidence"]
    ids = {record["id"] for record in catalog["evidence"]}
    assert len(ids) == 9
    assert all(node["owner"] == "UNKNOWN" for node in imported["nodes"])
    assert all(asset["owner_id"] is asset["sor_id"] is None for asset in catalog["data_assets"])
    for record in imported["nodes"] + imported["edges"] + catalog["data_assets"]:
        assert record["evidence_ids"] and set(record["evidence_ids"]) <= ids


def test_project_catalog_survives_json_and_rejects_divergence():
    model = sample()
    graph = bridge.convert_g27_to_r18(model)
    saved = json.loads(json.dumps(graph))
    _assert_catalog(saved, model)
    saved["project"]["g27_declarations"]["evidence"].pop()
    with pytest.raises(ValueError, match="differs"):
        bridge.verify_snapshot(json.dumps(saved), graph)


def test_catalog_resolves_without_extra_top_level_fields():
    model = sample()
    graph = bridge.convert_g27_to_r18(model)
    retained = ("project", "nodes", "edges", "apis", "tables", "events", "workflows")
    _assert_catalog({key: graph[key] for key in retained}, model)


def _committed_model(expected_commit, expected_tree):
    revision = bridge.git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    tree = bridge.git("rev-parse", "--verify", revision + "^{tree}").decode().strip()
    if (revision, tree) != (expected_commit, expected_tree):
        raise ValueError("unexpected qualification commit or tree")
    for local, path in [
        (Path(__file__), "tests_v9/test_vision_g27_r18_bridge.py"),
        (Path(bridge.__file__), "tools/vision_twin/vision_g27_r18_bridge.py"),
        (bridge.TEMPLATE, "tools/vision_twin/vision_declared.json"),
    ]:
        if local.read_bytes() != bridge.read_git_blob(revision, path):
            raise ValueError(f"qualification file differs from commit: {path}")
    return bridge.build_model(revision, bridge.read_git_blob)


@pytest.fixture
def committed_vision(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    for path in (
        *FILES,
        "tests_v9/test_vision_g27_r18_bridge.py",
        "tools/vision_twin/vision_g27_r18_bridge.py",
        "tools/vision_twin/vision_declared.json",
    ):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(FILES[path] if path in FILES else (root / path).read_bytes())
    monkeypatch.chdir(tmp_path)
    bridge.git("init", "-q")
    bridge.git("add", ".")
    bridge.git(
        "-c",
        "user.name=fixture",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "vision",
    )
    return (
        bridge.git("rev-parse", "HEAD").decode().strip(),
        bridge.git("rev-parse", "HEAD^{tree}").decode().strip(),
    )


def test_external_subject_uses_pinned_commit_and_tree(committed_vision):
    revision, tree = committed_vision
    model = _committed_model(revision, tree)
    assert model["project"]["revision"] == revision
    assert all(f"/blob/{revision}/" in item["pointer"] for item in model["evidence"])
    for pins in [(REV, tree), (revision, REV)]:
        with pytest.raises(ValueError, match="unexpected qualification"):
            _committed_model(*pins)


def test_external_subject_ignores_uncommitted_source_bytes(committed_vision):
    before = _committed_model(*committed_vision)
    for path in FILES:
        Path(path).write_bytes(b"uncommitted replacement")
    bridge.git("add", ".")
    assert _committed_model(*committed_vision) == before


def _check_imported_catalog(sdk, model):
    graph = bridge.convert_g27_to_r18(model)
    imported = sdk.run("import.project", json.loads(json.dumps(graph)))
    assert (len(imported["nodes"]), len(imported["edges"])) == (13, 17)
    _assert_catalog(imported, model)
    assert imported["project"]["revision"] == model["project"]["revision"]


def check_external_r18_import(expected_commit, expected_tree):
    """Require a matching checkout and an installed external SDK."""
    from architecture_twin_sdk import create_default_sdk

    model = _committed_model(expected_commit, expected_tree)
    _check_imported_catalog(create_default_sdk(), model)
    print("PASS external R18 import and catalog resolution", expected_commit, expected_tree)


if __name__ == "__main__":
    if not __debug__ or len(sys.argv) != 3:
        raise SystemExit("Enable assertions and supply expected commit and tree")
    check_external_r18_import(sys.argv[1], sys.argv[2])
