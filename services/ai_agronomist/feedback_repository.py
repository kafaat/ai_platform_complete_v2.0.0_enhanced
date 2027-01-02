"""Recommendation feedback persistence boundary."""

from __future__ import annotations

import json
import math
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True)
class FeedbackRecord:
    feedback_id: str
    recommendation_id: str
    tenant_id: str
    field_id: str
    accepted: bool | None = None
    actual_yield: float | None = None
    predicted_yield: float | None = None
    actual_cost: float | None = None
    standard_cost: float | None = None
    actual_water: float | None = None
    standard_water: float | None = None
    created_at: str = field(default_factory=utc_now)


class _FeedbackMetrics:
    def list(
        self, tenant_id: str | None = None, field_id: str | None = None
    ) -> list[FeedbackRecord]:
        raise NotImplementedError

    def metrics(self, tenant_id: str | None = None) -> dict[str, Any]:
        rows = self.list(tenant_id=tenant_id)
        accepted_known = [r for r in rows if r.accepted is not None]
        acceptance_rate = (
            None
            if not accepted_known
            else sum(1 for r in accepted_known if r.accepted) / len(accepted_known)
        )
        yield_pairs = [
            (r.predicted_yield, r.actual_yield)
            for r in rows
            if r.predicted_yield is not None and r.actual_yield is not None
        ]
        rmse = None
        if yield_pairs:
            rmse = math.sqrt(sum((a - p) ** 2 for p, a in yield_pairs) / len(yield_pairs))
        return {
            "count": len(rows),
            "acceptance_rate": acceptance_rate,
            "yield_rmse": rmse,
        }


class InMemoryFeedbackRepository(_FeedbackMetrics):
    def __init__(self) -> None:
        self._rows: list[FeedbackRecord] = []

    def add(self, record: FeedbackRecord) -> FeedbackRecord:
        self._rows.append(record)
        return record

    def list(
        self, tenant_id: str | None = None, field_id: str | None = None
    ) -> list[FeedbackRecord]:
        rows = self._rows
        if tenant_id is not None:
            rows = [r for r in rows if r.tenant_id == tenant_id]
        if field_id is not None:
            rows = [r for r in rows if r.field_id == field_id]
        return rows


def new_feedback_id() -> str:
    return f"feedback-{uuid4()}"


class FeedbackRepository(_FeedbackMetrics):
    """Single-node advisor journal on the operator's persistent data volume.

    Each instance is tenant scoped. Existing IDs are immutable even across
    processes, and metrics never default to aggregating all tenants.
    """

    def __init__(self, tenant_id: str, *, path: Path | None = None) -> None:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant required")
        self.tenant_id = tenant_id
        self.path = Path(path or os.environ.get("SAHOOL_ADVISOR_FEEDBACK_DB", ""))
        if not self.path.is_absolute():
            raise ValueError("provide an absolute path on persistent storage")
        # Do not silently downgrade a failed disk write to process memory.
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS advisor_feedback (
                tenant_id TEXT NOT NULL, feedback_id TEXT NOT NULL,
                field_id TEXT NOT NULL, body TEXT NOT NULL,
                PRIMARY KEY (tenant_id, feedback_id))""")

    def add(self, record: FeedbackRecord) -> FeedbackRecord:
        if record.tenant_id != self.tenant_id or not all(
            isinstance(k, str) and k.strip()
            for k in (record.feedback_id, record.recommendation_id, record.field_id)
        ):
            raise ValueError("feedback identity mismatch")
        if record.accepted is not None and type(record.accepted) is not bool:
            raise ValueError("invalid acceptance")
        for value in (
            record.actual_yield,
            record.predicted_yield,
            record.actual_cost,
            record.standard_cost,
            record.actual_water,
            record.standard_water,
        ):
            if value is not None and (
                type(value) not in (int, float) or not math.isfinite(value) or value < 0
            ):
                raise ValueError("invalid feedback measurement")
        body = json.dumps(asdict(record), sort_keys=True, allow_nan=False)
        key = self.tenant_id, record.feedback_id
        with closing(sqlite3.connect(self.path)) as db, db:
            cursor = db.execute(
                """INSERT INTO advisor_feedback VALUES (?,?,?,?)
                   ON CONFLICT(tenant_id,feedback_id) DO NOTHING""",
                (*key, record.field_id, body),
            )
            if cursor.rowcount == 0:
                (stored,) = db.execute(
                    "SELECT body FROM advisor_feedback WHERE tenant_id=? AND feedback_id=?", key
                ).fetchone()
                if stored != body:
                    raise ValueError("feedback id already bound")
        return record

    def list(
        self, tenant_id: str | None = None, field_id: str | None = None
    ) -> list[FeedbackRecord]:
        if tenant_id is not None and tenant_id != self.tenant_id:
            raise ValueError("tenant mismatch")
        with closing(sqlite3.connect(self.path)) as db:
            return [
                FeedbackRecord(**json.loads(row[0]))
                for row in db.execute(
                    """SELECT body FROM advisor_feedback WHERE tenant_id=?
                   AND (? IS NULL OR field_id=?) ORDER BY rowid""",
                    (self.tenant_id, field_id, field_id),
                )
            ]
