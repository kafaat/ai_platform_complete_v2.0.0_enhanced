"""Validate advisor requests and reserve keyed requests before owner-side effects."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Annotated, Any, Protocol

from fastapi import Header, HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, StrictBool, field_validator

from shared.security.gateway_deps import require_authenticated_user

from .agent_stores import (
    AdvisorLedgerFull,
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


class OwnerWriteGate(Protocol):
    """What one keyed request tells its reservation about its owner-side writes."""

    def __call__(self) -> None:
        """Called, from any thread, before each owner-side write."""

    def mark_unsettled(self) -> None:
        """Called when a write may have been committed without a confirmed outcome."""


class _ReservationGate:
    """Move the reservation to its effects phase before the first owner-side write.

    A request that fails while this gate is still closed wrote nothing to an owner, so its
    key is released. Once the gate is open the reservation stays until the write is settled.
    """

    def __init__(self, store: RedisAdvisorRequestStore, key: str, digest: str, token: str):
        self._store = store
        self._claim = (key, digest, token)
        self._lock = threading.Lock()
        self.opened = False
        self.unsettled = False

    def __call__(self) -> None:
        with self._lock:
            if not self.opened:
                self._store.begin_effects(*self._claim)
                self.opened = True

    def mark_unsettled(self) -> None:
        self.unsettled = True


def owner_writes(
    gate: OwnerWriteGate | None, **savers: Callable[[dict[str, Any]], None]
) -> dict[str, Any]:
    """The runtime's store savers for one request, behind its gate when the request is keyed.

    A keyed request records its effects phase before each store write and before the
    platform's advice event, so a failure after them is never run again unsettled.
    """
    if gate is None:
        return dict(savers)

    def gated(save: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], None]:
        def write(record: dict[str, Any]) -> None:
            gate()
            try:
                save(record)
            except ApprovalExistsError:
                raise  # A definite refusal: nothing was written.
            except Exception:
                # A lost reply can follow a commit, so this write is not settled.
                gate.mark_unsettled()
                raise

        return write

    return {name: gated(save) for name, save in savers.items()} | {"before_owner_write": gate}


def _advice_event_settled(result: Any) -> bool:
    # The runtime reports ``unconfirmed`` when the platform may have recorded the advice
    # event before its reply was lost. That outcome is known only to the owner.
    event = result.get("audit_event") if isinstance(result, dict) else None
    return not (isinstance(event, dict) and event.get("status") == "unconfirmed")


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
    if replay_keys is None:
        return await run_advisor(None)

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
        cached, token = await asyncio.to_thread(store.claim, key, digest)
    except AdvisorRequestConflict as exc:
        raise HTTPException(409, "idempotency_key_payload_conflict") from exc
    except AdvisorResponseNotRetained as exc:
        raise HTTPException(409, "advisor_response_not_retained") from exc
    except AdvisorRequestUnconfirmed as exc:
        raise HTTPException(409, "advisor_request_in_progress_or_unconfirmed") from exc
    except AdvisorLedgerFull as exc:
        raise HTTPException(503, "advisor_idempotency_ledger_full") from exc
    except Exception as exc:  # noqa: BLE001 — Redis could not confirm an exclusive durable claim
        raise HTTPException(503, "advisor_idempotency_store_unavailable") from exc
    if cached is not None:
        return cached
    if token is None:
        raise HTTPException(503, "advisor_idempotency_store_unavailable")

    gate = _ReservationGate(store, key, digest, token)

    async def left_unsettled() -> None:
        # The reservation stays in its effects phase; this only counts it in the budget.
        with contextlib.suppress(Exception):
            await asyncio.to_thread(store.note_unsettled)

    try:
        result = await run_advisor(gate)
    except Exception as failure:
        # Nothing reached an owner: the same key may run again (a 502/503 from a dependency
        # ends here). After an owner-side write the reservation stays: that write may have
        # been committed, and only settling it with its owner reopens the key.
        # A cancelled request is not released here; its lease or its effects record decides.
        if gate.opened:
            await left_unsettled()
        else:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(store.release, key, digest, token)
        if isinstance(failure, AdvisorReservationLost):
            # The gate refused an owner-side write because the reservation was no longer held.
            raise HTTPException(503, "advisor_idempotency_store_unavailable") from failure
        raise

    # A response does not settle the request by itself: an owner-side write inside it can
    # still be unconfirmed. Only a settled request becomes a record that expires.
    settled = not gate.unsettled and _advice_event_settled(result)
    try:
        result = jsonable_encoder(result)
        await asyncio.to_thread(store.complete, key, digest, token, result, settled=settled)
    except Exception as exc:  # noqa: BLE001 — an effect may hold without a confirmed response
        if gate.opened:
            await left_unsettled()
        raise HTTPException(503, "advisor_idempotency_result_unconfirmed") from exc
    if not settled:
        await left_unsettled()
    return result
