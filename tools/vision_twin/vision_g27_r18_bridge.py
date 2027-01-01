"""Read-only adapter: G2.7's twin-architecture-model/v1 to R18 normalized graph.

Retains source evidence and UNKNOWN ownership; never upgrades declarations to live proof.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO = "kafaat/ai_platform_complete_v2.0.0_enhanced"
TEMPLATE = Path(__file__).with_name("vision_declared.json")
# File-level anchors only. An anchor cannot prove a relationship.
SOURCES = {
    "raster": ("services/raster-service/main.py", "import raster_app_factory"),
    "indicators": (
        "services/indicators-service/observation_timeline.py",
        "{RASTER_SERVICE_URL}/v1/fields/",
    ),
    "vegetation": (
        "services/vegetation-analysis-service/routers/anomalies.py",
        "{baseline_router.INDICATORS_SERVICE_URL}/v1/fields/",
    ),
    "diagnosis": (
        "services/vegetation-analysis-service/diagnosis_engine.py",
        "def build_diagnosis(",
    ),
    "edge": (
        "services/edge-inference/models/pest_detector.py",
        "class EdgePestDetector:",
    ),
    "scout": (
        "services/scout-ingest-service/detection_link_api.py",
        "class DetectionLinkEventIn(",
    ),
    "decision": (
        "services/decision-service/main.py",
        'stage: Literal["decision", "candidate"]',
    ),
    "platform": (
        "services/sahool-platform/core/ndvi_analysis.py",
        "def analyze_ndvi_series(",
    ),
    "mobile": (
        "mobile/sahool_app/lib/features/scouting/presentation/new_observation_cubit.dart",
        "class NewObservationCubit extends",
    ),
}


def convert_g27_to_r18(g27: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(g27, dict) or g27.get("schema") != "twin-architecture-model/v1":
        raise ValueError("G27_SCHEMA_REQUIRED")
    if not isinstance(g27.get("project"), dict):
        raise TypeError("G27_PROJECT_REQUIRED")
    entities = g27.get("entities", [])
    relationships = g27.get("relationships", [])
    assets = g27.get("data_assets", [])
    if not all(isinstance(x, list) for x in (entities, relationships, assets)):
        raise ValueError("G27_COLLECTION_INVALID")
    if not isinstance(g27.get("evidence", []), list):
        raise TypeError("G27_EVIDENCE_COLLECTION_INVALID")
    evidence_ids = set()
    for record in g27.get("evidence", []):
        if (
            not isinstance(record, dict)
            or not isinstance(record.get("id"), str)
            or not record["id"]
            or record["id"] in evidence_ids
        ):
            raise ValueError("G27_EVIDENCE_ID_INVALID_OR_DUPLICATE")
        if record.get("verification") != "UNVERIFIED":
            raise ValueError("G27_UNEXPECTED_VERIFICATION")
        evidence_ids.add(record["id"])

    def validate_evidence_refs(item: dict[str, Any]) -> None:
        refs = item.get("evidence_ids", [])
        if (
            not isinstance(refs, list)
            or not refs
            or any(not isinstance(ref, str) or ref not in evidence_ids for ref in refs)
        ):
            raise ValueError("G27_DANGLING_EVIDENCE_REFERENCE")

    nodes = []
    seen = set()
    for entity in entities:
        if not isinstance(entity, dict):
            raise TypeError("G27_ENTITY_INVALID")
        validate_evidence_refs(entity)
        id_ = entity.get("id")
        if not isinstance(id_, str) or not id_ or id_ in seen:
            raise ValueError("G27_ENTITY_ID_INVALID_OR_DUPLICATE")
        seen.add(id_)
        nodes.append(
            {
                "id": id_,
                "label": entity.get("label", id_),
                "kind": entity.get("kind", "unknown"),
                "owner": "UNKNOWN",
                "evidence_ids": entity.get("evidence_ids", []),
                "authority": "G27_DECLARED_UNVERIFIED",
            }
        )
    if not seen:
        raise ValueError("G27_EMPTY_GRAPH")
    edges = []
    relations = set()
    for rel in relationships:
        if not isinstance(rel, dict):
            raise TypeError("G27_RELATION_INVALID")
        validate_evidence_refs(rel)
        rid = rel.get("id")
        if not isinstance(rid, str) or not rid or rid in relations:
            raise ValueError("G27_RELATION_ID_INVALID_OR_DUPLICATE")
        relations.add(rid)
        if (
            not all(isinstance(rel.get(k), str) for k in ("source", "target"))
            or rel.get("source") not in seen
            or rel.get("target") not in seen
        ):
            raise ValueError("G27_DANGLING_RELATION")
        edges.append(
            {
                "source": rel["source"],
                "target": rel["target"],
                "kind": rel.get("kind", "UNKNOWN"),
                "evidence_ids": rel.get("evidence_ids", []),
                "authority": "G27_DECLARED_UNVERIFIED",
            }
        )
    for asset in assets:
        if not isinstance(asset, dict):
            raise TypeError("G27_ASSET_INVALID")
        validate_evidence_refs(asset)
    asset_ids = [asset.get("id") for asset in assets]
    if (
        not all(isinstance(x, str) for x in asset_ids)
        or len(set(asset_ids)) != len(asset_ids)
        or any(x not in seen for x in asset_ids)
    ):
        raise ValueError("G27_ASSET_ID_INVALID_OR_MISSING_NODE")
    for asset in assets:
        for role, edge_kind, reverse in (
            ("producer_ids", "PRODUCES_DECLARED", False),
            ("consumer_ids", "CONSUMES_DECLARED", True),
        ):
            refs = asset.get(role, [])
            if (
                not isinstance(refs, list)
                or not all(isinstance(r, str) for r in refs)
                or len(set(refs)) != len(refs)
            ):
                raise ValueError("G27_ASSET_ROLE_INVALID")
            for ref in refs:
                if ref not in seen or asset.get("id") not in seen:
                    raise ValueError("G27_UNRESOLVED_ASSET_RELATION")
                edges.append(
                    {
                        "source": asset["id"] if reverse else ref,
                        "target": ref if reverse else asset["id"],
                        "kind": edge_kind,
                        "evidence_ids": asset.get("evidence_ids", []),
                        "authority": "G27_DECLARED_UNVERIFIED",
                    }
                )
        for field in ("owner_id", "sor_id"):
            ref = asset.get(field)
            if ref is not None:
                raise ValueError("G27_UNRESOLVED_AUTHORITY_REFERENCE")
    return {
        "project": {
            "id": g27.get("project", {}).get("id", "g27-import"),
            "title": "SAHOOL Vision G2.7 declared graph",
            "revision": g27.get("project", {}).get("revision"),
            "source": "G27_ADAPTER",
            # R18 normalizes away additional top-level collections during import.
            "source_repository": g27["project"].get("repository"),
            "g27_declarations": {
                "authority": "DECLARED_UNVERIFIED",
                "data_assets": assets,
                "evidence": g27.get("evidence", []),
            },
            "authority": "DECLARED_UNVERIFIED",
            "production_verified": False,
        },
        "nodes": nodes,
        "edges": edges,
        "apis": [],
        "tables": [],
        "events": [],
        "workflows": [],
        "data_assets": assets,
        "evidence": g27.get("evidence", []),
        "source_schema": g27["schema"],
    }


def build_model(revision: str, read_blob: Callable[[str, str], bytes]) -> dict[str, Any]:
    """Bind the nine reviewed source locations to bytes at one commit."""
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("full Git commit required")
    model = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    if model["project"]["repository"] != REPO or model["assurance"] != "DECLARED_UNVERIFIED":
        raise ValueError("unexpected template scope")
    model["project"]["revision"] = revision
    model["evidence"] = []
    for name, (path, anchor) in SOURCES.items():
        raw = read_blob(revision, path)
        lines = [i for i, line in enumerate(raw.decode("utf-8").splitlines(), 1) if anchor in line]
        if len(lines) != 1:
            raise ValueError(f"missing or ambiguous source anchor: {path}")
        model["evidence"].append(
            {
                "id": f"ev:{name}",
                "pointer": f"https://github.com/{REPO}/blob/{revision}/{path}#L{lines[0]}",
                "source_sha256": hashlib.sha256(raw).hexdigest(),
                "kind": "CODE_PATH_REFERENCE_REVIEW_REQUIRED",
                "verification": "UNVERIFIED",
            }
        )
    return model


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", "--no-replace-objects", *args])


def read_git_blob(revision: str, path: str) -> bytes:
    entry = git("ls-tree", revision, "--", path)
    if not entry.startswith((b"100644 blob ", b"100755 blob ")):
        raise ValueError(f"expected regular file at {revision}: {path}")
    return git("cat-file", "blob", f"{revision}:{path}")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key: {key}")
        result[key] = value
    return result


def verify_snapshot(raw: str, expected: dict[str, Any]) -> None:
    """Require the exact regenerated contract, including all links and source digests."""
    supplied = json.loads(raw, object_pairs_hook=_unique_object)
    # JSON encoding distinguishes False from 0, unlike Python equality.
    if json.dumps(supplied, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise ValueError("snapshot differs from the selected commit or declarations")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", default="HEAD", help="HEAD or a full commit SHA")
    parser.add_argument("--format", choices=("g27", "r18"), default="r18")
    parser.add_argument(
        "--verify",
        type=Path,
        help="Check an existing snapshot against the selected Git commit",
    )
    args = parser.parse_args()
    if args.revision != "HEAD" and not re.fullmatch("[0-9a-f]{40}", args.revision):
        parser.error("use HEAD or a full commit SHA")
    revision = git("rev-parse", "--verify", args.revision + "^{commit}").decode().strip()
    model = build_model(revision, read_git_blob)
    graph = convert_g27_to_r18(model)
    output = graph if args.format == "r18" else model
    if args.verify is not None:
        try:
            verify_snapshot(args.verify.read_text(encoding="utf-8"), output)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        return
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
