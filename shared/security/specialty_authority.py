"""Specialist authority and separation of duties (F180-N04, owner decision 2026-12-23, option 1).

Pure, stdlib only, so every service that approves something can call the same rules:

* a **specialty** (water quality, soil, irrigation, pesticides, energy, the quality of
  geospatial data, and the lab's review of it) is an attribute of a user separate from the role. The role says how much a user may do; the specialty says in which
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

# The vocabulary. Adding one is a policy change (ADR-0052) and a migration: the CHECK of v317, as
# v336 last wrote it, lists the same names, and test_specialty_authority.py fails when they drift
# apart. The two geospatial names (ADR-0061) approve no decision: raster-service's own table asks for
# ``geospatial_quality`` before it records an inspection of a drone image, and for
# ``geospatial_lab_review`` before it records the lab's review of one.
SPECIALTIES: frozenset[str] = frozenset(
    {
        "water_quality",
        "soil",
        "irrigation",
        "pesticides",
        "energy",
        "geospatial_quality",
        "geospatial_lab_review",
    }
)

# Which specialty approving a decision needs (ADR-0052, amended after the carrier review).
#
# 1. An EXPLICIT map of every decision type the repository records today (measured 2026-12-23 in
#    decision-service and sahool-platform producers). ``None`` = no specialty: role permission and
#    separation of duties only.
DECISION_TYPE_SPECIALTY: dict[str, str | None] = {
    "irrigation": "irrigation",
    "irrigation_plan": "irrigation",
    "irrigation_mpc": "irrigation",
    "irrigation_deficit": "irrigation",
    "soil_execution": "soil",
    # Interpretation/referral/forecast candidates: no physical or chemical operation is approved.
    "crop_decision_candidate": None,
    "crop_twin": None,
    "remote_sensing_diagnosis_referral": None,
    "weather_operation_plan": None,
}
# 2. GENERIC types say nothing about the operation; the candidate's declared operation decides
#    (``decision_value`` keys below, resolved like a type). None declared: no specialty.
GENERIC_DECISION_TYPES: frozenset[str] = frozenset({"recommendation", "other"})
DECLARED_OPERATION_KEYS: tuple[str, ...] = ("operation_type", "action_type", "category")
# 3. FAMILIES for types to come, matched on the START of the type (never a substring), so a new
#    producer of e.g. ``fungicide_application`` is governed before anyone edits the map.
DECISION_TYPE_FAMILIES: tuple[tuple[str, str], ...] = (
    ("irrigation", "irrigation"),
    ("water_quality", "water_quality"),
    ("pesticide", "pesticides"),
    ("herbicide", "pesticides"),
    ("fungicide", "pesticides"),
    ("insecticide", "pesticides"),
    ("spray", "pesticides"),
    ("crop_protection", "pesticides"),
    ("soil", "soil"),
    ("fertiliz", "soil"),
    ("fertilis", "soil"),
    ("fertigation", "soil"),
    ("fertility", "soil"),
    ("nutrient", "soil"),
    ("energy", "energy"),
    ("pump_energy", "energy"),
)
# 4. Anything else is UNKNOWN and is refused while specialist approval is enforced
#    (``specialty_policy_unknown_decision_type``): a new decision type is approved only after it
#    is placed in this policy, never by default without a specialty.

SPECIALTY_FLAG = "SAHOOL_SPECIALTY_ENFORCE"
_SPECIALTY_ON = frozenset({"1", "true", "on", "yes"})

SOD_APPROVER_UNKNOWN = "sod_approver_unknown"
SOD_RECORDER_UNKNOWN = "sod_recorder_unknown"
SOD_SELF_APPROVAL = "sod_self_approval_refused"
SOD_SAME_APPROVER = "sod_second_approver_must_differ"
SPECIALTY_UNKNOWN = "specialty_unknown"
SPECIALTY_NOT_LOADED = "specialty_not_loaded"
SPECIALTY_REQUIRED = "specialty_required"
SPECIALTY_POLICY_UNKNOWN_TYPE = "specialty_policy_unknown_decision_type"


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
    ``approver`` and ``prior_approvers`` may be ids, ``UserSchema`` or the signed approver identity
    (anything with ``user_id``; see :func:`approver_id`).
    """
    approver = approver_id(approver)
    if not _identity(approver):
        raise AuthorityRefused(SOD_APPROVER_UNKNOWN)
    if not _identity(recorded_by):
        raise AuthorityRefused(SOD_RECORDER_UNKNOWN)
    if same_actor(recorded_by, approver):
        raise AuthorityRefused(SOD_SELF_APPROVAL)
    for earlier in prior_approvers:
        if same_actor(approver_id(earlier), approver):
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


def specialty_enforcement_requested() -> bool:
    """SAHOOL_SPECIALTY_ENFORCE (default off), read per call, by every service that approves."""
    import os

    return os.getenv(SPECIALTY_FLAG, "").strip().lower() in _SPECIALTY_ON


def approver_id(identity: object) -> str:
    """The approver's user id from a plain id, a ``UserSchema``, or a verified identity.

    The carrier's signed approver identity (``verified_approver(request)``, #2016) is accepted as
    an object or mapping carrying ``user_id``; this is its hook point, no second identity path."""
    if isinstance(identity, dict):
        return str(identity.get("user_id") or "").strip()
    value = getattr(identity, "user_id", identity)
    return str(value or "").strip()


def resolve_operation(kind: str) -> tuple[bool, str | None]:
    """Whether the policy knows this operation, and the specialty it belongs to, if any."""
    if kind in DECISION_TYPE_SPECIALTY:
        return True, DECISION_TYPE_SPECIALTY[kind]
    for prefix, specialty in DECISION_TYPE_FAMILIES:
        if kind.startswith(prefix):
            return True, specialty
    return False, None


def specialty_for_decision(decision_type: object, decision_value: object = None) -> str | None:
    """The specialty that approving this decision needs, or None.

    Raises ``AuthorityRefused(specialty_policy_unknown_decision_type)`` for a type outside the
    policy (fail-closed: unknown never means "no specialty")."""
    kind = str(decision_type or "").strip().lower()
    if kind in GENERIC_DECISION_TYPES:
        value = decision_value if isinstance(decision_value, dict) else {}
        for key in DECLARED_OPERATION_KEYS:
            declared = str(value.get(key) or "").strip().lower()
            if declared:
                known, specialty = resolve_operation(declared)
                if known:
                    return specialty
        return None
    known, specialty = resolve_operation(kind)
    if not known:
        raise AuthorityRefused(SPECIALTY_POLICY_UNKNOWN_TYPE)
    return specialty


def specialist_approval_problem(decision: dict, approver: object) -> AuthorityRefused | None:
    """Separation of duties for a specialist decision, as every approving service applies it.

    ``decision`` is the candidate as its owner stores it (``decision_type``, ``decision_value``,
    ``created_by``). Unknown type: refused. A type that needs a specialty: the approver must not be
    the creator and the creator must be known (no single-operator exception). Whether the approver
    HOLDS the specialty is checked where the grants are readable (sahool-platform)."""
    try:
        required = specialty_for_decision(
            decision.get("decision_type"), decision.get("decision_value")
        )
        if required is not None:
            try:
                require_distinct_approver(decision.get("created_by"), approver_id(approver))
            except AuthorityRefused as refused:
                refused.specialty = required
                raise
    except AuthorityRefused as refused:
        return refused
    return None
