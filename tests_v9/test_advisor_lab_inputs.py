"""Qualification input and synthetic field smoke stay within their declared scope."""

import json
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.staging import advisor_lab_inputs as lab
from shared.ai.reference_approvals import content_digest

pytestmark = pytest.mark.unit


def _fixture(tmp_path):
    text = "مقتطف اصطناعي لاختبار تطابق البصمة"
    approvals = tmp_path / "approvals.json"
    payloads = tmp_path / "payloads.json"
    approvals.write_text(
        json.dumps(
            {
                "schema": "sahool.reference_approval_manifest",
                "schema_version": 1,
                "approvals": [
                    {
                        "approval_id": "unit-fixture-review",
                        "content_digest": content_digest(text),
                        "source_revision": "test-rev",
                        "source": {
                            "title": "Fixture",
                            "publisher": "Test",
                            "publication_date": "2020-01-01",
                        },
                        "reviewer": {"name": "Test reviewer", "identity": "unit-fixture"},
                        "reviewed_on": "2020-01-02",
                        "valid_until": "2099-01-01",
                        "applicability": {
                            "crops": ["wheat"],
                            "regions": ["Taizz"],
                            "jurisdiction": "YE",
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    row = {
        "page_content": text,
        "metadata": {
            "chunk_id": "fixture-1",
            "tenant_id": "lab-tenant",
            "source_revision": "test-rev",
        },
    }
    args = Namespace(
        approvals=approvals,
        payloads=payloads,
        tenant_id="lab-tenant",
        crop="wheat",
        region="Taizz",
        jurisdiction="YE",
    )
    return args, row


def test_empty_manifest_keeps_qualification_blocked(tmp_path):
    manifest = tmp_path / "approvals.json"
    manifest.write_text(
        '{"schema":"sahool.reference_approval_manifest","schema_version":1,"approvals":[]}',
        encoding="utf-8",
    )
    code, report = lab.check_inputs(
        Namespace(
            approvals=manifest,
            payloads=None,
            tenant_id=None,
            crop=None,
            region=None,
            jurisdiction=None,
        )
    )
    assert code == 3
    assert report["status"] == "BLOCKED"
    assert report["blockers"] == ["reviewed_approvals_missing", "corpus_export_missing"]


def test_proposed_approval_shape_is_rejected_without_creating_an_approval(tmp_path):
    args, _ = _fixture(tmp_path)
    fake = '{"version":"1.0.0","jurisdictions":{"يمن":{}}}'
    args.approvals.write_text(fake, encoding="utf-8")
    code, report = lab.check_inputs(args)
    assert code == 2 and report["blockers"] == ["invalid_or_unreadable_approval_manifest"]
    assert args.approvals.read_text(encoding="utf-8") == fake


@pytest.mark.parametrize(
    "variant", ["match", "foreign_tenant", "wrong_jurisdiction", "seed", "edited"]
)
def test_input_preflight_matches_exact_review_and_scope(tmp_path, variant):
    args, row = _fixture(tmp_path)
    if variant == "foreign_tenant":
        row["metadata"]["tenant_id"] = "other-tenant"
    if variant == "wrong_jurisdiction":
        args.jurisdiction = "other-jurisdiction"
    if variant == "seed":
        row["metadata"]["chunk_id"] = "seed:100"
    if variant == "edited":
        row["page_content"] += " محرر"
    args.payloads.write_text(json.dumps([row]), encoding="utf-8")
    code, report = lab.check_inputs(args)
    assert report["authority_promotion"] is False
    assert row["page_content"] not in json.dumps(report, ensure_ascii=False)
    if variant == "match":
        assert code == 0 and report["status"] == "INPUTS_MATCHED"
        assert report["matching_approved_excerpts"] == 1
    else:
        assert code == 3 and report["status"] == "BLOCKED"
        assert report["matching_approved_excerpts"] == 0
        assert report["blockers"] == ["no_approved_excerpt_matches_field_scope"]


def _disposable_lab_env(monkeypatch):
    monkeypatch.setenv("SAHOOL_ENV", "evidence-lab")
    monkeypatch.setenv(
        "TEST_DATABASE_URL", "postgresql://fixture:secret@localhost:55432/evidence_lab"
    )
    monkeypatch.setenv(
        "TEST_DATABASE_ADMIN_URL", "postgresql://admin:secret@localhost:55432/evidence_lab"
    )


def test_field_smoke_refuses_a_remote_database_before_running_tests(monkeypatch):
    _disposable_lab_env(monkeypatch)
    monkeypatch.setenv(
        "TEST_DATABASE_ADMIN_URL", "postgresql://admin:secret@remote:55432/evidence_lab"
    )
    monkeypatch.setattr(lab.subprocess, "run", lambda *a, **kw: pytest.fail("tests were started"))
    code, report = lab.field_smoke()
    assert code == 3 and report["blockers"] == ["disposable_loopback_evidence_lab_required"]


@pytest.mark.parametrize("skipped", [0, 1])
def test_field_smoke_requires_a_complete_junit_receipt(monkeypatch, skipped):
    _disposable_lab_env(monkeypatch)

    def run(command, **options):
        assert options["env"]["INTERNAL_TENANT_ASSERTION_CERTIFICATION_REQUIRED"] == "1"
        target = next(arg.split("=", 1)[1] for arg in command if arg.startswith("--junitxml="))
        Path(target).write_text(
            f'<testsuites><testsuite tests="2" errors="0" failures="0" skipped="{skipped}"/>'
            "</testsuites>",
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(lab.subprocess, "run", run)
    code, report = lab.field_smoke()
    assert report["scope"] == "synthetic_field_smoke"
    assert report["authority_promotion"] is False
    assert report["status"] == ("BLOCKED" if skipped else "SMOKE_PASSED")
    assert code == (2 if skipped else 0)
