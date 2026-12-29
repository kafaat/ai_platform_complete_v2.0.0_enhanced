"""Checks shared by the live observer and the signed release reader."""

import re

REQUIRED = {
    "redis_live_test_summary.json": {"weather-service"},
    "model_provisioning_summary.json": {"edge-inference", "sam2-inference"},
}


def validate_identity(service: str, identity: object, commit: str) -> dict:
    if (
        not isinstance(identity, dict)
        or identity.get("service") != service
        or identity.get("metadata_source") != "immutable-image-file"
        or not re.fullmatch(r"[a-f0-9]{40}", commit)
        or len(set(commit)) == 1
        or identity.get("git_sha") != commit
        or not isinstance(identity.get("build_id"), str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", identity["build_id"])
    ):
        raise ValueError(f"{service} missing or mismatched runtime identity")
    return {k: identity[k] for k in ("service", "git_sha", "build_id", "metadata_source")}


def check_record(name: str, record: dict, commit: str) -> None:
    if name not in REQUIRED:
        return
    observed = record.get("runtime_identities")
    if not isinstance(observed, dict) or set(observed) != REQUIRED[name]:
        raise ValueError(f"{name} incomplete runtime observations")
    for service, identity in observed.items():
        validate_identity(service, identity, commit)
