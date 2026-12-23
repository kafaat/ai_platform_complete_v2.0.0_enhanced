"""Field task status rules, one copy for every writer of ``field_tasks`` (DATA-01).

The platform's task routes and field-management-service (the table's owner) apply the same
transition table; the owner's ``UPDATE`` is conditioned on it, so PostgreSQL decides it under the
row lock. Moved here from ``services/sahool-platform/api/api_models.py`` unchanged.

The same status is always allowed (an honest replay). Completing straight from pending is allowed
(the mobile app sends it); reopening a completed task clears ``completed_at``; a completed task is
not cancelled and a cancelled one is not completed (it goes back to pending first).
"""

from __future__ import annotations

TASK_STATUSES = frozenset({"pending", "in_progress", "completed", "cancelled"})

TASK_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"in_progress", "completed", "cancelled"}),
    "in_progress": frozenset({"pending", "completed", "cancelled"}),
    "completed": frozenset({"pending", "in_progress"}),
    "cancelled": frozenset({"pending"}),
}


def task_transition_allowed(current: str | None, target: str) -> bool:
    """Whether ``current`` may move to ``target``; an empty status (old rows) counts as pending."""
    current = current or "pending"
    return current == target or target in TASK_TRANSITIONS.get(current, frozenset())


def task_allowed_sources(target: str) -> list[str]:
    """The statuses ``target`` may be reached from (for the atomic ``UPDATE`` condition)."""
    return sorted(s for s in TASK_TRANSITIONS if task_transition_allowed(s, target))
