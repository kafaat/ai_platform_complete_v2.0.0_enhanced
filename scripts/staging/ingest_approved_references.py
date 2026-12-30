#!/usr/bin/env python3
"""Validate an exact field reference bundle. --apply publishes via v27's single writer."""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "services" / "sahool-platform"))

from scripts.runtime import v27_optional_services as runtime  # noqa: E402
from shared.ai.reference_approvals import MANIFEST_PATH, load_manifest  # noqa: E402
from shared.ai.reviewed_references import (  # noqa: E402
    confirmed_receipts,
    inspect_candidate,
    reviewed_chunks,
)


def _local_routes(service, env):
    expected = {
        "sahool-local-ai-rag": {
            "FIELD_SERVICE_URL": "http://sahool-field-management:8000",
            "RAG_RETRIEVAL_URL": "http://sahool-rag-retrieval:8000",
            "COLLECTION_NAME": "sahool_agri_kb",
        },
        "sahool-rag-retrieval": {
            "QDRANT_URL": "http://sahool-qdrant:6333",
            "OLLAMA_BASE_URL": "http://sahool-ollama:11434",
            "QDRANT_COLLECTION": "sahool_agri_kb",
        },
        "sahool-ai-agronomist": {"RAG_BASE_URL": "http://sahool-rag-retrieval:8000"},
    }[service]
    return not env.get("RAG_REINDEX_PROFILE_MANIFEST") and all(
        env.get(key, "").rstrip("/") == value for key, value in expected.items()
    )


def _post_local_bundle():
    """Run inside sahool-local-ai-rag only. The service token never leaves the container."""
    import os
    import sys

    import httpx

    response = httpx.post(
        "http://127.0.0.1:8000/v1/ingest",
        data={"tenant_id": sys.argv[1], "field_id": sys.argv[2]},
        files={"files": ("reviewed.sahool-ref.json", sys.stdin.buffer.read(), "application/json")},
        headers={"X-Agent-Token": os.environ["SAHOOL_AGENT_TOKEN"]},
        timeout=930,
        follow_redirects=False,
        trust_env=False,
    )
    if response.status_code != 200:
        print(response.status_code)
        sys.exit(1)
    sys.stdout.buffer.write(response.content)


def _containers(host, compose):
    pinned = {}
    for service in ("sahool-ai-agronomist", "sahool-rag-retrieval", "sahool-local-ai-rag"):
        cid = runtime.docker(host, *compose, "ps", "-a", "-q", "--no-trunc", service)
        if not re.fullmatch(r"[a-f0-9]{64}", cid):
            raise ValueError("missing_or_replicated_service")
        labels = json.loads(
            runtime.docker(host, "container", "inspect", "--format", "{{json .Config.Labels}}", cid)
        )
        path = Path(labels.get("com.docker.compose.project.working_dir", ""))
        if (
            labels.get("com.docker.compose.project") != "v27"
            or labels.get("com.docker.compose.service") != service
            or labels.get("com.docker.compose.oneoff", "").lower() != "false"
            or not path.is_absolute()
            or path.resolve() != ROOT
        ):
            raise ValueError("unexpected_project_directory_or_replica")
        pinned[service] = cid
    return host, pinned


def _invoke(targets, service, code, *args, data=b""):
    host, pinned = targets
    result = subprocess.run(
        ["docker", host, "exec", "-i", pinned[service], "python", "-c", code, *args],
        cwd=ROOT,
        input=data,
        capture_output=True,
        timeout=960 if data else 30,
        check=False,
    )
    if result.returncode:
        if data and result.stdout.strip() in (b"400", b"401", b"403", b"404", b"413", b"422"):
            raise ValueError(f"upload_rejected_http_{int(result.stdout)}")
        raise ValueError("publication_unconfirmed" if data else "container_check_failed")
    return result.stdout.strip()


def publish(args, raw, chunks):
    # Pin the local engine even under a remote Docker context. No operator-supplied URL,
    # service credentials, endpoint redirects, command-line document text or shell.
    host = runtime.local_host()
    compose = [
        "compose",
        "-p",
        "v27",
        "--env-file",
        str((ROOT / args.env_file).resolve()),
        "-f",
        "docker-compose.v9.yml",
    ]
    if args.gpu:
        compose.extend(["-f", "docker-compose.v9.gpu.yml", "--profile", "gpu"])
    targets = _containers(host, compose)
    expected = hashlib.sha256(MANIFEST_PATH.read_bytes()).hexdigest().encode()
    check = inspect.getsource(_local_routes) + (
        "\nimport hashlib, os, pathlib, sys\n"
        "if not _local_routes(sys.argv[1], os.environ): sys.exit(1)\n"
        "print(hashlib.sha256(pathlib.Path('/app/shared/ai/reference_approvals.json')"
        ".read_bytes()).hexdigest())"
    )
    for service in ("sahool-ai-agronomist", "sahool-rag-retrieval", "sahool-local-ai-rag"):
        if _invoke(targets, service, check, service) != expected:
            raise ValueError("deployed_manifest_mismatch")
    body = _invoke(
        targets,
        "sahool-local-ai-rag",
        inspect.getsource(_post_local_bundle) + "\n_post_local_bundle()",
        args.tenant_id,
        args.field_id,
        data=raw,
    )
    try:
        response = json.loads(body)
    except (UnicodeError, ValueError) as exc:
        raise ValueError("publication_unconfirmed") from exc
    if (
        not isinstance(response, dict)
        or response.get("status") != "ingested"
        or response.get("rejected") != 0
        or response.get("chunks") != len(chunks)
        or not confirmed_receipts(chunks, response.get("reviewed_receipts"))
    ):
        raise ValueError("publication_unconfirmed")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("tenant-id", "field-id", "crop", "region", "jurisdiction"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--payloads", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--gpu", action="store_true")
    parser.add_argument(
        "--candidate-manifest",
        type=Path,
        help="Compare a proposed review register locally. No publication or modification.",
    )
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    report = {"status": "BLOCKED", "certified": False, "publication_requested": args.apply}
    try:
        if args.candidate_manifest and args.apply:
            raise ValueError("candidate_publication_forbidden")
        raw = args.payloads.read_bytes()
        scope = {
            "field_id": args.field_id,
            "crop": args.crop,
            "region": args.region,
            "country": args.jurisdiction,
        }
        if args.candidate_manifest:
            report.update(
                inspect_candidate(
                    raw, args.tenant_id, scope, load_manifest(args.candidate_manifest)
                )
            )
            report["bundle_sha256"] = hashlib.sha256(raw).hexdigest()
            if report["removed"] or report["unexamined_additions_or_changes"]:
                raise ValueError("separate_review_required")
            report["status"] = "CANDIDATE_MATCHED"
            print(json.dumps(report, sort_keys=True))
            return 0
        chunks = reviewed_chunks(raw, args.tenant_id, scope)
        report.update(
            excerpts=len(chunks),
            crop_id=chunks[0]["metadata"]["crop"],
            bundle_sha256=hashlib.sha256(raw).hexdigest(),
        )
        if args.apply:
            publish(args, raw, chunks)
        report["status"] = "PUBLICATION_CONFIRMED" if args.apply else "INPUTS_MATCHED"
    except (runtime.Blocked, ValueError) as exc:
        message = str(exc)
        report["reason"] = message if message.replace("_", "").isalnum() else "invalid_input"
    except (OSError, subprocess.SubprocessError, AttributeError, TypeError):
        report["reason"] = "input_or_docker_unavailable"
    print(json.dumps(report, sort_keys=True))
    return 3 if report["status"] == "BLOCKED" else 0


if __name__ == "__main__":
    sys.exit(main())
