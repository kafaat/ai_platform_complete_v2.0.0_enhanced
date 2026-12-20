"""Read-only operations on externally sourced, project-scoped evidence."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta


def _text(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value.isprintable()
        or not value.strip()
        or value != value.strip()
    ):
        raise ValueError("expected a nonblank identity or evidence reference")
    return value


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("timezone-aware timestamp required")
    return value.astimezone(UTC)


@dataclass(frozen=True)
class Scope:
    tenant: str
    project: str
    asset: str

    def __post_init__(self):
        for value in (self.tenant, self.project, self.asset):
            _text(value)


@dataclass(frozen=True)
class Outage:
    scope: Scope
    event_id: str
    failed_at: datetime
    restored_at: datetime | None


def reliability(
    scope: Scope, start: datetime, end: datetime, outages: list[Outage], *, complete: bool
) -> dict:
    """Continuous duty, [start,end), complete failure downtime including carry-in.

    MTBF estimates operating hours per observed failure. MTTR measures full
    restoration times for failures starting inside the window and is withheld
    for an unfinished cohort. None as restoration means confirmed still down.
    Incomplete source histories cannot be reported as perfect availability.
    """
    start, end = _utc(start), _utc(end)
    if start >= end or not isinstance(scope, Scope) or type(complete) is not bool:
        raise ValueError("invalid scope, observation window or completeness flag")
    intervals = []
    ids = set()
    for event in outages:
        if event.scope != scope or _text(event.event_id) in ids:
            raise ValueError("foreign or duplicate event")
        ids.add(event.event_id)
        failed = _utc(event.failed_at)
        restored = None if event.restored_at is None else _utc(event.restored_at)
        if restored is not None and restored <= failed:
            raise ValueError("nonpositive downtime")
        if failed < end and (restored is None or restored > start):
            intervals.append((failed, restored))
    duration = end - start
    down = timedelta()
    repairs = []
    failures = 0
    prior_end = start
    for failed, restored in sorted(intervals, key=lambda x: x[0]):
        left, right = max(start, failed), min(end, restored or end)
        if left < prior_end:
            raise ValueError("overlapping outage records for one asset")
        prior_end = right
        down += right - left
        if failed >= start:
            failures += 1
            if restored is not None and restored <= end:
                repairs.append((restored - failed).total_seconds())
    uptime = duration - down
    return {
        "scope": scope,
        "start": start,
        "end": end,
        "status": "observed" if complete else "incomplete_history",
        "observed_failures": failures,
        "completed_repairs": len(repairs),
        "availability": uptime / duration if complete else None,
        "mtbf_h": uptime.total_seconds() / 3600 / failures if complete and failures else None,
        "mttr_h": sum(repairs) / 3600 / failures
        if complete and failures and len(repairs) == failures
        else None,
    }


@dataclass(frozen=True)
class EngineeringException:
    """Historical exception record retrieved by an authorized owner adapter."""

    scope: Scope
    standard_revision: str
    design_revision: str
    decision_id: str
    approver: str
    reason: str
    valid_from: datetime
    valid_until: datetime
    revoked_at: datetime | None = None

    def assess(
        self, scope: Scope, standard_revision: str, design_revision: str, at: datetime
    ) -> dict:
        for item in (
            self.standard_revision,
            self.design_revision,
            self.decision_id,
            self.approver,
            self.reason,
        ):
            _text(item)
        start, end, now = _utc(self.valid_from), _utc(self.valid_until), _utc(at)
        if not isinstance(scope, Scope) or start >= end:
            raise ValueError("invalid scope or validity")
        revoked = self.revoked_at is not None and _utc(self.revoked_at) <= now
        result = {"status": "outside_scope", "compliant": False}
        if (scope, standard_revision, design_revision) != (
            self.scope,
            self.standard_revision,
            self.design_revision,
        ):
            return result
        if revoked:
            result["status"] = "revoked"
        elif not start <= now < end:
            result["status"] = "not_effective"
        else:
            result.update(
                status="exception_only",
                decision_id=self.decision_id,
                approver=self.approver,
                reason=self.reason,
                valid_until=end,
            )
        return result
