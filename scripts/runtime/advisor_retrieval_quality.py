"""Measure reviewed search and citation quality on paired captures. No network or writes.

--judgments JSON contains scope (tenant_id, field_id, crop, region, jurisdiction),
k, judgment_provenance and queries. Each query has query_sha256, answer_sha256
(UTF-8 text digests) and a labels list. Each label names tenant_id, chunk_id,
content_digest, source_revision, relevance (0..3), and supports_answer (boolean
judged against that exact answer). Include missed relevant excerpts for recall.

--observations JSON has the same scope and queries keyed by query_sha256, each
with search (the /v1/search body in rank order) and advisor (the /v1/chat body).
--transport optionally binds these pairs to a v27_advisor_probe --verify receipt.
Keep captures private. Only counts, aggregate metrics and input digests are emitted.
MEASURED describes the supplied captures. Ranking metrics are relative to the
supplied judgments; this tool does not verify corpus-wide relevance coverage.
It never authenticates the reviewer, certifies a deployment, or authorizes
generated advice.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from pathlib import Path
from statistics import fmean

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from certification.evidence.chatgpt_closure_nine_20261016.rag.relevance_experiment import (  # noqa: E402
    metrics,
)
from shared.ai import reference_approvals as reviews  # noqa: E402
from shared.ai.seed_claims import seed_claim_details  # noqa: E402
from shared.ai.structured_advisory import digest as advisory_digest  # noqa: E402


class InvalidCapture(ValueError):
    """Fixed reason codes only. No raw excerpt, question or identity data."""


def _require(condition, code):
    if not condition:
        raise InvalidCapture(code)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "duplicate_key")
        result[key] = value
    return result


def _queries(rows):
    _require(isinstance(rows, list) and rows, "queries_required")
    result = {}
    for row in rows:
        digest = row["query_sha256"]
        _require(re.fullmatch(r"[a-f0-9]{64}", digest), "invalid_query_digest")
        _require(digest not in result, "duplicate_query")
        result[digest] = row
    return result


def _key(row, scope, *, label=False):
    tenant, chunk = row["tenant_id"], row["chunk_id"]
    _require(tenant in (scope["tenant_id"], "__global__"), "outside_tenant_scope")
    _require(isinstance(chunk, str) and chunk.strip(), "chunk_id_required")
    if not label:
        _require(
            row.get("field_id") == scope["field_id"]
            or (tenant == "__global__" and row.get("field_id") is None),
            "outside_field_scope",
        )
    return tenant, chunk


def _eligibility(row, scope, approvals):
    if seed_claim_details(row):
        return "seed_claim_not_verified_against_original"
    if row.get("generation_hold_reason") or row.get("type") != "rag_annotation":
        return "held_or_unknown_annotation"
    reason = reviews.generation_hold_reason(
        row,
        approvals,
        crop=scope["crop"],
        region=scope["region"],
        jurisdiction=scope["jurisdiction"],
        retrieved=True,
    )
    if reason:
        return reason
    record = approvals[row["content_digest"], row["source_revision"]]
    if not all(record["source"].get(key) for key in ("source_uri", "license", "locator")):
        return "incomplete_reviewed_provenance"
    return None


def _check_transport(result, scope, hits):
    _require(
        result["status"] == "PASS"
        and result["read_only"] is True
        and result["evidence_scope"] == "runtime_transport"
        and all(result[key] == scope[key] for key in ("tenant_id", "field_id", "crop")),
        "transport_scope_mismatch",
    )
    checks = [c for c in result["checks"] if c["name"] == "rag_hybrid_query"]
    _require(len(checks) == 1 and checks[0]["status"] == "PASS", "hybrid_check_missing")
    evidence = checks[0]["evidence"]
    ids = evidence["hybrid_chunk_ids"]
    _require(
        evidence.get("annotations_sha256") == advisory_digest(list(hits.values()))
        and type(evidence["hit_count"]) is int
        and evidence["hit_count"] == len(hits)
        and isinstance(ids, list)
        and ids
        and len(set(ids)) == len(ids)
        and ids == [row["chunk_id"] for row in evidence["ranking_trace"]]
        and all((scope["tenant_id"], cid) in hits for cid in ids),
        "transport_hits_mismatch",
    )


def measure(judgments, observations, approvals, transport=None):
    scope, k = judgments["scope"], judgments["k"]
    _require(scope == observations["scope"], "scope_mismatch")
    for key in ("tenant_id", "field_id", "crop", "region", "jurisdiction"):
        _require(
            isinstance(scope[key], str) and scope[key].strip() == scope[key] and scope[key],
            "explicit_field_scope_required",
        )
    _require(scope["tenant_id"] not in ("__global__", "__seed_quarantine__"), "reserved_tenant")
    _require(type(k) is int and k > 0, "positive_k_required")
    provenance = judgments.get("judgment_provenance")
    _require(isinstance(provenance, str) and provenance.strip(), "judgment_provenance_required")
    expected = _queries(judgments["queries"])
    captures = _queries(observations["queries"])
    _require(expected.keys() == captures.keys(), "query_set_mismatch")
    if transport is not None:
        _require(
            transport["status"] == "PASS_TRANSPORT" and transport["read_only"] is True,
            "transport_not_proven",
        )
        results = _queries(transport["transport"])
        _require(results.keys() == expected.keys(), "transport_query_mismatch")

    scores, held = [], Counter()
    queries_with_support_at_k = 0
    cited = linked = supported = eligible = uncited = 0
    for digest, capture in captures.items():
        review, advisor = expected[digest], capture["advisor"]
        _require(
            advisor["tenant_id"] == scope["tenant_id"]
            and advisor["field_id"] == scope["field_id"]
            and advisor["retrieval_crop"] == scope["crop"]
            and advisor["rag_available"] is True,
            "advisor_scope_or_retrieval_mismatch",
        )
        _require(
            advisor["answer_ar"].strip()
            and reviews.content_digest(advisor["answer_ar"]) == review["answer_sha256"],
            "answer_changed",
        )
        labels = {}
        for label in review["labels"]:
            key = _key(label, scope, label=True)
            _require(
                key not in labels
                and type(label["supports_answer"]) is bool
                and re.fullmatch(r"[a-f0-9]{64}", label["content_digest"])
                and label["source_revision"].strip(),
                "invalid_judgment",
            )
            labels[key] = label
        rows = capture["search"]["annotations"]
        citations = advisor["annotations"]["rag"]
        evidence = advisor["evidence_ids"]
        _require(all(isinstance(x, list) for x in (rows, citations, evidence)), "invalid_rows")
        hits, usable = {}, set()
        for row in rows:
            key = _key(row, scope)
            _require(key not in hits and key in labels, "duplicate_or_unjudged_hit")
            _require(
                row["content_digest"] == reviews.content_digest(row["text"])
                and all(
                    row[name] == labels[key][name] for name in ("source_revision", "content_digest")
                ),
                "judged_excerpt_changed",
            )
            hits[key] = row
            reason = _eligibility(row, scope, approvals)
            if reason:
                held[reason] += 1
            else:
                usable.add(key)
        eligible += len(usable)
        if transport is not None:
            _check_transport(results[digest], scope, hits)
        grades = {key: label["relevance"] for key, label in labels.items()}
        scores.append(metrics(list(hits), grades, k))
        uncited += not citations
        seen = set()
        top_k = set(list(hits)[:k])
        supported_at_k = False
        for row in citations:
            key = _key(row, scope)
            _require(key not in seen, "duplicate_citation")
            seen.add(key)
            cited += 1
            # A bare chunk ID in evidence_ids is ambiguous across owners.
            if (
                key in usable
                and key[1] in evidence
                and sum(cid == key[1] for _, cid in hits) == 1
                # Graph expansion may change ranking diagnostics. It must
                # never change the identity or provenance of a cited excerpt.
                and all(
                    row[name] == hits[key][name]
                    for name in (
                        "text",
                        "content_digest",
                        "source_revision",
                        "document_id",
                        "field_id",
                    )
                )
                and _eligibility(row, scope, approvals) is None
            ):
                linked += 1
                if grades[key] > 0 and labels[key]["supports_answer"]:
                    supported += 1
                    supported_at_k |= key in top_k
        queries_with_support_at_k += supported_at_k

    blockers = []
    if not approvals:
        blockers.append("reviewed_approvals_missing")
    if not eligible:
        blockers.append("no_approved_hit")
    if uncited:
        blockers.append("answers_without_citations")
    if queries_with_support_at_k != len(scores):
        blockers.append("query_without_supported_citation_at_k")
    if cited != supported:
        blockers.append("unsupported_citations")
    return {
        "status": "HOLD" if blockers else "MEASURED",
        "blockers": blockers,
        "query_count": len(scores),
        "k": k,
        "ranking_evidence_scope": "supplied_judgments_only",
        "ranking_corpus_coverage_verified": False,
        "ranking_macro": {key: fmean(s[key] for s in scores) for key in scores[0]},
        "queries_with_supported_citation_at_k": queries_with_support_at_k,
        "approved_hits": eligible,
        "held_hits": dict(held),
        "citations": cited,
        "linked_approved_citations": linked,
        "supported_citations": supported,
        "citation_precision": supported / cited if cited else None,
        "answers_without_citations": uncited,
        "transport_matched": transport is not None,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    for name in ("judgments", "observations", "transport"):
        parser.add_argument("--" + name, type=Path)
    args = parser.parse_args(argv)
    output = {
        "status": "HOLD",
        "evidence_scope": "offline_capture",
        "answers_certified": False,
        "read_only": True,
        "input_sha256": {},
    }
    try:

        def load(name, path):
            raw = path.read_bytes()
            output["input_sha256"][name] = hashlib.sha256(raw).hexdigest()
            return json.loads(raw, object_pairs_hook=_unique)

        approvals = reviews.index_approvals(load("approvals", reviews.MANIFEST_PATH))
        output["approval_records"] = len(approvals)
        if not (args.judgments and args.observations):
            output["blockers"] = (["reviewed_approvals_missing"] if not approvals else []) + [
                name + "_missing"
                for name in ("judgments", "observations")
                if not getattr(args, name)
            ]
        else:
            output.update(
                measure(
                    load("judgments", args.judgments),
                    load("observations", args.observations),
                    approvals,
                    load("transport", args.transport) if args.transport else None,
                )
            )
    except InvalidCapture as exc:
        output["blockers"] = [str(exc)]
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RecursionError,
        OverflowError,
    ):
        output["blockers"] = ["invalid_or_unreadable_input"]
    print(json.dumps(output, sort_keys=True))
    return 0 if output["status"] == "MEASURED" else 3


if __name__ == "__main__":
    raise SystemExit(main())
