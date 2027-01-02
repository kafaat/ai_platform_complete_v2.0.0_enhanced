"""Per-process Prometheus measurements with fixed labels and no answer contents."""

from collections import Counter, defaultdict
from threading import Lock
from typing import Any

ADVISORY_ENDPOINTS = {
    "/v1/query": "query",
    "/v1/chat": "chat",
    "/v1/explain": "explain",
    "/v1/recommend": "recommend_evidence_only",
}
_BUCKETS = (0.25, 1, 3, 10, 30, 60, 120)
_PREFIX = "sahool_ai_agronomist_"
_GENERATION_STATES = frozenset(
    {
        "not_attempted",
        "blocked_by_policy",
        "insufficient_dated_evidence",
        "answered_by_measurement",
        "measurement_receipt_unconfirmed",
        "request_deadline_exceeded",
        "attempted_failed",
        "suppressed_unvalidated_output",
        "suppressed_ungrounded",
        "validated_structured_facts",
    }
)
_AUDIT_STATES = frozenset({"recorded", "not_persisted", "unconfirmed", "failed", "skipped"})


def _status(value: Any, allowed: frozenset[str]) -> str:
    return value if isinstance(value, str) and value in allowed else "unknown"


class AdvisorMetrics:
    def __init__(self) -> None:
        self._lock = Lock()
        self._requests: Counter[tuple[str, str]] = Counter()
        self._duration: Counter[tuple[str, float]] = Counter()
        self._sums: dict[str, float] = defaultdict(float)
        self._outcomes: Counter[tuple[str, str, str]] = Counter()

    def observe_request(self, endpoint: str, code: int, elapsed: float) -> None:
        with self._lock:
            self._requests[endpoint, f"{code // 100}xx"] += 1
            self._sums[endpoint] += elapsed
            for bound in (*_BUCKETS, float("inf")):
                self._duration[endpoint, bound] += int(elapsed <= bound)

    def observe_evaluation(self, endpoint: str, result: dict[str, Any]) -> None:
        rag = result.get("rag_available")
        audit = result.get("audit_event")
        with self._lock:
            self._outcomes[
                endpoint,
                "rag",
                "available" if rag is True else "unavailable" if rag is False else "unknown",
            ] += 1
            self._outcomes[
                endpoint, "generation", _status(result.get("generation_status"), _GENERATION_STATES)
            ] += 1
            self._outcomes[
                endpoint,
                "owner_audit",
                _status(audit.get("status") if isinstance(audit, dict) else None, _AUDIT_STATES),
            ] += 1
            if result.get("tool_audit_unconfirmed") is True:
                self._outcomes[endpoint, "tool_audit", "unconfirmed"] += 1
            if result.get("pending_approvals"):
                self._outcomes[endpoint, "approval", "pending"] += 1

    def render(self) -> list[str]:
        requests = _PREFIX + "requests_total"
        duration = _PREFIX + "request_duration_seconds"
        outcomes = _PREFIX + "evaluation_outcomes_total"
        with self._lock:
            lines = [
                f"# HELP {requests} Advisor HTTP requests including replay and rejection",
                f"# TYPE {requests} counter",
            ]
            lines.extend(
                f'{requests}{{endpoint="{endpoint}",status_class="{status}"}} {value}'
                for (endpoint, status), value in sorted(self._requests.items())
            )
            lines.extend(
                [
                    f"# HELP {duration} Advisor HTTP request duration including replay and rejection",
                    f"# TYPE {duration} histogram",
                ]
            )
            for endpoint, total in sorted(self._sums.items()):
                for bound in _BUCKETS:
                    lines.append(
                        f'{duration}_bucket{{endpoint="{endpoint}",le="{bound}"}} {self._duration[endpoint, bound]}'
                    )
                count = self._duration[endpoint, float("inf")]
                lines.extend(
                    [
                        f'{duration}_bucket{{endpoint="{endpoint}",le="+Inf"}} {count}',
                        f'{duration}_count{{endpoint="{endpoint}"}} {count}',
                        f'{duration}_sum{{endpoint="{endpoint}"}} {total}',
                    ]
                )
            lines.extend(
                [
                    f"# HELP {outcomes} Outcomes of fresh advisor evaluations by stage",
                    f"# TYPE {outcomes} counter",
                ]
            )
            lines.extend(
                f'{outcomes}{{endpoint="{endpoint}",stage="{stage}",outcome="{outcome}"}} {value}'
                for (endpoint, stage, outcome), value in sorted(self._outcomes.items())
            )
            return lines
