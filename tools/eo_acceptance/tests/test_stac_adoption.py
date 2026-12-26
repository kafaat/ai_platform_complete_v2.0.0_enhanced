"""One bad catalogue comparison disqualifies even a fast measured alternative."""

import json
import sys

import pytest

from tools.eo_acceptance import run, stac


@pytest.mark.parametrize("mismatch", [True, False])
def test_fast_candidate_requires_every_paired_result_to_match(tmp_path, monkeypatch, mismatch):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "old": "https://old.invalid",
                "new": "https://new.invalid",
                "queries": [{"name": "yemen", "payload": {}}],
            }
        )
    )
    out = tmp_path / "out.json"
    calls = []

    def crawl(client, url, payload, limiter, token):
        return {}, {"seconds": 0.1 if "new" in url else 1.0}

    def compare(first, second):
        calls.append(True)
        return {"correctness_pass": not (mismatch and len(calls) == 7)}

    monkeypatch.setattr(run.subprocess, "check_output", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(stac, "crawl", crawl)
    monkeypatch.setattr(stac, "compare", compare)
    monkeypatch.setattr(
        sys, "argv", ["run", "stac", "--manifest", str(manifest), "--output", str(out)]
    )
    assert run.main() == int(mismatch)
    (row,) = json.loads(out.read_text())["results"]
    assert len(calls) == 20
    assert row["adoption_pass"] is (not mismatch)
