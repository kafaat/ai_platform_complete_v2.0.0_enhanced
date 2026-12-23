"""Specialist authority and separation of duties (F180-N04, owner decision 2026-12-23, option 1).

Pure, stdlib only, so every service that approves something can call the same rules:

* a **specialty** (water quality, soil, irrigation, pesticides, energy) is an attribute of a user
  separate from the role. The role says how much a user may do; the specialty says in which
  professional field a sign-off of theirs counts. Roles stay as they are (owner, admin, expert,
  farmer, viewer at the identity service; owner, manager, agronomist, worker, viewer here).
* **separation of duties**: whoever recorded, recommended or built an item never approves it, and
  where two approvals are required the second approver differs from every earlier actor.

Where a specialty comes from is not decided here. The caller passes the specialties it read from
a trusted source (sahool-platform: ``api.routers.rbac.load_specialties``, server-side grants
keyed by the JWT ``sub``, migration v317). A client header or request body is never a source.
An unknown or unloaded set of specialties is refused, never treated as granted.

Errors are :class:`AuthorityRefused` (a ``PermissionError``) with a stable ``code``; HTTP layers
map them to 403 with ``{"error": code}``.
"""

from __future__ import annotations

from collections.abc import Iterable

# The vocabulary. Adding one is a policy change (ADR-0052) and a migration: v317's CHECK lists
# the same names, and tests_v9/test_specialty_authority.py fails when the two drift apart.
SPECIALTIES: frozenset[str] = frozenset(
    {"water_quality", "soil", "irrigation", "pesticides", "energy"}
)

# Which specialty a decision type needs before it may be approved. Matched on fragments of the
# decision type (``irrigation``, ``irrigation_plan``, ``irrigation_mpc`` -> irrigation). A type that
# matches nothing needs no specialty: role permission and the owner's separation of duties apply.
# Order matters: the first fragment that matches wins (``water_quality`` before ``irrigation``).
DECISION_TYPE_SPECIALTY: tuple[tuple[str, str], ...] = (
    ("water_quality", "water_quality"),
    ("pesticide", "pesticides"),
    ("spray", "pesticides"),
    ("chemical", "pesticides"),
    ("soil", "soil"),
    ("fertigation", "soil"),
    ("nutrient", "soil"),
    ("irrigation", "irrigation"),
    ("energy", "energy"),
)

SOD_APPROVER_UNKNOWN = "sod_approver_unknown"
SOD_RECORDER_UNKNOWN = "sod_recorder_unknown"
SOD_SELF_APPROVAL = "sod_self_approval_refused"
SOD_SAME_APPROVER = "sod_second_approver_must_differ"
SPECIALTY_UNKNOWN = "specialty_unknown"
SPECIALTY_NOT_LOADED = "specialty_not_loaded"
SPECIALTY_REQUIRED = "specialty_required"


class AuthorityRefused(PermissionError):
    """A refused approval or grant; ``code`` is stable and safe to return to the client."""

    def __init__(self, code: str, *, specialty: str | None = None):
        super().__init__(code)
        self.code = code
        self.specialty = specialty

    def detail(self) -> dict[str, str]:
        out = {"error": self.code}
        if self.specialty:
            out["specialty"] = self.specialty
        return out


def _identity(value: object) -> str:
    return str(value or "").strip().casefold()


def same_actor(first: object, second: object) -> bool:
    """True when both identities are present and name the same actor (trimmed, case-folded).

    An absent identity is never "the same": there is nothing to compare. decision-service's
    review uses this predicate (it keeps its own single-operator exception on top).
    """
    a, b = _identity(first), _identity(second)
    return bool(a) and a == b


def require_distinct_approver(
    recorded_by: object, approver: object, *, prior_approvers: Iterable[object] = ()
) -> None:
    """Refuse unless ``approver`` is known, ``recorded_by`` is known, and the approver is neither
    the person who recorded/recommended/built the item nor any earlier approver.

    Fail-closed both ways: an item whose recorder is unknown cannot prove its approval is
    independent, so it is refused (``sod_recorder_unknown``) rather than waved through.
    """
    if not _identity(approver):
        raise AuthorityRefused(SOD_APPROVER_UNKNOWN)
    if not _identity(recorded_by):
        raise AuthorityRefused(SOD_RECORDER_UNKNOWN)
    if same_actor(recorded_by, approver):
        raise AuthorityRefused(SOD_SELF_APPROVAL)
    for earlier in prior_approvers:
        if same_actor(earlier, approver):
            raise AuthorityRefused(SOD_SAME_APPROVER)


def normalize_specialty(specialty: object) -> str:
    """The vocabulary name of ``specialty``; an unknown name is an error, never a pass."""
    name = str(specialty or "").strip().lower()
    if name not in SPECIALTIES:
        raise AuthorityRefused(SPECIALTY_UNKNOWN, specialty=name or None)
    return name


def holds_specialty(held: Iterable[str] | None, specialty: object) -> bool:
    """Whether a trusted, loaded set ``held`` contains ``specialty``. ``None`` = not loaded."""
    if held is None:
        return False
    try:
        name = normalize_specialty(specialty)
    except AuthorityRefused:
        return False
    return name in {str(s).strip().lower() for s in held}


def require_specialty(held: Iterable[str] | None, specialty: object) -> None:
    """Refuse unless the trusted, loaded set ``held`` contains ``specialty``.

    ``held=None`` means the caller never read the grants: refused (``specialty_not_loaded``), so
    a code path that forgets the lookup cannot pass by accident.
    """
    name = normalize_specialty(specialty)
    if held is None:
        raise AuthorityRefused(SPECIALTY_NOT_LOADED, specialty=name)
    if not holds_specialty(held, name):
        raise AuthorityRefused(SPECIALTY_REQUIRED, specialty=name)


def specialty_for_decision_type(decision_type: object) -> str | None:
    """The specialty that approving a decision of ``decision_type`` needs, or None."""
    kind = str(decision_type or "").strip().lower()
    if not kind:
        return None
    for fragment, specialty in DECISION_TYPE_SPECIALTY:
        if fragment in kind:
            return specialty
    return None
