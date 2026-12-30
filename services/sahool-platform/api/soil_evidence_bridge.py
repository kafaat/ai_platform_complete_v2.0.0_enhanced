"""ناشرُ المنصّة إلى حدّ التربة القانونيّ — أدلّةُ المختبر وقراءاتُ الحسّاسات.

Publish approved laboratory evidence to soil-service's canonical evidence boundary.

**ولماذا يسكن تحويلُ الحسّاس هنا لا في وحدةٍ جديدة:** الاتّجاهُ والحدُّ نفسُهما —
المنصّةُ تنشر إلى `soil-service` الذي يملك `soil_observations` ويكتبه وحدَه
(`docs/architecture/db_ownership.yml`). ووحدةٌ جديدة كانت تُنمّي عدّادَ وحدات
المنصّة (٦٨٠ ⇒ ٦٨١) فيحمرّ `platform_module_budget`؛ ورفعُ الأساس لتمريرِ شريحةٍ
هو ما تنهى عنه قاعدةُ الميزانيّات. فالموضعُ الصحيح وحدةٌ قائمةٌ تملك هذا الحدّ.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime
from typing import Any

import httpx

from shared.contracts.soil.observation import LAB_EC_PROPERTIES_BY_METHOD, PLATFORM_LAB_PROCEDURE

_ANALYTE_MAP = {
    "ph": ("ph", "1"),
    "ec_dsm": ("ec_unspecified", "dS/m"),
    "organic_matter_pct": ("organic_matter", "%"),
    "nitrogen_mg_kg": ("nitrogen", "mg/kg"),
    "phosphorus_mg_kg": ("phosphorus", "mg/kg"),
    "potassium_mg_kg": ("potassium", "mg/kg"),
    "cec_cmol_kg": ("cec", "cmol(+)/kg"),
    "calcium_carbonate_pct": ("calcium_carbonate", "%"),
    "clay_pct": ("clay", "%"),
    "sand_pct": ("sand", "%"),
    "silt_pct": ("silt", "%"),
    "texture": ("texture", None),
}


def _row_value(raw: Any) -> Any:
    """A stored ``value_json``: JSON text, or already decoded (a texture label stays a label)."""
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


def _lab_property(analyte: str, method: str | None) -> str:
    if analyte == "ec_dsm":
        return LAB_EC_PROPERTIES_BY_METHOD.get(method, "ec_unspecified")
    return _ANALYTE_MAP[analyte][0]


def stored_lab_publication_receipt(result_rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Recover committed analyte links even when the soil service is unreachable."""
    rows: dict[str, dict[str, Any]] = {}
    for row in result_rows:
        rows.setdefault(row["analyte"], row)  # same row choice as publish_soil_lab_evidence
    observations = {}
    results = {}
    for name in _ANALYTE_MAP:
        if name not in rows:
            continue
        row = rows[name]
        observation_id = row.get("published_observation_id")
        if not observation_id:
            return None  # An older publication may need its canonical links restored.
        prop = _lab_property(name, row.get("method_code"))
        observations[prop] = observation_id
        results[prop] = str(row["result_id"])
    if not observations:
        return None
    return {
        "status": "accepted",
        "replayed_from": "published_lab_results",
        "created": 0,
        "duplicates": len(observations),
        "observation_ids": list(observations.values()),
        "observation_by_analyte": observations,
        "result_by_canonical": results,
    }


def _sampled_on(sample: dict[str, Any]) -> str | None:
    """The day the soil was collected, by the platform's own rule: a sample without one is dated
    by its registration (``lab_store.soil_analyte_candidates``)."""
    day = sample.get("sampled_on") or sample.get("created_at")
    return str(day)[:10] if day else None


async def publish_soil_lab_evidence(
    *,
    tenant_id: str,
    field_id: str,
    sample: dict[str, Any],
    results: dict[str, Any],
    result_rows: list[dict[str, Any]] | None = None,
    correction_reason: str | None = None,
) -> dict[str, Any]:
    # Canonical default must match compose/service_proxy/field_intelligence_adapters
    # (sahool-soil-service:8000). The old "soil-service:8134" default was only masked
    # because SOIL_SERVICE_URL is always set in compose; unset, it dialed a dead host.
    base = os.getenv("SOIL_SERVICE_URL", "http://sahool-soil-service:8000").rstrip("/")
    token = (
        os.getenv("INTERNAL_SERVICE_TOKEN")
        or os.getenv("SOIL_SERVICE_TOKEN")
        or os.getenv("SAHOOL_AGENT_TOKEN")
    )
    if not token:
        raise RuntimeError(
            "INTERNAL_SERVICE_TOKEN/SOIL_SERVICE_TOKEN/SAHOOL_AGENT_TOKEN is required"
        )
    properties: dict[str, Any] = {}
    units: dict[str, str] = {}
    rows = {}
    for row in result_rows or []:
        rows.setdefault(row["analyte"], row)
    observed_by_property = {}
    methods_by_property = {}
    for source_name, (_, unit) in _ANALYTE_MAP.items():
        value = results.get(source_name)
        if value is not None:
            row = rows.get(source_name, {})
            method = row.get("method_code")
            canonical = _lab_property(source_name, method)
            if method:
                methods_by_property[canonical] = method
            if row:
                observed_by_property[canonical] = row["observed_at"].isoformat()
                # Publish the value of the row whose id is recorded, not another row's value.
                if row.get("value_json") is not None:
                    value = _row_value(row["value_json"])
            properties[canonical] = value
            if unit:
                units[canonical] = unit
    if not properties:
        raise RuntimeError("no publishable soil analytes")
    supersedes_observation_ids: dict[str, str] = {}
    result_by_canonical: dict[str, str] = {}
    for row in rows.values():
        if row.get("analyte") not in _ANALYTE_MAP:
            continue
        canonical = _lab_property(row["analyte"], row.get("method_code"))
        result_by_canonical[canonical] = str(row.get("result_id"))
        prior = row.get("supersedes_result_id")
        if prior:
            prior_observation = row.get("superseded_published_observation_id")
            if prior_observation:
                supersedes_observation_ids[canonical] = prior_observation
    depths = [sample.get("depth_cm_from"), sample.get("depth_cm_to")]
    if None in depths:  # 0-30 cm was written in its place, and read as the surface's
        raise RuntimeError("the sample's depth is not recorded")
    payload = {
        "source_type": "laboratory",
        "source_id": sample["sample_id"],
        "properties": properties,
        "observed_at": max(row["observed_at"] for row in result_rows).isoformat()
        if result_rows
        else None,
        # No top-level units: soil-service's canonical units win (the lab labels stay in
        # provenance). Legacy rows were stored with the canonical units too.
        "observed_at_by_property": observed_by_property,
        "method_by_property": methods_by_property,
        "depth_from_cm": float(depths[0]),
        "depth_to_cm": float(depths[1]),
        "approved": True,
        "procedure_id": PLATFORM_LAB_PROCEDURE,
        "supersedes_observation_ids": supersedes_observation_ids,
        "supersession_reason": correction_reason,
        "provenance": {
            "sample_id": sample["sample_id"],
            "sampled_on": _sampled_on(sample),
            "sampling_plan_id": sample.get("sampling_plan_id"),
            "sampling_origin": sample.get("sampling_origin"),
            "collected_position": {
                "latitude": sample.get("latitude"),
                "longitude": sample.get("longitude"),
            },
            "units": units,
            "workflow_status": "published",
            "observed_at_source": "laboratory_result",
        },
    }
    headers = {"X-Agent-Token": token, "X-Tenant-Id": tenant_id}
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(
            f"{base}/v1/fields/{field_id}/soil/evidence", json=payload, headers=headers
        )
    response.raise_for_status()
    receipt = response.json()
    ids = receipt.get("observation_ids")
    if (
        receipt.get("status") != "accepted"
        or not isinstance(ids, list)
        or len(ids) != len(properties)
        or any(not isinstance(i, str) or not i for i in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("incomplete soil-service receipt")
    receipt["observation_by_analyte"] = dict(zip(properties, ids, strict=True))
    receipt["result_by_canonical"] = result_by_canonical
    return receipt


#: الخصائصُ التي لها مستهلكٌ زراعيٌّ مقيسٌ يقرأ `soil_observations`. غيرُها يبقى نبضةَ
#: صحّةِ جهازٍ ولا يُحوَّل — فالتحويلُ بلا قارئٍ يصنع مساراً ثانياً ميّتاً.
AGRONOMIC_PROPERTIES = frozenset({"soil_moisture", "soil_temperature"})

_TIMEOUT_SECONDS = 8.0


def _token() -> str | None:
    return (
        os.getenv("INTERNAL_SERVICE_TOKEN")
        or os.getenv("SOIL_SERVICE_TOKEN")
        or os.getenv("SAHOOL_AGENT_TOKEN")
    )


#: ثقةُ قراءةٍ غيرِ معايَرة — **القيمةُ نفسُها** التي يكتبها المسارُ الموروث
#: (`soil-service/routers/readings.py`، `confidence=0.65` مع `uncalibrated`). كان الجسرُ لا
#: يرسل ثقةً فيُطبَّق افتراضُ العقد `1.0` (`shared/contracts/soil/observation.py`) على قراءةٍ
#: يُنزلها العقدُ نفسُه إلى `uncalibrated` — قراءةٌ «غيرُ معايَرة بثقةٍ تامّة».
UNCALIBRATED_SENSOR_CONFIDENCE = 0.65


def _depth_token(value: float | None) -> str:
    if value is None:
        return ""
    if value == 0:
        return "0"
    # Preserve the original compact spelling when lossless.
    token = format(float(value), "g")
    return token if float(token) == value else repr(float(value))


def idempotency_key(
    *,
    device_id: str,
    property_name: str,
    observed_at: datetime,
    depth_from_cm: float | None = None,
    depth_to_cm: float | None = None,
    channel_id: str | None = None,
    message_id: str | None = None,
) -> str:
    """مفتاحٌ مشتقٌّ من هويّة القراءة — فإعادةُ الدفع لا تُضاعِف ملاحظة.

    مبنيٌّ على (الجهاز · الخاصّيّة · لحظةُ القياس) لا على وقت الوصول: دفعتان لقراءةٍ
    واحدة تحملان اللحظةَ نفسَها، ومفتاحٌ من `now()` كان سيجعلهما ملاحظتَين.

    **والعمقُ جزءٌ من الهويّة حين يُعرَف:** مسبارٌ متعدّدُ الأعماق يُبلغ قراءاتِه في لحظةٍ
    واحدة، وبلا عمقٍ في المفتاح كانت الثانيةُ «مكرّرةً» للأولى فتُسقَط. قراءةٌ بلا عمقٍ
    تحتفظ بمفتاحها القديم حرفيّاً (توافقٌ رجعيّ: إعادةُ دفعها لا تُنشئ ملاحظةً ثانية).

    ``message_id`` (معرّفُ رسالةِ الجهاز) يحلّ محلّ اللحظة حين يُمرَّر: قراءةٌ بلا وقتٍ مُعلَن
    لحظتُها وقتُ الوصول، فكلُّ إعادةٍ كانت تصكّ مفتاحاً جديداً. **ولا يُمرَّر حين يُعلِن الجهازُ
    الوقت** (``build_observation``): المفتاحُ الزمنيّ مستقرٌّ أصلاً، ويُطابِق مفتاحَ الردم
    (``scripts/soil/reconcile_historical.py``) المشتقَّ من ``device_telemetry`` للقراءات القديمة.
    """
    # Length-independent escaping prevents a message suffix from posing
    # as a depth or channel component.
    if message_id:
        message_id = message_id.replace("%", "%25").replace("|", "%7C")
        raw = f"{device_id}|{property_name}|msg={message_id}"
    else:
        raw = f"{device_id}|{property_name}|{observed_at.astimezone(UTC).isoformat()}"
    if depth_from_cm is not None or depth_to_cm is not None:
        raw += f"|depth={_depth_token(depth_from_cm)}-{_depth_token(depth_to_cm)}"
    if channel_id is not None:
        raw += f"|channel={channel_id}"
    return f"dev_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:48]}"


#: Marks a stored reading whose identity another value already took. It is evidence of a conflict,
#: never the key of an observation: ``scripts/soil/reconcile_historical.py`` leaves it out.
CONFLICT_KEY_PREFIX = "dup_"


def conflict_key(key: str, digest: str) -> str:
    """One name for one conflicting reading, so that its repeats are stored once."""
    return CONFLICT_KEY_PREFIX + hashlib.sha256(f"{key}|{digest}".encode()).hexdigest()[:48]


def build_observation(
    *,
    tenant_id: str,
    field_id: str,
    device_id: str,
    property_name: str,
    value: Any,
    unit: str | None,
    observed_at: datetime,
    depth_from_cm: float | None = None,
    depth_to_cm: float | None = None,
    calibration_id: str | None = None,
    channel_id: str | None = None,
    message_id: str | None = None,
    telemetry_received_at: datetime | None = None,
    observed_at_declared: bool = True,
    quality_flags: list[str] | None = None,
) -> dict[str, Any]:
    """جسمُ الملاحظة كما يقبله عقدُ المالك — بلا حقلٍ يُعلِن ما لم يُقَس.

    ``observed_at_declared=False`` يعني أنّ اللحظةَ وقتُ وصولٍ عيّنه الخادم: يُقال في الأثر،
    ويصير ``message_id`` (إن وُجد) هويّةَ المفتاح بدلها.

    يضع العقد رطوبة التربة تلقائياً في فئة ``uncalibrated``، ونعيّنها صراحةً لحرارة
    التربة لأنّ العقد يفترض قبول الحرارة عند غياب الجودة. معرّف المعايرة القادم من
    الجهاز يبقى مرجعاً يحتاج إلى تحقّق المالك. ويُرسَل العمق فقط عند إعلانه.
    """
    body: dict[str, Any] = {
        "tenant_id": tenant_id,
        "field_id": field_id,
        "property": property_name,
        "value": value,
        "unit": unit,
        "observed_at": observed_at.astimezone(UTC).isoformat(),
        "source_type": "sensor",
        "source_id": device_id,
        "confidence": UNCALIBRATED_SENSOR_CONFIDENCE,
        "idempotency_key": idempotency_key(
            device_id=device_id,
            property_name=property_name,
            observed_at=observed_at,
            depth_from_cm=depth_from_cm,
            depth_to_cm=depth_to_cm,
            channel_id=channel_id,
            message_id=None if observed_at_declared else message_id,
        ),
        "provenance": {"ingest_path": "platform.devices.telemetry", "device_id": device_id},
    }
    if property_name == "soil_temperature":
        body["quality_status"] = "uncalibrated"
    body["provenance"]["depth_declared"] = depth_from_cm is not None and depth_to_cm is not None
    if telemetry_received_at is not None:
        body["provenance"]["telemetry_received_at"] = telemetry_received_at.astimezone(
            UTC
        ).isoformat()
    if channel_id is not None:
        body["provenance"]["channel_id"] = channel_id
    if not observed_at_declared:
        body["provenance"]["observed_at_source"] = "server_receipt"
    if message_id:
        body["provenance"]["message_id"] = message_id
    if quality_flags:
        body["quality_flags"] = list(quality_flags)
    if depth_from_cm is not None:
        body["depth_from_cm"] = float(depth_from_cm)
    if depth_to_cm is not None:
        body["depth_to_cm"] = float(depth_to_cm)
    if calibration_id is not None:
        body["calibration_id"] = calibration_id
    return body


async def forward_observation(
    *,
    tenant_id: str,
    field_id: str,
    device_id: str,
    property_name: str,
    value: Any,
    unit: str | None,
    observed_at: datetime,
    depth_from_cm: float | None = None,
    depth_to_cm: float | None = None,
    calibration_id: str | None = None,
    channel_id: str | None = None,
    message_id: str | None = None,
    telemetry_received_at: datetime | None = None,
    observed_at_declared: bool = True,
    quality_flags: list[str] | None = None,
) -> dict[str, Any]:
    """يُحوّل القراءةَ إلى مالكها ويُعيد نتيجةً **مُسمّاة** لا منطقيّةً عارية.

    الردُّ يحمل `reached` و`reason`؛ و`reason` يظهر في ردّ النقطة كي يعلم الدافعُ
    أنّ قراءتَه لم تبلغ قراراً — وهو ما كان غائباً فصار الصمتُ نجاحاً.
    """
    if property_name == "soil_temperature":
        from core.measurement_catalog import normalize_values

        # Keep the raw ping in device_telemetry. Never infer a temperature unit or
        # send an impossible value into the soil owner's profile projection.
        if unit not in ("degC", "°C"):
            return {"reached": False, "reason": "soil_temperature_unit_required"}
        try:
            normalize_values("S2", {"value": value})
        except (ValueError, OverflowError):
            return {"reached": False, "reason": "soil_temperature_invalid"}
    token = _token()
    if not token:
        return {"reached": False, "reason": "service_token_unset"}

    base = os.getenv("SOIL_SERVICE_URL", "http://sahool-soil-service:8000").rstrip("/")
    body = build_observation(
        tenant_id=tenant_id,
        field_id=field_id,
        device_id=device_id,
        property_name=property_name,
        value=value,
        unit=unit,
        observed_at=observed_at,
        depth_from_cm=depth_from_cm,
        depth_to_cm=depth_to_cm,
        calibration_id=calibration_id,
        channel_id=channel_id,
        message_id=message_id,
        telemetry_received_at=telemetry_received_at,
        observed_at_declared=observed_at_declared,
        quality_flags=quality_flags,
    )
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            response = await client.post(
                f"{base}/v1/soil/observations",
                headers={"X-Agent-Token": token, "X-Tenant-Id": tenant_id},
                json=body,
            )
    except httpx.HTTPError as exc:
        return {"reached": False, "reason": f"transport_error:{type(exc).__name__}"}

    if response.status_code not in (200, 201):
        return {"reached": False, "reason": f"owner_rejected:{response.status_code}"}
    try:
        payload = response.json()
    except ValueError:
        return {"reached": False, "reason": "owner_response_not_json"}
    if not isinstance(payload, dict):
        return {"reached": False, "reason": "owner_response_not_object"}
    return {
        "reached": True,
        "status": payload.get("status"),
        "observation_id": payload.get("observation_id"),
    }
