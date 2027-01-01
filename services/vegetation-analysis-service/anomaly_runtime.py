"""Process-local wiring for the RS anomaly aggregate store.

The backend is selected by VEGETATION_ANOMALY_STORE:
  * "sqlite"   (default) — the service-local single-replica store; behaviour is
                unchanged from before this switch existed.
  * "postgres" — the durable multi-replica PostgreSQL + FORCE RLS store (v191),
                for horizontal scale. Opt-in until certified on a live database.

Both backends are exposed through one *async* facade so routers can await
uniformly regardless of which is active.
"""

from __future__ import annotations

import inspect
import os
from typing import Any


async def _maybe(value: Any) -> Any:
    """Await async backends; pass through sync ones."""
    return await value if inspect.isawaitable(value) else value


class AnomalyStoreFacade:
    def __init__(self, backend: Any) -> None:
        self._backend = backend

    async def close(self) -> None:
        """Release backend resources at shutdown (the postgres pool; sqlite has none)."""
        close = getattr(self._backend, "close", None)
        if close is not None:
            await _maybe(close())

    async def upsert_detected(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await _maybe(self._backend.upsert_detected(payload))

    async def get(self, anomaly_ref: str, *, tenant_id: str) -> dict[str, Any]:
        return await _maybe(self._backend.get(anomaly_ref, tenant_id=tenant_id))

    async def list(self, tenant_id: str, field_id: str, season_id: str) -> list[dict[str, Any]]:
        return await _maybe(self._backend.list(tenant_id, field_id, season_id))

    async def transition(
        self,
        anomaly_ref: str,
        new_status: str,
        *,
        expected_version: int,
        patch: dict[str, Any] | None = None,
        task_ref: str | None = None,
        tenant_id: str,
    ) -> dict[str, Any]:
        return await _maybe(
            self._backend.transition(
                anomaly_ref,
                new_status,
                expected_version=expected_version,
                patch=patch,
                task_ref=task_ref,
                tenant_id=tenant_id,
            )
        )

    async def reserve_referral(
        self,
        anomaly_ref: str,
        *,
        expected_version: int,
        tenant_id: str,
        diagnosis: dict,
        context: dict,
        attempt_id: str | None = None,
    ) -> dict[str, Any]:
        """Commit the claim before HTTP. Both stores check the version under a write lock."""
        from anomaly_store import InvalidTransition, validate_transition

        def claim(current, payload, task_ref):
            validate_transition(current, "decision_referred", payload, None)
            if payload.get("diagnosis") != diagnosis:
                raise InvalidTransition("referral_diagnosis_changed")
            if payload.get("referral_retry_context", context) != context:
                raise InvalidTransition("referral_context_changed")
            payload["referral_pending"] = {"version": expected_version + 1, "context": context}
            if attempt_id is not None:
                payload["referral_pending"]["attempt_id"] = attempt_id
            payload.pop("referral_retry_context", None)
            return current, payload, task_ref

        return await _maybe(self._backend._mutate(anomaly_ref, expected_version, tenant_id, claim))

    async def finish_referral(
        self,
        anomaly_ref: str,
        *,
        reserved_version: int,
        tenant_id: str,
        result: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Only the claimed version may finish. A retry must reuse the original context."""
        from anomaly_store import InvalidTransition

        def finish(current, payload, task_ref):
            held = payload.pop("referral_pending", None)
            if current != "diagnosis_proposed" or not held or held["version"] != reserved_version:
                raise InvalidTransition("referral_reservation_mismatch")
            if result is None:
                payload["referral_retry_context"] = held["context"]
                return current, payload, task_ref
            payload["decision_referral"] = result["referral"]
            payload["decision_service"] = result["decision_service"]
            return "decision_referred", payload, task_ref

        return await _maybe(self._backend._mutate(anomaly_ref, reserved_version, tenant_id, finish))

    async def reserve_verification(
        self,
        anomaly_ref: str,
        *,
        expected_version: int,
        idempotency_key: str,
        tenant_id: str,
        evaluation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await _maybe(
            self._backend.reserve_verification(
                anomaly_ref,
                expected_version=expected_version,
                idempotency_key=idempotency_key,
                tenant_id=tenant_id,
                evaluation=evaluation,
            )
        )

    async def record_evaluation(
        self, anomaly_ref: str, *, evaluation: dict[str, Any], tenant_id: str
    ) -> dict[str, Any]:
        return await _maybe(
            self._backend.record_evaluation(anomaly_ref, evaluation=evaluation, tenant_id=tenant_id)
        )

    async def renew_verification_deadline(
        self,
        anomaly_ref: str,
        *,
        expected_version: int,
        idempotency_key: str,
        tenant_id: str,
        evaluation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await _maybe(
            self._backend.renew_verification_deadline(
                anomaly_ref,
                expected_version=expected_version,
                idempotency_key=idempotency_key,
                tenant_id=tenant_id,
                evaluation=evaluation,
            )
        )

    async def attach_verification_task(
        self,
        anomaly_ref: str,
        *,
        expected_version: int,
        idempotency_key: str,
        task_ref: str,
        tenant_id: str,
    ) -> dict[str, Any]:
        return await _maybe(
            self._backend.attach_verification_task(
                anomaly_ref,
                expected_version=expected_version,
                idempotency_key=idempotency_key,
                task_ref=task_ref,
                tenant_id=tenant_id,
            )
        )

    async def release_verification_reservation(
        self,
        anomaly_ref: str,
        *,
        expected_version: int,
        idempotency_key: str,
        reason: str,
        tenant_id: str,
    ) -> dict[str, Any]:
        return await _maybe(
            self._backend.release_verification_reservation(
                anomaly_ref,
                expected_version=expected_version,
                idempotency_key=idempotency_key,
                reason=reason,
                tenant_id=tenant_id,
            )
        )


def _make_backend() -> Any:
    backend = os.getenv("VEGETATION_ANOMALY_STORE", "sqlite").strip().lower()
    if backend == "postgres":
        from anomaly_store_pg import PostgresAnomalyStore

        return PostgresAnomalyStore()
    from anomaly_store import AnomalyStore

    return AnomalyStore()


store = AnomalyStoreFacade(_make_backend())
