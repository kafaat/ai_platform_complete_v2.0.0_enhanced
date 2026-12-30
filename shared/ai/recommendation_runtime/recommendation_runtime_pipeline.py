"""Recommendation runtime pipeline.

This is the final bridge for the remaining phases. It does not replace the
existing internal_orchestrator; it offers a single safe callable that can be
wired behind a feature flag.

Authority:
- Tools/RAG/KG provide context only.
- canonical_field_state is mandatory.
- RecommendationEngine remains the only producer of final recommendations.
- Pesticide/high-risk paths are routed to human review.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .human_review_repository import InMemoryReviewRepository, ReviewRecord, new_review_id
from .multi_tenant_runtime_validator import MultiTenantRuntimeValidator
from .recommendation_events import RecommendationEvent, RecommendationEventPublisher

# استيرادٌ مباشر بلا `try/except`. كان مُلتقَطاً بـ`except Exception` مع بديلٍ `None`،
# وذلك **تجاوزٌ صامتٌ لحاجزٍ** لا مجرّدَ إخفاءِ عطلِ استيراد: المسارُ البديل كان يفحص
# `canonical_field_state` وحده ويُمرّر السياقَ كما هو — فلا `assert_no_decision_keys`
# على مخرجات الأدوات، ولا تجريدَ لـRAG/KG من مدخلات القرار. أي أنّ انكسارَ استيرادٍ
# واحد كان يُسقِط سلطةَ القرار ويُبقي الخطَّ يعمل. والمُهيّئُ في الحزمة نفسِها ويستورد
# `.flags` التي تُقرأ من البيئة، فغيابُه عطلُ توصيلٍ يجب أن يُرى لا أن يُبتلَع.
from .runtime_guardrail_adapter import guarded_runtime_context
from .runtime_metrics import runtime_metrics


@dataclass(frozen=True)
class RuntimePipelineResult:
    status: str
    recommendation: dict[str, Any] | None
    review_id: str | None
    events_published: int
    #: ``published`` only when the publisher actually hands events to a broker client;
    #: the process-local default keeps a local list and is ``not_published``.
    event_delivery: str = "not_published"
    #: ``persisted`` only when the review store is durable; ``not_persisted`` for the
    #: process-local default; ``None`` when no review was created.
    review_persistence: str | None = None


class RecommendationRuntimePipeline:
    def __init__(
        self,
        *,
        review_repo: InMemoryReviewRepository | None = None,
        event_publisher: RecommendationEventPublisher | None = None,
        tenant_validator: MultiTenantRuntimeValidator | None = None,
    ) -> None:
        self.review_repo = review_repo or InMemoryReviewRepository()
        self.event_publisher = event_publisher or RecommendationEventPublisher()
        self.tenant_validator = tenant_validator or MultiTenantRuntimeValidator()

    async def execute(
        self,
        *,
        tenant_id: str,
        field_id: str,
        context: dict[str, Any],
        recommendation_engine: Any,
        intent: str = "general",
        preview_only: bool = False,
    ) -> RuntimePipelineResult:
        self.tenant_validator.validate(tenant_id, context)
        runtime_metrics.inc("recommendation_runtime_requests_total")

        prepared = guarded_runtime_context(context)

        if not prepared.get("canonical_field_state"):
            runtime_metrics.inc("recommendation_blocked_total")
            return RuntimePipelineResult("blocked_missing_field_state", None, None, 0)

        recommendation = recommendation_engine(prepared)
        self.tenant_validator.validate(tenant_id, recommendation)

        if preview_only:
            # Diagnostics do not create an issued recommendation or a review obligation.
            return RuntimePipelineResult("preview", recommendation, None, 0)

        rec_id = str(recommendation.get("id", "runtime-rec"))
        await self.event_publisher.publish(
            RecommendationEvent(
                tenant_id=tenant_id,
                field_id=field_id,
                recommendation_id=rec_id,
                event_type="created",
                payload={"intent": intent},
            )
        )

        risk = str(recommendation.get("risk_level", "")).lower()
        rec_type = str(recommendation.get("type", intent)).lower()
        needs_review = (
            intent == "pesticide"
            or "pesticide" in rec_type
            or "spray" in rec_type
            or risk == "high"
            or bool(recommendation.get("requires_human_review"))
        )

        event_delivery = (
            "published" if getattr(self.event_publisher, "delivers", False) else "not_published"
        )

        if needs_review:
            review = self.review_repo.create_review(
                ReviewRecord(
                    review_id=new_review_id(),
                    recommendation_id=rec_id,
                    tenant_id=tenant_id,
                    field_id=field_id,
                    risk_level=risk or "high",
                    state="pending_review",
                )
            )
            runtime_metrics.inc("human_review_required_total")
            await self.event_publisher.publish(
                RecommendationEvent(
                    tenant_id=tenant_id,
                    field_id=field_id,
                    recommendation_id=rec_id,
                    event_type="review_required",
                    payload={"review_id": review.review_id},
                )
            )
            return RuntimePipelineResult(
                "pending_review",
                recommendation,
                review.review_id,
                len(self.event_publisher.published),
                event_delivery=event_delivery,
                review_persistence=(
                    "persisted" if getattr(self.review_repo, "durable", False) else "not_persisted"
                ),
            )

        return RuntimePipelineResult(
            "ready",
            recommendation,
            None,
            len(self.event_publisher.published),
            event_delivery=event_delivery,
        )
