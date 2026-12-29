"""Inspect local v27 readiness. Only --verify runs field-scoped transport probes.

No generation, ingest, service restarts, alias changes or host-side secrets.
Use one or more --query flags with reviewed Arabic and English questions.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import re
import subprocess
import time
import uuid
from pathlib import Path

if __package__:
    from .v27_optional_services import ROOT, Blocked, docker, local_host
else:
    from v27_optional_services import ROOT, Blocked, docker, local_host

RAG = "sahool-rag-retrieval"
CERT = ROOT / "scripts/ci/ai_rag_live_certification.py"


def _observe():
    import json
    import urllib.error
    import urllib.request

    from shared.ai.rag_readiness import rag_operational_ready

    class Direct(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None

    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), Direct())

    def status(url):
        try:
            with client.open(url, timeout=45) as resp:
                data = json.load(resp)
                return resp.status, data if isinstance(data, dict) else {}
        except urllib.error.HTTPError as exc:
            return exc.code, {}
        except (OSError, ValueError):
            return 0, {}

    rag, r = status("http://127.0.0.1:8000/readyz")
    ai, a = status("http://sahool-ai-agronomist:8000/readyz")
    deps = a.get("dependencies")
    identity = r.get("embedding_space_identity")
    details = a.get("details")
    observed = details.get("rag") if isinstance(details, dict) else None
    index = r.get("profile_index_revalidation")
    age = index.get("age_seconds") if isinstance(index, dict) else None
    interval = index.get("refresh_interval_seconds") if isinstance(index, dict) else None
    confirmed = (
        rag == 200
        and r.get("service") == "rag-retrieval"
        and rag_operational_ready(r)
        and type(age) in (float, int)
        and type(interval) in (float, int)
        and 0 <= age < interval < float("inf")
        and isinstance(identity, dict)
        and identity.get("basis") == "profile_bound"
        and ai == 200
        and a.get("service") == "ai-agronomist"
        and a.get("status") == "ready"
        and isinstance(observed, dict)
        and observed.get("status") == "ready"
        and "reason" in observed
        and observed["reason"] is None
        and observed.get("embedding_space_identity") == identity
        and isinstance(deps, dict)
        and {"rag", "knowledge_graph", "guardrails"} <= deps.keys()
        and all(v is True for v in deps.values())
    )
    parity = r.get("embedding_contract_parity")
    count = r.get("sparse_index_count")
    print(
        json.dumps(
            {
                "rag_http": rag,
                "advisor_http": ai,
                "operational": confirmed,
                "sparse_count": count if type(count) is int else None,
                "embedding_parity": parity if isinstance(parity, bool) else None,
            }
        )
    )


def target(host):
    cid = docker(
        host,
        "container",
        "ls",
        "--quiet",
        "--no-trunc",
        "--filter",
        "label=com.docker.compose.project=v27",
        "--filter",
        f"label=com.docker.compose.service={RAG}",
    )
    if not re.fullmatch(r"[0-9a-f]{64}", cid):
        raise Blocked("one_running_rag_required")
    labels = json.loads(
        docker(host, "container", "inspect", "--format", "{{json .Config.Labels}}", cid)
    )
    root = Path(labels["com.docker.compose.project.working_dir"])
    if (
        not root.is_absolute()
        or root.resolve() != ROOT
        or labels["com.docker.compose.service"] != RAG
        or labels["com.docker.compose.project"] != "v27"
        or labels["com.docker.compose.oneoff"].lower() != "false"
    ):
        raise Blocked("wrong_project")
    return cid


def execute(host, cid, program, *args):
    result = subprocess.run(
        ["docker", host, "exec", "-i", cid, "python", "-", *args],
        input=program,
        capture_output=True,
        timeout=360,
        check=False,
        cwd=ROOT,
    )
    if result.returncode not in (0, 2, 3, 4):
        raise Blocked("probe_not_executed")
    doc = json.loads(result.stdout)
    if not isinstance(doc, dict) or (
        result.returncode
        and doc.get("status") not in {"FAIL", "EVIDENCE_REQUIRED", "HARNESS_INVALID"}
    ):
        raise Blocked("invalid_probe_receipt")
    return doc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--tenant-id")
    parser.add_argument("--field-id")
    parser.add_argument("--crop")
    parser.add_argument("--query", action="append", default=[])
    args = parser.parse_args(argv)
    output = {"status": "HOLD", "answers_certified": False, "read_only": True, "transport": []}
    try:
        if args.verify and not (
            args.tenant_id
            and str(uuid.UUID(args.tenant_id)) == args.tenant_id
            and re.fullmatch(r"[a-zA-Z0-9_-]{1,50}", args.field_id or "")
            and (args.crop or "").strip()
            and 1 <= len(args.query) <= 20
            and all(q.strip() and len(q) <= 4000 for q in args.query)
        ):
            raise Blocked("explicit_scope_and_queries_required")
        host = local_host()
        cid = target(host)
        data = execute(host, cid, (inspect.getsource(_observe) + "\n_observe()").encode())
        output["readiness"] = data
        if (
            data.get("rag_http") != 200
            or data.get("advisor_http") != 200
            or data.get("operational") is not True
        ):
            raise Blocked("readiness_not_confirmed")
        if args.verify:
            for query in args.query:
                result = execute(
                    host,
                    cid,
                    CERT.read_bytes(),
                    "--rag-url=http://127.0.0.1:8000",
                    "--ai-url=http://sahool-ai-agronomist:8000",
                    "--qdrant-url=http://sahool-qdrant:6333",
                    "--ollama-url=http://sahool-ollama:11434",
                    "--tenant-id=" + args.tenant_id,
                    "--field-id=" + args.field_id,
                    "--crop=" + args.crop,
                    "--hybrid-query=" + query,
                    "--timeout=60",
                )
                # Bind a saved transport receipt to its exact question without
                # copying the farmer's text into the evidence report.
                output["transport"].append(
                    {
                        **result,
                        "query_sha256": hashlib.sha256(query.encode("utf-8")).hexdigest(),
                        "crop": args.crop,
                    }
                )
                if not (
                    result.get("status") == "PASS"
                    and result.get("read_only") is True
                    and result.get("evidence_scope") == "runtime_transport"
                    and result.get("tenant_id") == args.tenant_id
                    and result.get("field_id") == args.field_id
                    and any(
                        check.get("name") == "rag_hybrid_query"
                        and check.get("status") == "PASS"
                        and check.get("evidence", {}).get("ranking_trace")
                        for check in result.get("checks", [])
                    )
                ):
                    raise Blocked("transport_not_proven")
        if target(host) != cid:
            raise Blocked("runtime_changed")
        output["observed_at_unix"] = int(time.time())
        output["status"] = "PASS_TRANSPORT" if args.verify else "READINESS_ONLY"
    except Blocked as exc:
        output["reason"] = str(exc)
    except (ValueError, TypeError, AttributeError, KeyError, OSError, subprocess.SubprocessError):
        output["reason"] = "probe_unavailable"
    print(json.dumps(output, sort_keys=True))
    return 2 if output["status"] == "HOLD" else 0


if __name__ == "__main__":
    raise SystemExit(main())
