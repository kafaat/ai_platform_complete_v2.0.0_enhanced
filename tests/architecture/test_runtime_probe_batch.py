from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_batch_runner_exists_and_is_fail_closed_on_missing_urls():
    text = (ROOT / "scripts/ci/runtime_probe_batch.py").read_text()
    assert "missing:" in text
    assert "return 1" in text
    assert "--environment-id" in text
    assert "--deployment-manifest" in text


def test_runtime_overlay_mounts_repository_and_uses_profile():
    text = (ROOT / "docker-compose.runtime-verification.yml").read_text()
    assert "runtime-verifier:" in text
    assert ".:/workspace" in text
    assert "runtime-verification" in text


def test_verifiers_share_the_v9_internal_network_with_their_targets():
    """DEP-01 (audit 2026-12-05): the overlay is always merged with docker-compose.v9.yml,
    whose services sit only on ``sahool-internal``. A verifier without ``networks`` lands on
    ``<project>_default`` and cannot resolve any probe target."""
    import yaml

    overlay = yaml.safe_load(
        (ROOT / "docker-compose.runtime-verification.yml").read_text(encoding="utf-8")
    )
    v9 = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))
    assert "sahool-internal" in v9["networks"]
    target = v9["services"]["sahool-platform"]
    target_nets = (
        target["networks"] if isinstance(target["networks"], list) else list(target["networks"])
    )
    assert "sahool-internal" in target_nets
    for name in ("runtime-verifier", "functional-runtime-verifier"):
        nets = overlay["services"][name].get("networks") or []
        assert "sahool-internal" in nets, name
