"""Review an explicit cohort of stored field stress outcomes before adapting RAW."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, Field

from api.calibration import normalize_region
from api.evidence_registry import evidence_from_persisted_outcomes

EvidenceRef = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]


class EvidenceReviewRequest(BaseModel):
    observation_refs: dict[str, EvidenceRef] = Field(min_length=1, max_length=250)
    independent_observations_confirmed: bool
    valid_until: datetime


def evidence_digest(value) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _json_value(value):
    return json.loads(value) if isinstance(value, str) else value


async def read_stress_cohort(conn, tenant, region, refs):
    records = await conn.fetch(
        """SELECT o.outcome_id, o.decision_id, o.field_id, o.planned, o.actual, o.created_at, f.gov
           FROM outcome_record o
           JOIN fields f ON f.field_id=o.field_id AND f.tenant_id=o.tenant_id
           WHERE o.tenant_id=$1::uuid AND o.region=$2 AND o.outcome_id=ANY($3::varchar[])
           ORDER BY o.outcome_id FOR SHARE OF o""",
        tenant,
        region,
        sorted(refs),
    )
    if len(records) != len(refs):
        raise HTTPException(409, detail="review_outcomes_missing_or_out_of_scope")
    samples = []
    cohort = []
    decisions = set()
    fields = set()
    for row in records:
        if normalize_region(row["gov"])[0] != region:
            raise HTTPException(409, detail="review_field_region_mismatch")
        predicted = _json_value(row["planned"]).get("predicted_stress_days")
        observed = _json_value(row["actual"]).get("observed_stress_days")
        if type(predicted) is not int or type(observed) is not int or min(predicted, observed) < 0:
            raise HTTPException(422, detail="review_requires_paired_stress_days")
        if not row["decision_id"] or row["decision_id"] in decisions:
            raise HTTPException(422, detail="review_requires_distinct_decisions")
        decisions.add(row["decision_id"])
        fields.add(row["field_id"])
        stamp = row["created_at"].isoformat()
        cohort.append(
            {
                "outcome": row["outcome_id"],
                "decision": row["decision_id"],
                "field": row["field_id"],
                "predicted": predicted,
                "observed": observed,
                "created_at": stamp,
                "observation_ref": refs[row["outcome_id"]],
            }
        )
        samples.append(
            {
                "field_id": row["field_id"],
                "tenant_id": tenant,
                "created_at": stamp,
                "metrics": {
                    "n_evaluated": 1,
                    "n_success": int(observed <= predicted),
                    "success_flags": [],
                },
            }
        )
    evidence = evidence_from_persisted_outcomes(region, samples, reviewed=True)
    if len(fields) < 2 or evidence["evidence_level"] != "field_verified":
        raise HTTPException(422, detail="review_requires_complete_multifield_cohort")
    delta = sum(row["observed"] - row["predicted"] for row in cohort) / len(cohort)
    return evidence, delta, evidence_digest(cohort)


async def save_stress_review(conn, tenant, region, actor, req, baseline):
    refs = {key: ref.strip() for key, ref in req.observation_refs.items()}
    if (
        not req.independent_observations_confirmed
        or len(set(refs.values())) != len(refs)
        or req.valid_until.utcoffset() is None
        or req.valid_until <= datetime.now(UTC)
    ):
        raise HTTPException(422, detail="review_requires_independent_references_and_expiry")
    ev, delta, digest = await read_stress_cohort(conn, tenant, region, refs)
    review = {
        "observation_refs": refs,
        "cohort_digest": digest,
        "baseline_digest": evidence_digest(baseline),
        "valid_until": req.valid_until.isoformat(),
    }
    review_id = await conn.fetchval(
        """INSERT INTO calibration_audit (tenant_id, region, action, new_values, actor)
           VALUES ($1::uuid,$2,'stress_cohort_reviewed',$3::jsonb,$4)
           RETURNING audit_id""",
        tenant,
        region,
        json.dumps(review),
        actor,
    )
    return {
        "review_id": str(review_id),
        "cohort_digest": digest,
        "mean_stress_delta": delta,
        "evidence": ev,
    }


async def resolve_stress_review(conn, tenant, region, review_id: UUID, baseline):
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"calibration-stress-review:{tenant}:{region}",
    )
    row = await conn.fetchrow(
        """SELECT new_values, actor FROM calibration_audit
           WHERE tenant_id=$1::uuid AND region=$2 AND audit_id=$3
             AND action='stress_cohort_reviewed'""",
        tenant,
        region,
        review_id,
    )
    if row is None:
        raise HTTPException(404, detail="stress_cohort_review_not_found")
    review = _json_value(row["new_values"])
    if datetime.fromisoformat(review["valid_until"]) <= datetime.now(UTC):
        raise HTTPException(409, detail="stress_cohort_review_expired")
    if review["baseline_digest"] != evidence_digest(baseline):
        raise HTTPException(409, detail="stress_cohort_baseline_changed")
    consumed = await conn.fetchval(
        """SELECT EXISTS (SELECT 1 FROM calibration_audit
           WHERE tenant_id=$1::uuid AND region=$2 AND action='stress_cohort_consumed'
           AND (new_values->>'review_id'=$3 OR (new_values->'outcome_ids') ?| $4::text[]))""",
        tenant,
        region,
        str(review_id),
        sorted(review["observation_refs"]),
    )
    if consumed:
        raise HTTPException(409, detail="stress_cohort_review_consumed")
    ev, delta, digest = await read_stress_cohort(conn, tenant, region, review["observation_refs"])
    if digest != review["cohort_digest"]:
        raise HTTPException(409, detail="stress_cohort_changed")
    return (
        ev,
        delta,
        {
            "reviewed": True,
            "review_id": str(review_id),
            "cohort_digest": digest,
            "reviewed_by": row["actor"],
            "valid_until": review["valid_until"],
            "outcome_ids": sorted(review["observation_refs"]),
        },
    )


async def consume_stress_review(conn, tenant, region, actor, gate, decision_id, accepted):
    await conn.execute(
        """INSERT INTO calibration_audit (tenant_id, region, action, new_values, actor)
           VALUES ($1::uuid,$2,'stress_cohort_consumed',$3::jsonb,$4)""",
        tenant,
        region,
        json.dumps(
            {**gate, "decision_id": decision_id, "override_digest": evidence_digest(accepted)}
        ),
        actor,
    )
