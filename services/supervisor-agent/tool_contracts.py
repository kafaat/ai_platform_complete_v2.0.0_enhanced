"""
services/supervisor-agent/tool_contracts.py — Formal Tool Contracts

مشكلة المراجعة:
    "لا يوجد Formal Tool Contracts ... يجب أن تكون كل أداة:
     { tool, input_schema, output_schema, side_effects, timeout_ms, deterministic }"

الحلّ:
    ١. كل tool يُسجَّل بـToolContract صريح
    ٢. الـsupervisor لا يستدعي أيّ tool بدون contract مسجّل
    ٣. validation للـinput قبل الإرسال
    ٤. validation للـoutput قبل الإرجاع
    ٥. timeout enforcement
    ٦. side-effects تُسجَّل في execution journal
    ٧. capability scoping (per-tenant + per-role)

المرجع:
    AI Orchestration review — "Execution Contract Engine"
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC
from enum import StrEnum
from typing import Any

logger = logging.getLogger(__name__)


# ─── Types ──────────────────────────────────────────────────────


class SideEffectClass(StrEnum):
    """تصنيف الـside-effects لكل tool."""

    PURE = "pure"  # لا side effects (read-only، deterministic)
    READ_DB = "read_db"  # يقرأ من DB لكن لا يكتب
    WRITE_DB = "write_db"  # يكتب في DB
    EXTERNAL_API = "external_api"  # يستدعي API خارجي (weather, satellite)
    NOTIFICATION = "notification"  # يرسل SMS/email/push
    ACTUATOR = "actuator"  # يشغّل/يوقف مضخّة/أجهزة (CRITICAL)


@dataclass(frozen=True)
class ToolContract:
    """
    التوصيف الرسمي لـtool. كل tool يجب أن يملك واحداً.

    Fields:
        tool_id: معرّف فريد (e.g. "weather.forecast")
        version: SemVer (e.g. "1.0.0")
        input_schema: JSON Schema للـinput
        output_schema: JSON Schema للـoutput
        side_effects: تصنيف side-effects (للـjournaling)
        timeout_ms: حدّ أقصى للتنفيذ
        deterministic: هل نفس الـinput ينتج نفس الـoutput دائماً؟
        required_capabilities: قائمة بالـcapabilities المطلوبة
        cost_estimate: تقدير تكلفة الاستدعاء (للـtoken budgeting)
        retry_policy: إن فشل، هل نُعيد المحاولة؟
        idempotent: هل الاستدعاء مرّتَين = استدعاء مرّة واحدة؟
        example_only: عقدٌ توضيحيّ بلا تنفيذ حقيقيّ — يُعرَض في الكتالوج موسوماً ولا يُنفَّذ
        available: هل للأداة تنفيذٌ حيّ قابل للاستدعاء؟ ``invoke`` يرفض ما ليس متاحاً
            قبل لمس التنفيذ، مهما حمل المستدعي من صلاحيّات.
    """

    tool_id: str
    version: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    side_effects: SideEffectClass
    timeout_ms: int = 5000
    deterministic: bool = True
    required_capabilities: list[str] = field(default_factory=list)
    cost_estimate_tokens: int = 0
    retry_policy: str = "exponential_backoff"
    max_retries: int = 3
    idempotent: bool = True
    example_only: bool = False
    available: bool = True

    def __post_init__(self):
        # Validation
        assert "/" not in self.tool_id, "tool_id لا يجب أن يحتوي /"
        assert self.timeout_ms > 0, "timeout_ms يجب أن يكون موجباً"
        if self.side_effects in (SideEffectClass.WRITE_DB, SideEffectClass.ACTUATOR):
            assert self.idempotent or self.max_retries == 0, (
                f"{self.tool_id}: write/actuator يجب أن يكون idempotent أو max_retries=0"
            )
        # مثالٌ لا يكون متاحاً أبداً: الإعلان المتناقض يُرفَض عند البناء لا عند الاستدعاء.
        if self.example_only and self.available:
            raise ValueError(f"{self.tool_id}: example_only tool cannot be available")

    @property
    def invocable(self) -> bool:
        return self.available and not self.example_only


@dataclass
class ToolExecutionResult:
    """نتيجة استدعاء tool."""

    tool_id: str
    invocation_id: str
    success: bool
    output: Any | None = None
    error: str | None = None
    duration_ms: int = 0
    timed_out: bool = False
    side_effects_recorded: bool = False


# ─── Registry ───────────────────────────────────────────────────


class ToolRegistry:
    """
    سجلّ الـtools الرسمي.
    Singleton-like — يُملأ عند bootstrap الـsupervisor-agent.
    """

    def __init__(self):
        self._contracts: dict[str, ToolContract] = {}
        self._implementations: dict[str, Callable] = {}

    def register(
        self,
        contract: ToolContract,
        implementation: Callable[..., Any],
    ) -> None:
        """يسجّل tool جديد + implementation."""
        if contract.tool_id in self._contracts:
            raise ValueError(f"tool {contract.tool_id} مسجّل مسبقاً")
        self._contracts[contract.tool_id] = contract
        self._implementations[contract.tool_id] = implementation
        logger.info(
            f"Tool registered: {contract.tool_id} v{contract.version} "
            f"({contract.side_effects.value})"
        )

    def get_contract(self, tool_id: str) -> ToolContract | None:
        return self._contracts.get(tool_id)

    def list_tools(self) -> list[str]:
        return sorted(self._contracts.keys())

    def list_invocable_tools(self) -> list[str]:
        """الأدوات ذات التنفيذ الحيّ فقط (لا أمثلة ولا غير متاحة)."""
        return sorted(tid for tid, c in self._contracts.items() if c.invocable)

    def list_by_side_effect(self, sec: SideEffectClass) -> list[str]:
        return [tid for tid, c in self._contracts.items() if c.side_effects == sec]

    async def invoke(
        self,
        tool_id: str,
        input_data: dict[str, Any],
        actor_capabilities: set[str],
        tenant_id: str | None = None,
        journal: ExecutionJournal | None = None,
        *,
        trace: list[str] | None = None,
        propagate_errors: bool = False,
    ) -> ToolExecutionResult:
        """
        يستدعي tool مع جميع الـenforcement:
          ١. تحقّق أنّ الـtool مسجّل
          ٢. تحقّق capabilities (least privilege)
          ٣. validate الـinput (basic shape check)
          ٤. enforce timeout
          ٥. record في الـjournal
          ٦. validate الـoutput
        """
        invocation_id = str(uuid.uuid4())
        if trace is not None:
            trace.append(invocation_id)
        contract = self._contracts.get(tool_id)

        # ١. tool exists?
        if not contract:
            if journal:
                await journal.record_denial(invocation_id, tool_id, "unregistered", tenant_id)
            return ToolExecutionResult(
                tool_id=tool_id,
                invocation_id=invocation_id,
                success=False,
                error=f"tool {tool_id} غير مسجّل",
            )

        # ١ب. example/unavailable — يُرفَض قبل الصلاحيّات وقبل التنفيذ: مثالٌ بلا تنفيذ حيّ لا
        # يصير «نجاحاً» (كانت `actuator.pump.start` تُعيد irrigation_event_id مُختلَقاً لمن يحمل
        # actuator.pump.control). AGENT-TOOL-REGISTRY-DUMMIES-01 / S-07.
        if not contract.invocable:
            kind = "example-only" if contract.example_only else "unavailable"
            err = f"tool {tool_id} is {kind}: no live implementation is wired; refusing to invoke"
            if journal:
                await journal.record_denial(invocation_id, tool_id, err, tenant_id)
            return ToolExecutionResult(
                tool_id=tool_id,
                invocation_id=invocation_id,
                success=False,
                error=err,
            )

        # ٢. capabilities check
        missing = set(contract.required_capabilities) - actor_capabilities
        if missing:
            err = f"capability denied: {sorted(missing)}"
            if journal:
                await journal.record_denial(invocation_id, tool_id, err, tenant_id)
            return ToolExecutionResult(
                tool_id=tool_id,
                invocation_id=invocation_id,
                success=False,
                error=err,
            )

        # ٣. input validation (basic — full JSON Schema لاحقاً)
        if (
            not isinstance(input_data, dict)
            or not self._validate_input(input_data, contract.input_schema)
            or ("tenant_id" in input_data and input_data["tenant_id"] != tenant_id)
        ):
            if journal:
                await journal.record_denial(invocation_id, tool_id, "invalid_input", tenant_id)
            return ToolExecutionResult(
                tool_id=tool_id,
                invocation_id=invocation_id,
                success=False,
                error="input لا يطابق الـschema",
            )

        # ٤. journal — قبل التنفيذ (للـreplay)
        if journal:
            await journal.record_start(
                invocation_id=invocation_id,
                tool_id=tool_id,
                input_data=input_data,
                actor_capabilities=sorted(actor_capabilities),
                tenant_id=tenant_id,
                contract_version=contract.version,
            )

        # ٥. invoke with timeout
        impl = self._implementations[tool_id]
        start = time.monotonic()
        try:
            output = await asyncio.wait_for(
                impl(**input_data),
                timeout=contract.timeout_ms / 1000.0,
            )
            duration_ms = int((time.monotonic() - start) * 1000)

            # ٦. output validation
            if not self._validate_output(output, contract.output_schema):
                err = "output لا يطابق الـschema"
                if journal:
                    await journal.record_complete(
                        invocation_id,
                        success=False,
                        error=err,
                        duration_ms=duration_ms,
                    )
                return ToolExecutionResult(
                    tool_id=tool_id,
                    invocation_id=invocation_id,
                    success=False,
                    error=err,
                    duration_ms=duration_ms,
                )

            # success
            if journal:
                await journal.record_complete(
                    invocation_id,
                    success=True,
                    output=output,
                    duration_ms=duration_ms,
                )
            return ToolExecutionResult(
                tool_id=tool_id,
                invocation_id=invocation_id,
                success=True,
                output=output,
                duration_ms=duration_ms,
                side_effects_recorded=journal is not None,
            )

        except TimeoutError:
            duration_ms = contract.timeout_ms
            err = f"timeout after {contract.timeout_ms}ms"
            if journal:
                await journal.record_complete(
                    invocation_id,
                    success=False,
                    error=err,
                    duration_ms=duration_ms,
                    timed_out=True,
                )
            if propagate_errors:
                raise
            return ToolExecutionResult(
                tool_id=tool_id,
                invocation_id=invocation_id,
                success=False,
                error=err,
                duration_ms=duration_ms,
                timed_out=True,
            )

        except (Exception, asyncio.CancelledError) as e:
            duration_ms = int((time.monotonic() - start) * 1000)
            # Provider messages can contain tokens, query text and signed URLs.
            err = type(e).__name__
            if journal:
                await journal.record_complete(
                    invocation_id,
                    success=False,
                    error=err,
                    duration_ms=duration_ms,
                )
            if propagate_errors or isinstance(e, asyncio.CancelledError):
                raise
            return ToolExecutionResult(
                tool_id=tool_id,
                invocation_id=invocation_id,
                success=False,
                error=err,
                duration_ms=duration_ms,
            )

    def _validate_input(self, data: Any, schema: dict[str, Any]) -> bool:
        """تحقّق أساسي من الـinput shape (للـMVP — JSON Schema كامل لاحقاً)."""
        if schema.get("type") == "object":
            if not isinstance(data, dict):
                return False
            required = schema.get("required", [])
            for key in required:
                if key not in data:
                    return False
            for key, spec in schema.get("properties", {}).items():
                if key not in data:
                    continue
                value = data[key]
                expected = spec.get("type")
                if expected == "string" and (
                    not isinstance(value, str) or len(value.strip()) < spec.get("minLength", 0)
                ):
                    return False
                if expected == "object" and not isinstance(value, dict):
                    return False
                if expected == "array" and not isinstance(value, list):
                    return False
        return True

    def _validate_output(self, output: Any, schema: dict[str, Any]) -> bool:
        """تحقّق أساسي من الـoutput."""
        return self._validate_input(output, schema)


# ─── Execution Journal (append-only) ─────────────────────────────


@dataclass
class JournalEntry:
    invocation_id: str
    tool_id: str
    event: str  # "start" | "complete" | "denial"
    timestamp: str
    tenant_id: str | None
    payload: dict[str, Any]


class ExecutionJournal:
    """Bounded process-local diagnostic history. Evict whole invocations only."""

    def __init__(self, max_invocations: int = 2048):
        if max_invocations < 1:
            raise ValueError("max_invocations must be positive")
        self._limit = max_invocations
        self._history: OrderedDict[str, list[JournalEntry]] = OrderedDict()
        self._lock = asyncio.Lock()

    async def _open(self, entry: JournalEntry):
        async with self._lock:
            if entry.invocation_id in self._history:
                raise ValueError("duplicate invocation")
            self._history[entry.invocation_id] = [entry]
            if len(self._history) > self._limit:
                self._history.popitem(last=False)

    async def record_start(
        self,
        invocation_id: str,
        tool_id: str,
        input_data: dict[str, Any],
        actor_capabilities: list[str],
        tenant_id: str | None,
        contract_version: str,
    ):
        # Never include a bearer or other bound context credentials in the digest.
        safe_input = {k: v for k, v in input_data.items() if k != "context"}
        await self._open(
            JournalEntry(
                invocation_id,
                tool_id,
                "start",
                _now_iso(),
                tenant_id,
                {
                    "input_hash": _hash_payload(safe_input),
                    "actor_capabilities": list(actor_capabilities),
                    "contract_version": contract_version,
                },
            )
        )

    async def record_complete(
        self,
        invocation_id: str,
        success: bool,
        output: Any = None,
        error: str | None = None,
        duration_ms: int = 0,
        timed_out: bool = False,
    ):
        async with self._lock:
            events = self._history.get(invocation_id)
            # A very slow request may have aged out. Never add an unscoped result.
            if not events or len(events) != 1 or events[0].event != "start":
                return
            first = events[0]
            events.append(
                JournalEntry(
                    invocation_id,
                    first.tool_id,
                    "complete",
                    _now_iso(),
                    first.tenant_id,
                    {
                        "success": success,
                        "error": error,
                        "duration_ms": duration_ms,
                        "timed_out": timed_out,
                        "output_hash": _hash_payload(output) if output is not None else None,
                    },
                )
            )

    async def record_denial(
        self,
        invocation_id: str,
        tool_id: str,
        reason: str,
        tenant_id: str | None,
    ):
        await self._open(
            JournalEntry(
                invocation_id, tool_id, "denial", _now_iso(), tenant_id, {"reason": reason}
            )
        )

    async def get_entries(self, tool_id: str | None = None) -> list[JournalEntry]:
        async with self._lock:
            return deepcopy(
                [
                    event
                    for events in self._history.values()
                    for event in events
                    if tool_id is None or event.tool_id == tool_id
                ]
            )

    async def replay(self, invocation_id: str) -> list[JournalEntry]:
        async with self._lock:
            return deepcopy(self._history.get(invocation_id, []))


# ─── Helpers ────────────────────────────────────────────────────


def _now_iso() -> str:
    from datetime import datetime

    return datetime.now(UTC).isoformat()


def _hash_payload(data: Any) -> str:
    """SHA-256 hash للـpayload (لا نخزّن البيانات الحسّاسة)."""
    if data is None:
        return ""
    try:
        s = json.dumps(data, sort_keys=True, default=str)
    except Exception:
        s = str(data)
    return hashlib.sha256(s.encode()).hexdigest()[:16]


# ─── Examples: عقودٌ توضيحيّة غير متاحة ───────────────────────────


def bootstrap_default_tools(registry: ToolRegistry) -> None:
    """يسجّل **أمثلة** عقود (لا أدوات حيّة) لتوضيح شكل الـcontract.

    الثلاثة ``example_only=True`` و``available=False``: تظهر في الكتالوج موسومةً كأمثلة،
    و``ToolRegistry.invoke`` يرفضها قبل لمس التنفيذ. ليس لأيّ منها تنفيذٌ حقيقيّ موصول
    عبر السجلّ. عقود المهارات الحية تُسجّل على حدة.
    """

    # 1. Weather forecast (pure, read-only)
    registry.register(
        ToolContract(
            tool_id="weather.forecast",
            version="1.0.0",
            description="جلب توقّعات الطقس لـ٧ أيّام",
            input_schema={
                "type": "object",
                "required": ["lat", "lng"],
                "properties": {
                    "lat": {"type": "number"},
                    "lng": {"type": "number"},
                    "days": {"type": "integer", "minimum": 1, "maximum": 14},
                },
            },
            output_schema={
                "type": "object",
                "required": ["forecast"],
                "properties": {
                    "forecast": {"type": "array"},
                },
            },
            side_effects=SideEffectClass.EXTERNAL_API,
            timeout_ms=5000,
            deterministic=False,  # weather يتغيّر
            required_capabilities=["weather.read"],
            idempotent=True,
            example_only=True,
            available=False,
        ),
        implementation=_dummy_weather_impl,
    )

    # 2. Pump start (ACTUATOR — حسّاس جدّاً)
    registry.register(
        ToolContract(
            tool_id="actuator.pump.start",
            version="1.0.0",
            description="تشغيل مضخّة الري",
            input_schema={
                "type": "object",
                "required": ["well_id", "duration_min"],
                "properties": {
                    "well_id": {"type": "string"},
                    "duration_min": {"type": "integer", "minimum": 1, "maximum": 480},
                },
            },
            output_schema={
                "type": "object",
                "required": ["irrigation_event_id"],
            },
            side_effects=SideEffectClass.ACTUATOR,
            timeout_ms=10000,
            deterministic=False,
            required_capabilities=["actuator.pump.control"],
            cost_estimate_tokens=0,
            max_retries=0,  # ⚠ لا retry للـactuators
            idempotent=False,
            example_only=True,
            available=False,
        ),
        implementation=_dummy_pump_impl,
    )

    # 3. NDVI authoritative observation read (no spectral computation)
    registry.register(
        ToolContract(
            tool_id="ndvi.read_observation",
            version="1.0.0",
            description="قراءة أحدث NDVI موثق من raster-service",
            input_schema={
                "type": "object",
                "required": ["field_id"],
            },
            output_schema={
                "type": "object",
                "required": ["ndvi_mean"],
            },
            side_effects=SideEffectClass.READ_DB,
            timeout_ms=30000,
            deterministic=True,
            required_capabilities=["ndvi.read"],
            example_only=True,
            available=False,
        ),
        implementation=_dummy_ndvi_impl,
    )


def _example_has_no_implementation(tool_id: str):
    """تنفيذ المثال: يرفض دائماً بدل اختلاق ناتج (دفاعٌ إضافيّ وراء رفض ``invoke``).

    كانت هذه تُعيد توقّعاً مُختلَقاً، وNDVI ثابتاً 0.65، و``irrigation_event_id`` مُختلَقاً
    (نجاح مشغّل زائف). لا ناتج بلا مصدر حيّ.
    """

    async def _impl(**_kwargs: Any) -> Any:
        raise RuntimeError(f"{tool_id} is an example contract with no live implementation")

    return _impl


_dummy_weather_impl = _example_has_no_implementation("weather.forecast")
_dummy_pump_impl = _example_has_no_implementation("actuator.pump.start")
_dummy_ndvi_impl = _example_has_no_implementation("ndvi.read_observation")
