"""Exercise a private RAG shadow and rollback. No serving alias or approval is changed.

Requires the project's Python service dependencies, two locally cached Docker images,
a loopback Ollama with the pinned embedding model and optionally TEST_DATABASE_URL.
No generation, model pull or real field data. Only the lab's own containers are stopped.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[2]
SERVICES = ROOT / "services"
sys.path[:0] = [str(ROOT), str(SERVICES / "sahool-platform"), str(SERVICES / "rag-retrieval")]

from reindex_manifest import (  # noqa: E402
    InventorySpec,
    ReindexSpec,
    inventory,
    prepare_shadow_reindex,
)
from retrieval_profile import NOMIC_DIGEST, NOMIC_PROFILE  # noqa: E402
from runtime_transport import ReindexOllamaProvider, ReindexQdrantClient  # noqa: E402

from shared.ai.rag_readiness import rag_operational_ready  # noqa: E402
from shared.ai.rag_rollout import SCHEMA, digest  # noqa: E402
from shared.ai.seed_claims import partition_generation_references  # noqa: E402
from shared.security.tenant_assertion_headers import tenant_assertion_headers  # noqa: E402

QDRANT = "qdrant/qdrant:v1.17.1"
REDIS = "redis:7-alpine"
DOCKER = ["docker", "--host=unix:///var/run/docker.sock"]
MODEL = "nomic-embed-text"
QUERY = "ما علامة مراجعة حقل السدرة التجريبي؟"


class LabHold(Exception):
    """An expected refusal. Never put response body or environment values in the reason."""


def require(value, reason):
    if not value:
        raise LabHold(reason)


def docker(*args):
    return subprocess.check_output(
        [*DOCKER, *args], timeout=30, text=True, stderr=subprocess.DEVNULL, encoding="utf-8"
    ).strip()


@contextmanager
def dependency(port, *args):
    cid = docker("run", "--pull=never", "-d", "--rm", "-p", f"127.0.0.1::{port}", *args)
    require(re.fullmatch("[a-f0-9]{64}", cid), "invalid_lab_container")
    try:
        addr = docker("port", cid, f"{port}/tcp")
        require(re.fullmatch(r"127\.0\.0\.1:\d+", addr), "loopback_required")
        yield addr
    finally:
        docker("stop", "-t", "3", cid)


def start(stack, client, name, env):
    process_env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.pathsep.join(
            map(str, [SERVICES / name, SERVICES, ROOT, SERVICES / "sahool-platform"])
        ),
        "SAHOOL_ENV": "evidence-lab",
        "AI_GENERATION_ENABLED": "false",
        "PLATFORM_URL": "http://127.0.0.1:1",
        **env,
    }
    app = "ai_agronomist.main:app" if name == "ai_agronomist" else "main:app"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        fd = listener.fileno()
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        process = stack.enter_context(
            subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    app,
                    "--fd",
                    str(fd),
                    "--no-access-log",
                    "--log-level",
                    "error",
                ],
                cwd=SERVICES / name,
                env=process_env,
                pass_fds=(fd,),
                stdout=subprocess.DEVNULL,
            )
        )
        stack.callback(process.terminate)
    for _ in range(120):
        require(process.poll() is None, f"{name}_startup_failed")
        try:
            if client.get(origin + "/healthz", timeout=0.6).status_code == 200:
                return origin
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    raise LabHold(f"{name}_startup_timeout")


def chunk(tenant, field, text):
    doc = hashlib.sha256(f"{tenant}:{field}".encode()).hexdigest()
    digest = hashlib.sha256(text.encode()).hexdigest()
    return {
        "chunk_id": hashlib.sha256(f"{doc}:0:{text}".encode()).hexdigest(),
        "tenant_id": tenant,
        "text": text,
        "source_type": "uploaded_document",
        "document_id": doc,
        "chunk_index": 0,
        "total_chunks": 1,
        "metadata": {
            "source_uri": f"tenant-upload://{tenant}/sample-{field}.txt",
            "source_revision": "sha256:" + digest,
            "license": "synthetic-lab",
            "publisher": "synthetic-lab",
            "field_id": field,
            "crop": "wheat",
            "region": "lab",
            "evidence_level": "document",
        },
    }


def test_db():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        return {}
    p = urlsplit(url)
    require(
        p.scheme in {"postgres", "postgresql"}
        and p.hostname in {"127.0.0.1", "::1"}
        and p.port
        and p.path in {"/sahool_test", "/evidence_lab"}
        and not p.query
        and not p.fragment,
        "disposable_local_test_database_required",
    )
    return {"DATABASE_URL": url}


def lab_ingest_origin(origin, config):
    """Restrict synthetic ingestion to our private, loopback-only lab collection."""
    require(
        re.fullmatch(r"http://127[.]0[.]0[.]1:[0-9]{1,5}", origin)
        and re.fullmatch(r"http://127[.]0[.]0[.]1:[0-9]{1,5}", config["QDRANT_URL"])
        and re.fullmatch(r"sahool_lab_[0-9a-f]{32}", config["QDRANT_COLLECTION"]),
        "private_synthetic_collection_required",
    )
    return origin


def verify(report, ollama_port, *, ranking_only=False):
    require(1024 <= ollama_port <= 65535, "invalid_port")
    ollama = f"http://127.0.0.1:{ollama_port}"
    encoder = ReindexOllamaProvider(ollama, MODEL)
    require(encoder.model_digest() == NOMIC_DIGEST, "embedding_identity_mismatch")
    require(
        len(encoder.embed("SAHOOL retrieval readiness probe")) == 768, "embedding_shape_mismatch"
    )
    report.update(embedding_model=MODEL, model_digest=NOMIC_DIGEST, vector_size=768)
    db = test_db()
    with ExitStack() as stack:
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="sahool-rag-lab-")))
        client = stack.enter_context(httpx.Client(timeout=30, trust_env=False))
        qdrant = "http://" + stack.enter_context(
            dependency(6333, "-e", "QDRANT__TELEMETRY_DISABLED=true", QDRANT)
        )
        redis = "redis://" + stack.enter_context(
            dependency(6379, REDIS, "redis-server", "--appendonly", "yes")
        )
        token = secrets.token_hex(32)
        env = {
            "SAHOOL_AGENT_TOKEN": token,
            "SAHOOL_AGENT_REDIS_URL": redis + "/1",
            "SAHOOL_AGENT_STORE_BACKEND": "redis",
        }
        for prefix in ("AI_AGRONOMIST", "KNOWLEDGE_GRAPH", "RAG_RETRIEVAL"):
            env[prefix + "_TENANT_ASSERTION_KEY"] = secrets.token_hex(32)
            env[prefix + "_TENANT_ASSERTION_REDIS_URL"] = redis + "/2"
        env["AI_AGRONOMIST_ALLOWED_CALLERS"] = "sahool-platform"
        if not ranking_only:
            graph = start(
                stack, client, "knowledge-graph", {**env, "KG_SQLITE_PATH": str(tmp / "kg.db")}
            )
            guard = start(stack, client, "guardrails-engine", {**env, **db})
            kg = client.get(graph + "/readyz")
            gr = client.get(guard + "/readyz")
            require(
                kg.status_code == 200 and kg.json().get("status") == "ready",
                "knowledge_graph_unready",
            )
            require(
                gr.status_code == 200 and gr.json().get("status") == "ready", "guardrails_unready"
            )
            report.update(guardrails=gr.json().get("human_review"), graph="ready")
            require(not db or report["guardrails"] == "durable", "durable_review_unconfirmed")
        raw = "sahool_lab_" + uuid4().hex
        shadow = "sahool_rag_reindex_" + uuid4().hex
        config = {
            **env,
            "QDRANT_URL": qdrant,
            "OLLAMA_BASE_URL": ollama,
            "EMBEDDING_MODEL": MODEL,
            "QDRANT_COLLECTION": raw,
        }
        baseline = start(stack, client, "rag-retrieval", config)
        tenant, other, field = (str(uuid4()) for _ in range(3))
        first = chunk(
            tenant, field, "سجل حقل السدرة التجريبي يحمل علامة مراجعة السدرة-٣٤. نص مختبري فقط."
        )
        docs = [
            first,
            chunk(tenant, str(uuid4()), "سجل حقل آخر وعلامة مختلفة تمامًا."),
            chunk(other, field, "مستأجر آخر وعلامة مختلفة تمامًا."),
        ]

        if ranking_only:
            from scripts.staging.advisor_rank_lab import corpus, evaluate

            docs = corpus(chunk, tenant, other, field)

        def headers(path, who=tenant, channel="RAG_RETRIEVAL"):
            return {
                "X-Agent-Token": token,
                **tenant_assertion_headers(
                    key=env[channel + "_TENANT_ASSERTION_KEY"],
                    key_id="current",
                    service="sahool-platform",
                    tenant_id=who,
                    method="POST",
                    path=path,
                ),
            }

        ingest_url = lab_ingest_origin(baseline, config) + "/v1/ingest"
        for doc in docs:
            response = client.post(
                ingest_url,
                json={"chunks": [doc]},
                headers=headers(urlsplit(ingest_url).path, doc["tenant_id"]),
            )
            require(
                response.status_code == 200 and response.json().get("ingested") == 1,
                "ingestion_failed",
            )
        report["synthetic_points"] = len(docs)
        require(
            not rag_operational_ready(client.get(baseline + "/readyz").json()),
            "legacy_was_admitted",
        )
        source = ReindexQdrantClient(qdrant, raw)
        original = inventory(source.scroll_payloads(), InventorySpec(raw))
        spec = ReindexSpec(
            raw,
            shadow,
            uuid4().hex,
            NOMIC_DIGEST,
            original["payload_digest"],
            "search_document: ",
            retrieval_profile=NOMIC_PROFILE,
        )
        receipt = prepare_shadow_reindex(source, encoder, spec, client_factory=ReindexQdrantClient)
        report.update(
            aliases_preserved=receipt["aliases_preserved"],
            source_preserved=receipt["source_preserved"],
        )
        manifest = tmp / "manifest.json"
        manifest.write_text(json.dumps(receipt), encoding="utf-8")
        with ExitStack() as candidate:
            rag = start(
                candidate,
                client,
                "rag-retrieval",
                {
                    **config,
                    "QDRANT_COLLECTION": shadow,
                    "RAG_REINDEX_PROFILE_MANIFEST": str(manifest),
                },
            )
            ready = client.get(rag + "/readyz")
            require(
                ready.status_code == 200 and rag_operational_ready(ready.json()), "shadow_not_ready"
            )
            report["shadow_ready"] = True
            path = "/v1/search"
            search = {"tenant_id": tenant, "query": QUERY, "field_id": field, "crop": "wheat"}
            if ranking_only:

                def lookup(request):
                    response = client.post(rag + path, json=request, headers=headers(path))
                    require(response.status_code == 200, "ranking_query_failed")
                    return response.json()

                report["ranking"] = evaluate(docs, tenant, field, lookup, digest(receipt))
                require(report["ranking"]["all_queries_hit_at_3"], "synthetic_top_three_miss")
                return
            signed = headers(path)
            result = client.post(rag + path, json=search, headers=signed)
            require(result.status_code == 200, "search_failed")
            require(result.json().get("profile_sha256") == digest(receipt), "profile_mismatch")
            report["search_profile_bound"] = True
            hits = result.json()["annotations"]
            require(
                len(hits) == 1
                and hits[0]["chunk_id"] == first["chunk_id"]
                and hits[0]["text"] == first["text"]
                and hits[0]["tenant_id"] == tenant
                and hits[0]["field_id"] == field,
                "scope_or_text_mismatch",
            )
            replay = client.post(rag + path, json=search, headers=signed)
            require(
                replay.status_code == 403
                and replay.json().get("detail") == "tenant_assertion_replayed",
                "nonce_replay",
            )
            require(
                client.post(rag + path, json=search, headers=headers(path, other)).status_code
                == 403,
                "scope_bypass",
            )
            allowed, held = partition_generation_references(
                hits, crop="wheat", region="lab", jurisdiction="lab"
            )
            require(
                not allowed and len(held) == 1 and "text" not in held[0],
                "unreviewed_reference_accepted",
            )
            report.update(
                tenant_and_field_isolated=True, replay_refused=True, unreviewed_text_held=True
            )
            ledger = tmp / "rollout.json"
            ledger.write_text(
                json.dumps({"schema": SCHEMA, "stage": "shadow", "entries": {}}), encoding="utf-8"
            )
            env["ADVISOR_RAG_ROLLOUT_FILE"] = str(ledger)
            advisor = start(
                candidate,
                client,
                "ai_agronomist",
                {**env, "RAG_BASE_URL": rag, "GUARDRAILS_URL": guard, "KNOWLEDGE_GRAPH_URL": graph},
            )
            state = client.get(advisor + "/readyz")
            require(state.status_code == 200, "advisor_dependencies_unready")
            status = state.json()
            deps = status["dependencies"]
            require(
                all(
                    deps.get(k) is True
                    for k in ("rag", "guardrails", "knowledge_graph", "request_replay_aof")
                )
                and status["details"]["rag"]["embedding_space_identity"]
                == ready.json()["embedding_space_identity"]
                and status["details"]["rag"]["reason"] is None,
                "advisor_parity_unproven",
            )
            report["dependencies"] = deps
            require(
                status["details"].get("reference_release")
                == {"stage": "shadow", "status": "withheld", "active": 0}
                and ready.json().get("profile_sha256") == digest(receipt),
                "shadow_release_identity_unverified",
            )
            report["shadow_gate_readable"] = True
            ledger.write_text("{", encoding="utf-8")
            impaired = client.get(advisor + "/readyz")
            require(
                impaired.status_code == 200
                and impaired.json()["details"]["reference_release"]["status"] == "hold",
                "unreadable_release_not_isolated",
            )
            report["damaged_release_isolated"] = True
            ledger.write_text(
                json.dumps({"schema": SCHEMA, "stage": "shadow", "entries": {}}), encoding="utf-8"
            )
            path = "/v1/query"
            response = client.post(
                advisor + path,
                json={"question": QUERY, "crop": "wheat", "tenant_id": tenant},
                headers=headers(path, channel="AI_AGRONOMIST"),
            )
            require(response.status_code == 200, "advisor_query_failed")
            annotations = response.json()["annotations"]
            require(
                annotations["rag_retrieval"]["available"]
                and not annotations["rag"]
                and any(
                    x.get("chunk_id") == first["chunk_id"]
                    for x in annotations["unverified_seed_references"]
                )
                and first["text"] not in response.text,
                "advisor_approval_boundary_failed",
            )
            require(
                annotations["graph_retrieval_expansion"]["knowledge_graph_available"],
                "kg_not_queried",
            )
            report["advisor_query_held_synthetic_text"] = True
            report["advisor_kg_available"] = True
        path = "/v1/search"
        restored = client.post(baseline + path, json=search, headers=headers(path))
        require(
            restored.status_code == 200
            and [v["chunk_id"] for v in restored.json()["annotations"]] == [first["chunk_id"]]
            and inventory(source.scroll_payloads(), InventorySpec(raw)) == original,
            "rollback_unverified",
        )
        report["rollback_original_readable"] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ollama-port", type=int, required=True)
    parser.add_argument(
        "--ranking-only",
        action="store_true",
        help="Bilingual synthetic ranking and filter probes, without advisor or generation",
    )
    args = parser.parse_args()
    report = {
        "status": "HOLD",
        "scope": "isolated_retrieval_lab",
        "production_qualified": False,
        "generation_enabled": False,
        "authority_promotion": False,
    }
    try:
        verify(report, args.ollama_port, ranking_only=args.ranking_only)
        report["status"] = "LAB_PASSED"
    except LabHold as exc:
        report["reason"] = str(exc)
    except Exception as exc:
        report["reason"] = type(exc).__name__
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] == "LAB_PASSED" else 3


if __name__ == "__main__":
    raise SystemExit(main())
