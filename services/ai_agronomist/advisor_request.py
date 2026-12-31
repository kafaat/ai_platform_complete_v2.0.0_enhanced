"""Validate advisor requests and reserve keyed requests before owner-side effects."""

from __future__ import annotations

import asyncio
import contextlib
import re
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import date
from threading import Event, Lock
from typing import Annotated, Any, Protocol

from fastapi import Header, HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, StrictBool, field_validator

from shared.ai.rag_rollout import replay_allowed
from shared.contracts.soil.reclamation_evidence import verified_reclamation
from shared.security.gateway_deps import require_authenticated_user

from .agent_stores import (
    AdvisorReplayCapacityFull,
    AdvisorRequestConflict,
    AdvisorRequestUnconfirmed,
    AdvisorReservationLost,
    AdvisorResponseNotRetained,
    ApprovalExistsError,
    RedisAdvisorRequestStore,
)
from .ai_evidence_runtime import (
    FIELD_ID_PATTERN,
    authorize_advisor_replay,
    validate_advisor_request_scope,
)
from .approval import STATUS_PENDING
from .tool_loop import APPROVAL_WRITE_UNCONFIRMED

# Read all occurrences so duplicate headers cannot select an ambiguous key.
AdvisorReplayKey = Annotated[list[str] | None, Header(alias="Idempotency-Key")]


class AdvisorQuery(BaseModel):
    # Voice sessions may explain verified owner facts but never execute tools.
    voice_read_only: StrictBool = False
    question: str = Field(min_length=1, max_length=4000)
    tenant_id: str | None = None
    # S2 — صيغة المعرّف القانونيّة عند الحدّ (422)، لا عند بناء المسار الداخليّ.
    field_id: str | None = Field(default=None, pattern=FIELD_ID_PATTERN, max_length=50)
    crop: str | None = None
    region: str | None = None
    language: str = Field(default="ar", max_length=8)
    selected_imagery_date: str | None = None
    current_field_state: dict[str, Any] | None = None
    final_k: int = Field(default=5, ge=1, le=10)
    # نموذج الذكاء المختار من الواجهة (كتالوج AI_MODELS عبر مزوّد موحَّد، مثل
    # OpenRouter: DeepSeek/Claude Sonnet/Gemini). يُسجَّل ويُعاد صدى به للشفافيّة؛
    # التحقّق من قائمة السماح يقع في مُحلِّل المزوّد قبل أيّ استدعاء توليديّ.
    model: str | None = Field(default=None, max_length=128)
    # V57: طلبات أدوات اختياريّة ينتجها النموذج/الواجهة وتُنفّذ عبر حلقة Harness محوكَمة.
    # لا تُنفَّذ أداة مجهولة أو بلا قدرة؛ الأفعال المُعدِّلة تُحوَّل إلى طلب موافقة.
    tool_calls: list[dict[str, Any]] | None = Field(default=None, max_length=32)  # loop runs ≤8

    @field_validator("selected_imagery_date")
    @classmethod
    def validate_imagery_day(cls, value: str | None) -> str | None:
        if value is not None and date.fromisoformat(value).isoformat() != value:
            raise ValueError("selected_imagery_date must be YYYY-MM-DD")
        return value


# There is no authenticated prior-turn reference in this contract. Match explicit
# image references or a standalone ambiguous follow-up, never generic ordinal words
# in a question about a named subject (a second irrigation, a second dose, etc.).
_IMAGE_REFERENCE = re.compile(
    r"(?:[وبفل]?ال(?:صورة|لقطة) (?:السابقة|الثانية|الاخرى|الأخرى|التالية)"
    r"|[وبفل]?المشهد (?:السابق|الثاني|الآخر|التالي)"
    r"|(?:previous|second|other|next) (?:image|scene|photo))\b"
)
_SHORT_FOLLOWUP = re.compile(
    r"(?:و?(?:ماذا عن |ما حال )?الثانية|و(?:السابقة|الأخرى|الاخرى)"
    r"|(?:what|how) about the (?:second|other|previous) one)"
)


def _needs_imagery_day(req: AdvisorQuery) -> bool:
    if not req.field_id or req.selected_imagery_date:
        return False
    words = unicodedata.normalize("NFKC", req.question).casefold()
    words = re.sub(r"[\u0640\u064b-\u065f\u0670]", "", words)
    text = " ".join(re.findall(r"\w+", words))
    return bool(_SHORT_FOLLOWUP.fullmatch(text) or _IMAGE_REFERENCE.search(text))


class OwnerWriteGate(Protocol):
    """An advance check for the advice event and an outcome-aware guard for tool writes."""

    def __call__(self) -> None: ...

    def save(self, saver: Callable[[dict[str, Any]], None], record: dict[str, Any]) -> None: ...


def owner_writes(
    gate: OwnerWriteGate | None, **savers: Callable[[dict[str, Any]], None]
) -> dict[str, Any]:
    """Route store writes through the same settlement guard as the advice event."""
    if gate is None:
        return dict(savers)

    def gated(saver: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], None]:
        def write(record: dict[str, Any]) -> None:
            gate.save(saver, record)

        return write

    return {name: gated(saver) for name, saver in savers.items()} | {"before_owner_write": gate}


def _without_specialist_records(response: dict[str, Any]) -> dict[str, Any]:
    """Only a live grant check can authorize specialist data. Also scrub old Redis entries."""
    review = response.get("engine_proposals")
    if review is None or (
        isinstance(review, dict)
        and review.get("enabled") is False
        and not review.get("proposals")
        and not review.get("sources_checked")
    ):
        return response
    return {k: v for k, v in response.items() if k != "engine_proposals"}


def _has_unconfirmed_owner_receipt(result: dict[str, Any]) -> bool:
    if any(
        isinstance(call, dict) and call.get("reason") == APPROVAL_WRITE_UNCONFIRMED
        for call in result.get("tool_calls") or []
    ):
        return True
    event = result.get("audit_event")
    if not isinstance(event, dict):
        return False
    plans = event.get("soil_sampling_plans")
    if (isinstance(plans, dict) and plans.get("error")) or event.get("status") == "unconfirmed":
        return True
    if event.get("status") != "failed":
        return False
    # A transport failure before sending or an explicit owner rejection can be settled.
    # Preserve the client's failure status for other HTTP errors and settle them conservatively.
    code = event.get("http_status")
    if isinstance(code, int):
        return code >= 500 or code in {408, 499}
    return event.get("reason") not in {"ConnectError", "ConnectTimeout", "PoolTimeout"}


class _ReservationGate:
    """Guard owner writes and remember uncertainty even when the tool loop suppresses it."""

    def __init__(self, store: RedisAdvisorRequestStore, key: str, digest: str, token: str):
        self._store = store
        self._claim = (key, digest, token)
        self._lock = Lock()
        self._closed = Event()
        self._opened = False
        self._writes_in_flight = 0
        self._write_unconfirmed = False

    def _begin_write(self) -> None:
        if not self._closed.is_set() and not self._opened:
            try:
                self._store.begin_effects(*self._claim)
            except AdvisorReservationLost:
                raise
            except Exception as exc:  # noqa: BLE001 — no effect is authorized without durable fencing
                raise AdvisorReservationLost(
                    "advisor effects transition was not confirmed"
                ) from exc
            self._opened = True
        if self._closed.is_set():
            raise AdvisorReservationLost("advisor request no longer accepts owner writes")

    def __call__(self) -> None:
        with self._lock:
            self._begin_write()

    def save(self, saver: Callable[[dict[str, Any]], None], record: dict[str, Any]) -> None:
        with self._lock:
            self._begin_write()
            self._writes_in_flight += 1
        unconfirmed = True
        try:
            saver(record)
        except ApprovalExistsError:
            unconfirmed = False  # The owner confirmed that this call did not create an approval.
            raise
        else:
            unconfirmed = False
        finally:
            with self._lock:
                self._write_unconfirmed |= unconfirmed
                self._writes_in_flight -= 1

    def close(self) -> None:
        self._closed.set()

    def release_if_unused(self) -> None:
        with self._lock:
            if self._opened:
                return
        self._store.release(*self._claim)

    def complete(self, result: dict[str, Any]) -> None:
        with self._lock:
            writes_settled = not (self._writes_in_flight or self._write_unconfirmed)
        self._store.complete(
            *self._claim,
            result,
            settlement_confirmed=writes_settled and not _has_unconfirmed_owner_receipt(result),
        )


class AdvisorApprovalRequiresIdempotencyKey(Exception):
    """A pending approval enters a governed workflow, so its request must be replay-safe."""


class _UnkeyedGate:
    """ADR-0055: an unkeyed request reads the owner projection and writes only audit records.

    Passing a gate makes the runtime ask the owner for the read-only projection, as it does for
    keyed requests, so no field-state row is written on the advisor's behalf. Tool audit records
    and the advice event (deduplicated by the owner) pass; a pending approval, the one owner
    record that enters a governed approval workflow, is refused: the tool loop reports it as not
    persisted, and the caller can repeat the request with an Idempotency-Key.
    """

    def __call__(self) -> None:
        return None

    def save(self, saver: Callable[[dict[str, Any]], None], record: dict[str, Any]) -> None:
        if record.get("status") == STATUS_PENDING and "tool_call_id" in record:
            raise AdvisorApprovalRequiresIdempotencyKey("advisor_approval_requires_idempotency_key")
        saver(record)


async def run_advisor_request(
    req: AdvisorQuery,
    *,
    endpoint_mode: str,
    x_tenant_id: str | None,
    x_agent_token: str | None,
    gateway_user_id: str | None,
    actor_headers: dict[str, str],
    replay_keys: list[str] | None,
    store: RedisAdvisorRequestStore | None,
    run_advisor: Callable[[OwnerWriteGate | None], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    if _needs_imagery_day(req):
        validate_advisor_request_scope(req, x_tenant_id, x_agent_token)
        if replay_keys is not None:
            require_authenticated_user(gateway_user_id)
        raise HTTPException(
            422,
            detail={
                "code": "imagery_date_required",
                "message_ar": "حدّد تاريخ الصورة المقصودة ثم أعد السؤال.",
            },
        )
    if replay_keys is None:
        return await run_advisor(_UnkeyedGate())

    tenant_id = validate_advisor_request_scope(req, x_tenant_id, x_agent_token)
    user_id = require_authenticated_user(gateway_user_id)
    if len(replay_keys) != 1:
        raise HTTPException(400, "invalid_idempotency_key")
    replay_key = replay_keys[0]
    if not 1 <= len(replay_key) <= 128 or any(
        not 33 <= ord(char) <= 126 or char == "," for char in replay_key
    ):
        raise HTTPException(400, "invalid_idempotency_key")

    if store is None:
        raise HTTPException(503, "advisor_idempotency_store_unavailable")
    body = req.model_dump(mode="json")
    body["tenant_id"] = tenant_id
    try:
        key, digest = store.binding(tenant_id, user_id, replay_key, endpoint_mode, body)
    except ValueError as exc:
        raise HTTPException(422, "invalid_idempotent_request_payload") from exc
    if req.field_id:
        # Even a new key requires current access before a durable claim. The owner
        # binds the delegated JWT to the gateway user used in the replay key.
        await authorize_advisor_replay(
            tenant_id=tenant_id,
            field_id=req.field_id,
            voice_read_only=req.voice_read_only,
            actor_headers=actor_headers,
        )
    try:
        cached, token = await asyncio.to_thread(store.claim, key, digest, tenant_id)
    except AdvisorRequestConflict as exc:
        raise HTTPException(409, "idempotency_key_payload_conflict") from exc
    except AdvisorResponseNotRetained as exc:
        raise HTTPException(409, "advisor_response_not_retained") from exc
    except AdvisorRequestUnconfirmed as exc:
        raise HTTPException(409, "advisor_request_in_progress_or_unconfirmed") from exc
    except AdvisorReplayCapacityFull as exc:
        raise HTTPException(503, "advisor_idempotency_capacity_exhausted") from exc
    except Exception as exc:  # noqa: BLE001 — Redis could not confirm an exclusive durable claim
        raise HTTPException(503, "advisor_idempotency_store_unavailable") from exc
    if cached is not None:
        # A retained answer may predate the safety policy. Never rewrite a signed receipt.
        from .evidence_answer import (
            REVIEW_ONLY,
            evidence_lead,
            may_tell_of_an_injury,
            permits_measurement_selection,
            safe_end,
            safety_response,
        )

        safety = safety_response(req.question)
        if safety and (
            cached.get("answer_ar") != safety[0]
            or cached.get("message") != safety[0]
            or cached.get("generation_surfaced")
            or (cached.get("engine_proposals") or {}).get("proposals")
            or any(
                (cached.get("annotations") or {}).get(k)
                for k in ("rag", "canonical_field_state", "field_evidence")
            )
            # A graph reference is published by its identifiers alone.
            or any(
                set(edge) - {"subject_id", "edge_id"}
                for edge in (cached.get("annotations") or {}).get("knowledge_graph") or []
            )
            or cached.get("advisory_validation")
            or not safety[0].startswith(
                ((cached.get("advisory") or {}).get("summary") or "").rstrip("…")
            )
            or cached.get("tool_calls")
            or cached.get("pending_approvals")
            or cached.get("generation_status") != "not_attempted"
            or f"gap:{safety[1]}" not in (cached.get("advisory") or {}).get("evidence_missing", [])
        ):
            raise HTTPException(409, "advisor_response_not_retained")
        if (
            endpoint_mode == "chat"
            and may_tell_of_an_injury(req.question)
            and (cached.get("annotations") or {}).get("rag")
        ):
            raise HTTPException(409, "advisor_response_not_retained")
        if not safety and endpoint_mode == "chat" and not req.voice_read_only:
            if cached.get("mode") == "evidence_only" and (
                not (cached.get("answer_ar") or "").endswith(safe_end(req.question))
                or cached.get("message") != cached.get("answer_ar")
            ):
                raise HTTPException(409, "advisor_response_not_retained")
            if cached.get("mode") == "validated_field_facts":
                dated = bool(req.selected_imagery_date)
                _, gap = evidence_lead(
                    req.question,
                    owner_state=None,
                    field_id=req.field_id,
                    tenant_id=tenant_id,
                    reference_status=None,
                    dated=dated,
                )
                if (
                    gap in REVIEW_ONLY
                    or gap == "question_needs_context"
                    or not permits_measurement_selection(req.question, dated=dated)
                ):
                    raise HTTPException(409, "advisor_response_not_retained")
        # Cached prose can contain the estimate. Refuse the entire answer when
        # the delegated actor can no longer read the identical owner snapshot.
        if "reclamation_evidence" in cached:
            block = cached["reclamation_evidence"]
            if (
                not req.field_id
                or not actor_headers.get("Authorization")
                or actor_headers.get("X-User-Id") != user_id
                or not verified_reclamation(block, tenant_id=tenant_id, field_id=req.field_id)
            ):
                raise HTTPException(409, "advisor_soil_snapshot_unavailable")
            await authorize_advisor_replay(
                tenant_id=tenant_id,
                field_id=req.field_id,
                voice_read_only=req.voice_read_only,
                actor_headers=actor_headers,
                reclamation_digest=block["evidence_digest"],
            )
        if not replay_allowed(cached):
            raise HTTPException(409, "advisor_reference_release_unavailable")
        return _without_specialist_records(cached)
    if token is None:
        raise HTTPException(503, "advisor_idempotency_store_unavailable")

    gate = _ReservationGate(store, key, digest, token)
    try:
        try:
            result = await run_advisor(gate)
        finally:
            # Cancelling an asyncio request may leave a tool thread running. Stop admitting
            # writes before releasing the lease or deciding whether the result has settled.
            gate.close()
    except Exception as exc:
        # Redis can release only a matching lease. A confirmed or uncertain effects marker
        # remains fenced. Cancellation keeps its lease or effects marker.
        with contextlib.suppress(Exception):
            await asyncio.to_thread(gate.release_if_unused)
        if isinstance(exc, AdvisorReservationLost):
            raise HTTPException(503, "advisor_idempotency_store_unavailable") from exc
        raise
    try:
        result = jsonable_encoder(result)
        await asyncio.to_thread(gate.complete, _without_specialist_records(result))
    except Exception as exc:  # noqa: BLE001 — an effect may hold without a confirmed response
        raise HTTPException(503, "advisor_idempotency_result_unconfirmed") from exc
    return result
