"""A proposed manifest must not become a runtime approval, even for matching text."""

import json
from copy import deepcopy

import pytest
from test_reviewed_field_references import SCOPE, approve, raw, row

from scripts.staging import ingest_approved_references as cli
from shared.ai import reviewed_references as reviewed
from tests_v9.test_reference_approval_manifest import manifest_of

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "case", ["matched", "apply", "wrong_text", "additional", "expired", "same_locator"]
)
def test_local_manifest_preview_never_calls_the_publisher(tmp_path, monkeypatch, capsys, case):
    item = row()
    records = approve(monkeypatch, item, until="2025-12-31" if case == "expired" else "2099-12-31")
    monkeypatch.setattr(reviewed, "shipped_approvals", lambda: {})
    monkeypatch.setattr(cli, "publish", lambda *args: pytest.fail("publication forbidden"))
    approval = next(iter(records.values()))
    manifest = manifest_of(approval)
    if case in ("same_locator", "additional"):
        other = deepcopy(approval)
        other.update(content_digest="d" * 64, approval_id="different")
        if case == "additional":
            other["source"]["locator"] = "different"
        manifest["approvals"].append(other)
    bundle = tmp_path / "payload.json"
    if case == "wrong_text":
        item["page_content"] += " ..."
    bundle.write_bytes(raw(item))
    candidate = tmp_path / "draft.json"
    candidate.write_text(json.dumps(manifest), encoding="utf-8")
    args = [
        "--payloads",
        str(bundle),
        "--candidate-manifest",
        str(candidate),
        "--crop",
        SCOPE["crop"],
        "--field-id",
        SCOPE["field_id"],
        "--region",
        SCOPE["region"],
        "--jurisdiction",
        SCOPE["country"],
        "--tenant-id",
        "tenant-a",
    ]
    if case == "apply":
        args.append("--apply")
    assert cli.main(args) == (0 if case == "matched" else 3)
    text = capsys.readouterr().out
    assert approval["reviewer"]["identity"] not in text and item["page_content"] not in text
    out = json.loads(text)
    if case == "matched":
        assert (
            out["status"] == "CANDIDATE_MATCHED"
            and out["added"] == 1
            and out["authority"] == "none"
        )
        assert out["reviewer_authenticated"] is False and out["certified"] is False
    else:
        assert out["status"] == "BLOCKED"
    with pytest.raises(ValueError, match="reviewed_approvals_missing"):
        reviewed.reviewed_chunks(bundle.read_bytes(), "tenant-a", SCOPE)
