"""Fixed observations for the P4 and P5 test suites only."""

from datetime import UTC, datetime, timedelta


def verified_pair(tenant, field, metric="ec", before=5.0, after=4.0):
    start = datetime(2026, 12, 11, 12, tzinfo=UTC)
    hour = timedelta(hours=1)
    ids = ["sob_pre", "sob_post"]
    rows = [
        {
            "tenant_id": tenant,
            "field_id": field,
            "observation_id": oid,
            "zone_id": None,
            "property": metric,
            "value": value,
            "unit": "dS/m" if metric == "ec" else "mg/kg",
            "source_type": "laboratory",
            "source_id": f"report-{oid}",
            "procedure_id": "platform-lab-workflow.v1",
            "provenance": {"method_code": "saturated_paste" if metric == "ec" else "lab-a"},
            "quality_status": "accepted",
            "quality_flags": [],
            "depth_from_cm": 0.0,
            "depth_to_cm": 30.0,
            "observed_at": observed,
            "received_at": observed,
        }
        for oid, value, observed in zip(
            ids, [before, after], [start - hour, start + 2 * hour], strict=True
        )
    ]
    return (
        {"started_at": start, "completed_at": start + hour},
        {"observed_at": start + 3 * hour, "evidence_ids": ids},
        {"created_at": start + 4 * hour},
        rows,
    )
