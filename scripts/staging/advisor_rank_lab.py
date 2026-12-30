"""Synthetic bilingual ranking benchmark. Never a source review or promotion receipt."""

from __future__ import annotations

from statistics import fmean
from uuid import uuid4

from scripts.runtime.advisor_retrieval_quality import metrics
from shared.ai.seed_claims import partition_generation_references
from shared.ai.structured_advisory import digest

# Each topic has exactly one relevant record. No agronomic claims or dosing guidance.
TOPICS = (
    (
        "سجل رطوبة التربة والمجس الأرضي. Soil moisture sensor log.",
        "أين سجل رطوبة التربة؟",
        "Where is the soil moisture sensor log?",
    ),
    (
        "بيان ملوحة مياه الري والتوصيل الكهربائي. Irrigation water salinity report.",
        "كيف أجد بيان ملوحة مياه الري؟",
        "Find the irrigation water salinity report.",
    ),
    (
        "دفتر حصاد القمح ووزن الحبوب. Wheat grain harvest weight ledger.",
        "أين دفتر وزن الحبوب عند حصاد القمح؟",
        "Where are wheat grain harvest weights?",
    ),
    (
        "شهادة معايرة عداد التدفق. Flow meter calibration certificate.",
        "ما مرجع شهادة معايرة عداد التدفق؟",
        "Find the flow meter calibration certificate.",
    ),
    (
        "ملف محطة الطقس وهطول الأمطار. Weather station rainfall archive.",
        "أين أرشيف هطول الأمطار في محطة الطقس؟",
        "Find the weather station rainfall archive.",
    ),
    (
        "خريطة حدود الحقل والمساحة. Field boundary map and area.",
        "كيف أجد خريطة حدود الحقل؟",
        "Find the field boundary map.",
    ),
)


def corpus(chunk, tenant, other, field):
    docs = []
    for i, (text, *_) in enumerate(TOPICS):
        # Unique document and URI as in the uploader. The field filter remains common.
        row = chunk(tenant, f"{field}-{i}", text)
        row["metadata"]["field_id"] = field
        docs.append(row)
    docs += [
        chunk(tenant, str(uuid4()), TOPICS[0][0]),
        chunk(other, field, TOPICS[0][0]),
    ]
    return docs


def evaluate(documents, tenant, field, lookup, profile):
    """Grade the service response in returned order. Never relabel an unexpected hit."""
    relevant = documents[: len(TOPICS)]
    texts = {row["chunk_id"]: row["text"] for row in relevant}
    if len(texts) != len(TOPICS):
        raise ValueError("ranking_fixture_collision")
    scope = {"tenant_id": tenant, "field_id": field, "region": "lab", "crop": "wheat"}
    scores = {}
    held_count = 0
    for index, lang in enumerate(("ar", "en"), 1):
        rows = []
        for topic, expected in zip(TOPICS, relevant, strict=True):
            resp = lookup({**scope, "query": topic[index], "final_k": 3})
            if resp.get("profile_sha256") != profile:
                raise ValueError("ranking_profile_changed")
            hits = resp["annotations"]
            if not 0 <= len(hits) <= 3 or any(
                row.get("tenant_id") != tenant
                or row.get("field_id") != field
                or row["chunk_id"] not in texts
                or row.get("text") != texts[row["chunk_id"]]
                for row in hits
            ):
                raise ValueError("ranking_scope_or_content_changed")
            allowed, held = partition_generation_references(
                hits, crop="wheat", region="lab", jurisdiction="lab"
            )
            if allowed or len(held) != len(hits) or any("text" in item for item in held):
                raise ValueError("benchmark_content_promoted")
            held_count += len(held)
            labels = {key: 3 if key == expected["chunk_id"] else 0 for key in texts}
            ids = [row["chunk_id"] for row in hits]
            rows.append(
                {**metrics(ids, labels, 3), "hit_at_1": int(ids[:1] == [expected["chunk_id"]])}
            )
        scores[lang] = {k: round(fmean(row[k] for row in rows), 6) for k in rows[0]}
    negative = [{"field_id": str(uuid4())}, {"crop": "barley"}, {"region": "other"}]
    for mismatch in negative:
        resp = lookup({**scope, **mismatch, "query": TOPICS[0][1], "final_k": 3})
        if resp.get("profile_sha256") != profile or resp["annotations"] != []:
            raise ValueError("negative_scope_match")
    return {
        "scope": "synthetic_bilingual_relevance",
        "topics": len(TOPICS),
        "queries": 2 * len(TOPICS),
        "scope_negatives_passed": len(negative),
        "retrieved_held": held_count,
        "relevant_per_query": 1,
        "k": 3,
        "macro_by_language": scores,
        "fixture_sha256": digest(TOPICS),
        "all_queries_hit_at_3": all(row["recall_at_k"] == 1 for row in scores.values()),
        "expert_reviewed": False,
        "production_qualified": False,
    }
