"""Tenant AI Policy Envelope — consumer enforcement (v52).

``ai_agronomist`` is a **policy consumer**, not the policy authority. The platform
authors a trusted policy envelope (``core/ai_policy_envelope.py``) and stamps it into
the AI context pack under ``ai_policy_envelope``. This service enforces that envelope
and **never opens the database for tenant policy**.

Fail-closed contract:
  • A request whose pack carries no valid envelope is *refused* — a structured decision,
    never a raw exception (``enforce_request``).
  • When the envelope carries ``ai_generation_allowed``, generation by *any* provider,
    local included, requires it to be exactly ``True`` (decision reason
    ``ai_generation_not_allowed``). An envelope minted before that key existed is judged
    as before: the platform deploys from its own branch, so this service can run ahead of
    it, and refusing every legacy envelope would switch AI off for all tenants until the
    platform ships. Such envelopes still carry the opt-out for external providers, which
    the platform folds into ``external_llm_allowed``.
  • ``local_only`` blocks any external-LLM/provider call
    (decision reason ``local_only_blocks_external_provider``).
  • ``redacted_external`` permits an external call *only after redaction*.
  • ``full_external`` is permitted only when the envelope explicitly says
    ``external_llm_allowed=True``.
  • Tool execution must additionally pass the envelope's ``allowed_tools`` allow-list —
    this *composes* with (does not replace) capability/risk/approval governance.

Unit-testable with plain dicts (no DB, no providers, no network).
"""

from __future__ import annotations

from typing import Any

from shared.ai.provider_contract import PROVIDER_ALIASES

ENVELOPE_KEY = "ai_policy_envelope"
ENVELOPE_VERSION = "v52"

POLICY_MODE_LOCAL_ONLY = "local_only"
POLICY_MODE_REDACTED_EXTERNAL = "redacted_external"
POLICY_MODE_FULL_EXTERNAL = "full_external"
POLICY_MODES: frozenset[str] = frozenset(
    (POLICY_MODE_LOCAL_ONLY, POLICY_MODE_REDACTED_EXTERNAL, POLICY_MODE_FULL_EXTERNAL)
)

# Decision verbs surfaced to the harness/transparency layer.
DECISION_ALLOWED = "allowed"
DECISION_BLOCKED = "blocked"

# Reason codes (stable strings — asserted by tests and shown in audit/transparency).
REASON_ENVELOPE_MISSING = "policy_envelope_missing"
REASON_ENVELOPE_MALFORMED = "policy_envelope_malformed"
REASON_INVALID_POLICY_MODE = "policy_envelope_invalid_mode"
REASON_LOCAL_PROVIDER = "local_provider_no_external_gate"
REASON_LOCAL_ONLY_BLOCKS_EXTERNAL = "local_only_blocks_external_provider"
REASON_EXTERNAL_LLM_NOT_ALLOWED = "external_llm_not_allowed"
REASON_REDACTED_REQUIRES_REDACTION = "redacted_external_requires_redaction"
REASON_FULL_EXTERNAL_ALLOWED = "full_external_allowed"
REASON_TOOL_NOT_ALLOWED = "tool_not_in_allowed_tools"
REASON_AI_GENERATION_NOT_ALLOWED = "ai_generation_not_allowed"
REASON_PROVIDER_NOT_ALLOWED = "provider_not_in_tenant_allowlist"
REASON_MODEL_NOT_ALLOWED = "model_not_in_tenant_allowlist"
REASON_REDACTION_UNSUPPORTED = "redaction_profile_unsupported"

_REQUIRED_KEYS = ("policy_mode", "allowed_tools", "external_llm_allowed", "version")


def extract_envelope(pack: Any) -> dict[str, Any] | None:
    """Return the envelope embedded in an AI context pack, or ``None`` if absent."""
    if not isinstance(pack, dict):
        return None
    env = pack.get(ENVELOPE_KEY)
    return env if isinstance(env, dict) else None


def validate_envelope(envelope: Any) -> tuple[bool, str | None]:
    """(ok, reason). Missing ⇒ (False, envelope_missing); malformed/illegal ⇒ (False, reason)."""
    if not isinstance(envelope, dict) or not envelope:
        return False, REASON_ENVELOPE_MISSING
    for key in _REQUIRED_KEYS:
        if key not in envelope:
            return False, REASON_ENVELOPE_MALFORMED
    if envelope.get("policy_mode") not in POLICY_MODES:
        return False, REASON_INVALID_POLICY_MODE
    if not isinstance(envelope.get("external_llm_allowed"), bool):
        return False, REASON_ENVELOPE_MALFORMED
    # Optional for older envelopes (absence ⇒ no generation, see gate_generation), but a
    # present value must be a real boolean.
    if "ai_generation_allowed" in envelope and not isinstance(
        envelope["ai_generation_allowed"], bool
    ):
        return False, REASON_ENVELOPE_MALFORMED
    if not isinstance(envelope.get("allowed_tools"), list):
        return False, REASON_ENVELOPE_MALFORMED
    for key in ("allowed_providers", "allowed_models"):
        values = envelope.get(key, [])
        if not isinstance(values, list) or any(
            not isinstance(item, str) or not item.strip() for item in values
        ):
            return False, REASON_ENVELOPE_MALFORMED
    if not str(envelope.get("version") or "").strip():
        return False, REASON_ENVELOPE_MALFORMED
    return True, None


def _decision(
    decision: str, reason: str, envelope: dict[str, Any] | None, **extra: Any
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "decision": decision,
        "reason": reason,
        "policy_mode": (envelope or {}).get("policy_mode"),
        "version": (envelope or {}).get("version") or ENVELOPE_VERSION,
    }
    out.update(extra)
    return out


def refusal(reason: str, envelope: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    """Structured fail-closed refusal (never raised — returned as data)."""
    return _decision(DECISION_BLOCKED, reason, envelope, refused=True, **extra)


def enforce_request(pack: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Gate an incoming AI request by its pack envelope.

    Returns ``(envelope, decision)``:
      • valid envelope ⇒ ``(envelope, None)`` — request may proceed (subject to further,
        provider/tool-level gates below);
      • missing/invalid ⇒ ``(None, refusal(...))`` — the request is refused fail-closed.
    """
    envelope = extract_envelope(pack)
    ok, reason = validate_envelope(envelope)
    if not ok:
        return None, refusal(reason or REASON_ENVELOPE_MISSING, envelope)
    return envelope, None


def gate_generation(
    envelope: dict[str, Any] | None,
    *,
    external: bool,
    provider: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Decide whether a generation call may proceed and how.

    ``external`` is True when the resolved provider ships context outside the tenant
    boundary. When the envelope carries ``ai_generation_allowed``, every provider first needs
    it to be ``True`` (the tenant's AI opt-out). Local providers are then never blocked by data-sharing mode (the data does
    not leave); external providers are gated by ``policy_mode`` + ``external_llm_allowed``.
    ``redacted_external`` ⇒ allowed with ``requires_redaction=True``.
    """
    # Missing/malformed envelopes cannot authorize *any* generation, including local.
    # A local provider needs no external-data grant, but still needs a trusted policy.
    ok, reason = validate_envelope(envelope)
    if not ok:
        return refusal(reason or REASON_ENVELOPE_MISSING, envelope, requires_redaction=False)

    assert envelope is not None  # validated above
    if "ai_generation_allowed" in envelope and envelope["ai_generation_allowed"] is not True:
        return refusal(REASON_AI_GENERATION_NOT_ALLOWED, envelope, requires_redaction=False)
    # The stored list carries separate speech grants in the tts: namespace.
    names = (name.strip().lower() for name in envelope.get("allowed_providers", []))
    text_providers = {name for name in names if not name.startswith("tts:")}
    if text_providers and (
        provider is None or provider not in {PROVIDER_ALIASES.get(name) for name in text_providers}
    ):
        return refusal(REASON_PROVIDER_NOT_ALLOWED, envelope, requires_redaction=False)
    models = envelope.get("allowed_models", [])
    if models and model not in {name.strip() for name in models}:
        return refusal(REASON_MODEL_NOT_ALLOWED, envelope, requires_redaction=False)
    if not external:
        return _decision(
            DECISION_ALLOWED, REASON_LOCAL_PROVIDER, envelope, requires_redaction=False
        )
    mode = envelope.get("policy_mode")
    if mode == POLICY_MODE_LOCAL_ONLY:
        return refusal(REASON_LOCAL_ONLY_BLOCKS_EXTERNAL, envelope, requires_redaction=False)
    if not envelope.get("external_llm_allowed"):
        return refusal(REASON_EXTERNAL_LLM_NOT_ALLOWED, envelope, requires_redaction=False)
    if mode == POLICY_MODE_REDACTED_EXTERNAL:
        if envelope.get("redaction_profile", "default") != "default":
            return refusal(REASON_REDACTION_UNSUPPORTED, envelope, requires_redaction=False)
        return _decision(
            DECISION_ALLOWED, REASON_REDACTED_REQUIRES_REDACTION, envelope, requires_redaction=True
        )
    if mode == POLICY_MODE_FULL_EXTERNAL:
        return _decision(
            DECISION_ALLOWED, REASON_FULL_EXTERNAL_ALLOWED, envelope, requires_redaction=False
        )
    # Unreachable given validate_envelope, but stay fail-closed on any surprise.
    return refusal(REASON_INVALID_POLICY_MODE, envelope, requires_redaction=False)


def allowed_tools_set(envelope: dict[str, Any] | None) -> set[str] | None:
    """The envelope's tool allow-list as a set (or ``None`` if there is no valid envelope).

    ``None`` means *no envelope gate is available* — callers treat that fail-closed at the
    request level (``enforce_request``); this helper only exposes the set when present.
    """
    if not isinstance(envelope, dict):
        return None
    tools = envelope.get("allowed_tools")
    if not isinstance(tools, list):
        return None
    return {str(t) for t in tools}


def enforced_allowed_tools(envelope: dict[str, Any] | None) -> set[str]:
    """Runtime boundary: absence of a trustworthy policy grants ZERO tools.

    The low-level tool loop retains its backwards-compatible `None` semantics
    for explicitly legacy callers. Tenant-facing request handlers must use this
    adapter so an absent envelope is never interpreted as unrestricted access.
    """
    return allowed_tools_set(envelope) or set()


def tool_allowed(envelope: dict[str, Any] | None, tool_name: str) -> bool:
    """Is ``tool_name`` permitted by the envelope's allow-list? Absent list ⇒ False (fail-closed)."""
    allowed = allowed_tools_set(envelope)
    if allowed is None:
        return False
    return str(tool_name) in allowed
