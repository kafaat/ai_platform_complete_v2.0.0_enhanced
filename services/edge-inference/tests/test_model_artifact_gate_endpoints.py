"""نقاطُ النهاية خلف بوّابة الهويّة — `EDGE-MODEL-ARTIFACT-INTEGRITY-01`.

المنطقُ الصرف مقيسٌ في `tests_v9/test_edge_model_artifact_integrity.py`. هنا يُقاس
أنّ **الاستدلالَ نفسَه** يقف عند البصمة (لا `/capabilities` وحدَها)، وأنّ 422/None
تبلغ العميلَ فعلاً عبر FastAPI.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[3]
EDGE = ROOT / "services" / "edge-inference"
_HEADERS = {"X-Agent-Token": "test-agent-token"}
_EDGE_KEY = "w0-07-edge-assertion-key-0123456789abcdef"
_TENANT_B = "22222222-2222-2222-2222-222222222222"


def _signed(path: str, tenant: str = _TENANT_B, service: str = "video-processor", key=_EDGE_KEY):
    """Agent token + a tenant assertion for ``path`` (W0-07)."""
    from shared.security.tenant_assertion_headers import tenant_assertion_headers

    return {
        **_HEADERS,
        **tenant_assertion_headers(
            key=key, key_id="current", service=service, tenant_id=tenant, method="POST", path=path
        ),
    }


def _load_edge(monkeypatch, tmp_path, *, approve: bool):
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "test-agent-token")
    monkeypatch.setenv("EDGE_DEVICE_ID", "edge-unit-device")
    monkeypatch.setenv("EDGE_SYNC_DIR", str(tmp_path / "sync"))
    monkeypatch.setenv("OFFLINE_MODE", "true")
    monkeypatch.setenv("EDGE_TENANT_ASSERTION_KEY", _EDGE_KEY)
    monkeypatch.delenv("EDGE_INFERENCE_ALLOWED_CALLERS", raising=False)
    for key in ("PEST_MODEL_BUNDLE_MANIFEST", "YIELD_MODEL_BUNDLE_MANIFEST", "PEST_LABELS_PATH"):
        monkeypatch.delenv(key, raising=False)
    pest = tmp_path / "pest_detector_int8.onnx"
    yld = tmp_path / "yield_estimator_int8.onnx"
    pest.write_bytes(b"pest-bytes")
    yld.write_bytes(b"yield-bytes")
    monkeypatch.setenv("PEST_MODEL_PATH", str(pest))
    monkeypatch.setenv("YIELD_MODEL_PATH", str(yld))
    if approve:
        monkeypatch.setenv("PEST_MODEL_SHA256", hashlib.sha256(b"pest-bytes").hexdigest())
        monkeypatch.setenv("YIELD_MODEL_SHA256", hashlib.sha256(b"yield-bytes").hexdigest())
    else:
        monkeypatch.delenv("PEST_MODEL_SHA256", raising=False)
        monkeypatch.delenv("YIELD_MODEL_SHA256", raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    monkeypatch.syspath_prepend(str(EDGE))
    from models import model_bundle

    monkeypatch.setattr(
        model_bundle,
        "open_session",
        lambda weights, _device: _FakeOnnxSession(
            _manifest_len(), yield_kg_ha=2500.0 if weights == b"yield-bytes" else None
        ),
    )
    spec = importlib.util.spec_from_file_location("edge_inference_main_gate_test", EDGE / "main.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _StubDetector:
    version = "stub"

    def predict(self, image_bytes, confidence_threshold=0.6):
        return [
            {
                "class_name": "aphid",
                "arabic_name": "منّ",
                "confidence": 0.95,
                "bbox": {"x1": 0.1},
                "affected_crops": ["wheat"],
                "action_policy": "observation_only",
                "severity": "medium",
            }
        ]


class _StubEstimator:
    def __init__(self, prediction=None, error=None):
        self._prediction = prediction
        self._error = error

    def extract_features(self, image_bytes):
        return {"greenness": 0.5}

    def predict_yield(self, features, crop, growth_stage):
        if self._error is not None:
            raise self._error
        return self._prediction


def test_inference_refuses_an_unapproved_model_even_though_the_file_exists(monkeypatch, tmp_path):
    """الملفُّ موجود، الكاشفُ كان سيُحمِّله بالمسار — البوّابةُ تقف قبله."""
    module = _load_edge(monkeypatch, tmp_path, approve=False)
    monkeypatch.setattr(module, "get_pest_detector", lambda _bundle: _StubDetector())
    client = TestClient(module.app)
    response = client.post(
        "/v1/inference/pest-detect",
        data={"field_id": "field-unit"},
        files={"file": ("leaf.jpg", io.BytesIO(b"\xff\xd8\xff"), "image/jpeg")},
        headers=_HEADERS,
    )
    assert response.status_code == 503
    assert response.json()["detail"]["reason"] == "model_sha256_missing_or_invalid"


def test_an_approved_model_detects_and_the_alert_does_not_prescribe(monkeypatch, tmp_path):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    monkeypatch.setattr(module, "get_pest_detector", lambda _bundle: _StubDetector())
    client = TestClient(module.app)
    response = client.post(
        "/v1/inference/pest-detect",
        data={"field_id": "field-unit"},
        files={"file": ("leaf.jpg", io.BytesIO(b"\xff\xd8\xff"), "image/jpeg")},
        headers=_HEADERS,
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["detections"][0]["action_policy"] == "observation_only"
    assert "recommended_action" not in payload["detections"][0]
    assert "الإجراء المقترح" not in payload["alert_ar"]


class _AbstainingDetector(_StubDetector):
    def predict(self, image_bytes, confidence_threshold=0.6):
        return [
            {
                "class_name": "unknown",
                "abstain": True,
                "taxonomy_code": None,
                "confidence": 0.9,
                "affected_crops": [],
                "action_policy": "abstain",
            }
        ]


def _detect(module, crop=None):
    client = TestClient(module.app)
    data = {} if crop is None else {"crop": crop}
    response = client.post(
        "/v1/inference/pest-detect",
        data=data,
        files={"file": ("leaf.jpg", io.BytesIO(b"\xff\xd8\xff"), "image/jpeg")},
        headers=_HEADERS,
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_a_pest_the_requested_crop_cannot_host_is_flagged_and_raises_no_alert(
    monkeypatch, tmp_path
):
    """The request's crop never reached the detector: aphid (wheat) at 0.95 came back for a
    coffee field with a high-confidence alert. Now each detection says its crop scope."""
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    monkeypatch.setattr(module, "get_pest_detector", lambda _bundle: _StubDetector())

    coffee = _detect(module, crop="coffee")
    assert coffee["detections"][0]["crop_scope"] == "out_of_scope"
    assert coffee["alert_ar"] is None
    wheat = _detect(module, crop="wheat")
    assert wheat["detections"][0]["crop_scope"] == "in_scope"
    assert wheat["alert_ar"] and "منّ" in wheat["alert_ar"]
    unspecified = _detect(module)
    assert unspecified["detections"][0]["crop_scope"] == "unknown"
    assert unspecified["alert_ar"]


def test_an_abstain_class_is_an_abstention_not_a_detection(monkeypatch, tmp_path):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    monkeypatch.setattr(module, "get_pest_detector", lambda _bundle: _AbstainingDetector())
    out = _detect(module, crop="wheat")
    assert out["detections"] == [] and out["abstained"] is True
    assert out["abstentions"][0]["class_name"] == "unknown"
    assert out["abstentions"][0]["crop_scope"] == "not_applicable"
    assert out["alert_ar"] is None


def test_empty_yield_features_are_a_422_not_a_zero_and_not_a_500(monkeypatch, tmp_path):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    monkeypatch.setattr(
        module,
        "get_yield_estimator",
        lambda _bundle: _StubEstimator(error=ValueError("yield_features_missing")),
    )
    client = TestClient(module.app)
    response = client.post(
        "/v1/inference/yield-estimate",
        files=[("files", ("a.jpg", io.BytesIO(b"\xff\xd8\xff"), "image/jpeg"))],
        data={"image_count": "1", "field_id": "field-unit"},
        headers=_HEADERS,
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "yield_features_invalid_or_empty"


def test_yield_without_a_model_interval_publishes_none_and_the_limitation(monkeypatch, tmp_path):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    monkeypatch.setattr(
        module,
        "get_yield_estimator",
        lambda _bundle: _StubEstimator(
            prediction={"yield_kg_ha": 2500.0, "biomass_proxy": 0.4, "plant_count": 12}
        ),
    )
    client = TestClient(module.app)
    response = client.post(
        "/v1/inference/yield-estimate",
        files=[("files", ("a.jpg", io.BytesIO(b"\xff\xd8\xff"), "image/jpeg"))],
        data={"image_count": "1", "field_id": "field-unit"},
        headers=_HEADERS,
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["estimated_yield_kg_ha"] == 2500.0
    assert payload["confidence_interval"] is None
    assert payload["limitations"] == [
        "plant_count_not_measured",
        "yield_uncertainty_not_calibrated",
    ]
    assert payload["plant_count_estimate"] is None  # the 12 is the picture's contrast, no count


def _queued(tmp_path) -> list[Path]:
    return sorted((tmp_path / "sync").glob("*.json"))


def test_pest_detect_without_a_field_detects_but_never_queues_a_sync(monkeypatch, tmp_path):
    """إطارُ بثٍّ غير مربوط بحقل: كان video-processor يُرسِل field_id="stream" فتُزامَن
    نتيجةٌ تردّ عليها المنصّة 404 وتُعاد محاولتها بلا نهاية. بلا field_id ⇒ لا مزامنة."""
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    monkeypatch.setattr(module, "get_pest_detector", lambda _bundle: _StubDetector())
    client = TestClient(module.app)
    response = client.post(
        "/v1/inference/pest-detect",
        files={"file": ("frame.jpg", io.BytesIO(b"\xff\xd8\xff"), "image/jpeg")},
        headers=_HEADERS,
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["sync_status"] == "not_synced_no_field"
    assert payload["field_id"] is None
    assert payload["crop"] is None
    assert payload["detections"][0]["class_name"] == "aphid"
    assert _queued(tmp_path) == []


def test_pest_detect_does_not_invent_a_crop_for_a_bound_field(monkeypatch, tmp_path):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    monkeypatch.setattr(module, "get_pest_detector", lambda _bundle: _StubDetector())
    client = TestClient(module.app)
    response = client.post(
        "/v1/inference/pest-detect",
        data={"field_id": "field-unit"},
        files={"file": ("frame.jpg", io.BytesIO(b"\xff\xd8\xff"), "image/jpeg")},
        headers=_signed("/v1/inference/pest-detect"),
    )
    assert response.status_code == 200
    assert response.json()["crop"] is None
    assert response.json()["sync_status"] == "queued"
    [queued] = _queued(tmp_path)
    assert '"field_id": "field-unit"' in queued.read_text(encoding="utf-8")


def _png(width: int, height: int) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    image = Image.new("1", (width, height), 0)
    image.paste(1, (0, 0, (width + 1) // 2, height))  # half white: a picture of something
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _one_colour(value, noise=0):
    from PIL import Image

    image = Image.new("RGB", (64, 48), (value,) * 3)
    if noise:
        image.paste((value + noise,) * 3, (0, 0, 32, 48))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


class _DecodingDetector(_StubDetector):
    """يفكّ الصورة بالمسار الحقيقيّ للكاشف قبل الكشف الوهميّ."""

    def predict(self, image_bytes, confidence_threshold=0.6):
        from models.pest_detector import decode_rgb

        decode_rgb(image_bytes)
        return super().predict(image_bytes, confidence_threshold)


class _DecodingEstimator(_StubEstimator):
    def extract_features(self, image_bytes):
        from models.yield_estimator import decode_rgb

        decode_rgb(image_bytes)
        return super().extract_features(image_bytes)


def test_pixel_cap_is_a_413_on_both_inference_endpoints(monkeypatch, tmp_path):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    monkeypatch.setenv("EDGE_MAX_IMAGE_PIXELS", "10000")
    monkeypatch.setattr(module, "get_pest_detector", lambda _bundle: _DecodingDetector())
    monkeypatch.setattr(
        module,
        "get_yield_estimator",
        lambda _bundle: _DecodingEstimator(prediction={"yield_kg_ha": 1.0}),
    )
    client = TestClient(module.app)
    big = _png(200, 100)  # 20 000 px
    pest = client.post(
        "/v1/inference/pest-detect",
        data={"field_id": "field-unit"},
        files={"file": ("a.png", io.BytesIO(big), "image/png")},
        headers=_HEADERS,
    )
    yld = client.post(
        "/v1/inference/yield-estimate",
        files=[("files", ("a.png", io.BytesIO(big), "image/png"))],
        data={"image_count": "1", "field_id": "field-unit"},
        headers=_HEADERS,
    )
    assert pest.status_code == 413
    assert yld.status_code == 413


def test_uploads_are_read_with_a_size_bound_not_whole(monkeypatch, tmp_path):
    from starlette.datastructures import UploadFile

    module = _load_edge(monkeypatch, tmp_path, approve=True)
    monkeypatch.setattr(module, "get_pest_detector", lambda _bundle: _StubDetector())
    monkeypatch.setattr(
        module,
        "get_yield_estimator",
        lambda _bundle: _StubEstimator(prediction={"yield_kg_ha": 1.0}),
    )
    sizes: list[int] = []
    original = UploadFile.read

    async def _recording_read(self, size: int = -1):
        sizes.append(size)
        return await original(self, size)

    monkeypatch.setattr(UploadFile, "read", _recording_read)
    client = TestClient(module.app)
    client.post(
        "/v1/inference/pest-detect",
        data={"field_id": "field-unit"},
        files={"file": ("a.jpg", io.BytesIO(b"\xff\xd8\xff"), "image/jpeg")},
        headers=_HEADERS,
    )
    client.post(
        "/v1/inference/yield-estimate",
        files=[("files", ("a.jpg", io.BytesIO(b"\xff\xd8\xff"), "image/jpeg"))],
        data={"image_count": "1", "field_id": "field-unit"},
        headers=_HEADERS,
    )
    assert len(sizes) == 2
    assert all(0 < size <= 10 * 1024 * 1024 + 1 for size in sizes)


def test_a_synced_detection_carries_the_gate_artifact_sha_and_the_input_digest(
    monkeypatch, tmp_path
):
    """نسبُ الكشف: البصمةُ المُزامَنة هي **حكمُ البوّابة** (بايتات المصنوعة المثبَّتة)،
    وبصمةُ المدخل بايتاتُ الصورة المرفوعة — لا قيمةُ بيئةٍ ولا «معايَر» مُدّعى."""
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    monkeypatch.setattr(module, "get_pest_detector", lambda _bundle: _StubDetector())
    image = b"\xff\xd8\xff-leaf"
    client = TestClient(module.app)
    response = client.post(
        "/v1/inference/pest-detect",
        data={"field_id": "field-unit", "confidence_threshold": "0.7"},
        files={"file": ("leaf.jpg", io.BytesIO(image), "image/jpeg")},
        headers=_signed("/v1/inference/pest-detect"),
    )
    assert response.status_code == 200
    gate_sha = module._model_capability("pest_detector_int8.onnx")["actual_sha256"]
    assert gate_sha == hashlib.sha256(b"pest-bytes").hexdigest()
    [queued] = _queued(tmp_path)
    provenance = json.loads(queued.read_text(encoding="utf-8"))["data"]["provenance"]
    assert provenance["artifact_sha256"] == gate_sha
    assert len(provenance["bundle_sha256"]) == 64
    assert provenance["input_sha256"] == hashlib.sha256(image).hexdigest()
    assert provenance["model_id"] == "pest_detector_int8.onnx"
    assert provenance["model_version"] == "stub"
    assert provenance["threshold"] == 0.7
    assert provenance["calibrated"] is False
    assert response.json()["provenance"] == provenance


# ── W0-07 (scout-1) and W0-08 (scout-2) ─────────────────────────────────────────────────────


def _pest(client, headers, field_id="field-unit", image=b"\xff\xd8\xff"):
    return client.post(
        "/v1/inference/pest-detect",
        data={"field_id": field_id},
        files={"file": ("leaf.jpg", io.BytesIO(image), "image/jpeg")},
        headers=headers,
    )


def test_a_bound_detection_is_queued_under_the_tenant_its_caller_signed(monkeypatch, tmp_path):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    monkeypatch.setattr(module, "get_pest_detector", lambda _bundle: _StubDetector())
    client = TestClient(module.app)
    response = _pest(client, _signed("/v1/inference/pest-detect"))
    assert response.status_code == 200, response.text
    assert response.json()["sync_status"] == "queued", response.json()
    [queued] = _queued(tmp_path)
    envelope = json.loads(queued.read_text(encoding="utf-8"))
    assert envelope["tenant_id"] == _TENANT_B, envelope
    assert envelope["field_id"] == "field-unit", envelope


def test_a_bound_detection_without_a_tenant_assertion_is_returned_not_synced(monkeypatch, tmp_path):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    monkeypatch.setattr(module, "get_pest_detector", lambda _bundle: _StubDetector())
    client = TestClient(module.app)
    response = _pest(client, _HEADERS)
    assert response.status_code == 200, response.text
    assert response.json()["sync_status"] == "not_synced_no_tenant", response.json()
    assert response.json()["detections"], "the detection itself is still returned"
    assert _queued(tmp_path) == [], "nothing may be queued for an unverified tenant"


def test_a_wrong_or_foreign_tenant_assertion_is_refused(monkeypatch, tmp_path):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    monkeypatch.setattr(module, "get_pest_detector", lambda _bundle: _StubDetector())
    client = TestClient(module.app)
    wrong_key = _pest(client, _signed("/v1/inference/pest-detect", key="x" * 40))
    assert wrong_key.status_code == 403, wrong_key.text
    other_route = _pest(client, _signed("/v1/inference/yield-estimate"))
    assert other_route.status_code == 403, other_route.text
    stranger = _pest(client, _signed("/v1/inference/pest-detect", service="raster"))
    assert stranger.status_code == 403, stranger.text
    forged = {**_signed("/v1/inference/pest-detect"), "X-Tenant-Id": "someone-else"}
    assert _pest(client, forged).status_code == 403, "tenant header swapped after signing"
    assert _queued(tmp_path) == [], "a refused request queued a result"


def test_missing_device_identity_returns_the_detection_instead_of_503(monkeypatch, tmp_path):
    """W0-08: inference ran; an unset EDGE_DEVICE_ID used to turn it into a 503 and drop it."""
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    monkeypatch.delenv("EDGE_DEVICE_ID")
    monkeypatch.setattr(module, "get_pest_detector", lambda _bundle: _StubDetector())
    client = TestClient(module.app)
    response = _pest(client, _signed("/v1/inference/pest-detect"))
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["sync_status"] == "not_synced_identity", payload
    assert payload["detections"][0]["class_name"] == "aphid", payload
    assert _queued(tmp_path) == [], "an observation without a device identity was queued"


def _online_edge_whose_platform_answers(monkeypatch, tmp_path, status_code: int):
    """An online edge whose platform hop raises HTTP ``status_code`` (no network)."""
    import httpx

    module = _load_edge(monkeypatch, tmp_path, approve=True)
    monkeypatch.setattr(module, "OFFLINE_MODE", False)
    monkeypatch.setattr(module, "get_pest_detector", lambda _bundle: _StubDetector())
    sync = module.get_sync_service()

    async def _refused(_client, _item):
        request = httpx.Request("POST", "https://platform.invalid/v1/edge/sync")
        response = httpx.Response(status_code, request=request)
        raise httpx.HTTPStatusError("refused", request=request, response=response)

    monkeypatch.setattr(sync, "_send", _refused)
    return module, sync


@pytest.mark.parametrize("status_code", [400, 404, 409, 422])
def test_a_permanent_platform_rejection_is_reported_rejected_not_queued(
    monkeypatch, tmp_path, status_code
):
    """R3 RS-EDGE-01: the rejected envelope goes to dead-letter, which process_queue never
    retries; answering ``queued`` told the caller it would still be synced."""
    module, sync = _online_edge_whose_platform_answers(monkeypatch, tmp_path, status_code)
    client = TestClient(module.app)
    response = _pest(client, _signed("/v1/inference/pest-detect"))
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["sync_status"] == "rejected", payload
    assert payload["sync_rejection"] == {"http_status": status_code, "disposition": "dead_letter"}
    assert _queued(tmp_path) == [], "a rejected envelope is still in the retry queue"
    assert sync.dead_letter_size() == 1
    health = client.get("/healthz").json()
    assert health["queue_size"] == 0
    assert health["dead_letter_size"] == 1
    assert health["sync_review_required"] is True
    retried = []

    async def _record_send(_client, item):
        retried.append(item)

    monkeypatch.setattr(sync, "_send", _record_send)
    retriggered = client.post("/v1/sync/trigger", headers=_HEADERS)
    assert retriggered.status_code == 200
    assert retriggered.json()["synced_items"] == 0
    assert retriggered.json()["dead_letter_size"] == 1
    assert retriggered.json()["sync_review_required"] is True
    assert retried == [], "a manual queue trigger automatically resent a permanent rejection"


def test_a_transient_platform_failure_is_still_reported_queued(monkeypatch, tmp_path):
    module, sync = _online_edge_whose_platform_answers(monkeypatch, tmp_path, 503)
    client = TestClient(module.app)
    response = _pest(client, _signed("/v1/inference/pest-detect"))
    assert response.status_code == 200, response.text
    assert response.json()["sync_status"] == "queued", response.json()
    assert "sync_rejection" not in response.json()
    assert len(_queued(tmp_path)) == 1, "a retryable failure must stay in the retry queue"
    assert sync.dead_letter_size() == 0
    health = client.get("/healthz").json()
    assert health["queue_size"] == 1
    assert health["dead_letter_size"] == 0
    assert health["sync_review_required"] is False
    recovered = []

    async def _accepted(_client, item):
        recovered.append(item)

    monkeypatch.setattr(sync, "_send", _accepted)
    done = client.post("/v1/sync/trigger", headers=_HEADERS).json()
    assert done["synced_items"] == 1
    assert done["remaining_queue"] == done["dead_letter_size"] == 0
    assert done["sync_review_required"] is False
    assert len(recovered) == 1


@pytest.mark.parametrize("status_code", [400, 404, 409, 422, 503])
def test_yield_sync_reports_the_same_rejection_or_retry_contract(
    monkeypatch, tmp_path, status_code
):
    module, _sync = _online_edge_whose_platform_answers(monkeypatch, tmp_path, status_code)
    monkeypatch.setattr(
        module, "get_yield_estimator", lambda _bundle: _StubEstimator({"yield_kg_ha": 2500.0})
    )
    client = TestClient(module.app)
    response = client.post(
        "/v1/inference/yield-estimate",
        files=[("files", ("leaf.jpg", io.BytesIO(b"\xff\xd8\xff"), "image/jpeg"))],
        data={"image_count": "1", "field_id": "field-unit", "crop": "wheat"},
        headers=_signed("/v1/inference/yield-estimate"),
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    health = client.get("/healthz").json()
    rejected = status_code != 503
    assert payload["sync_status"] == ("rejected" if rejected else "queued")
    if rejected:
        assert payload["sync_rejection"] == {
            "http_status": status_code,
            "disposition": "dead_letter",
        }
    else:
        assert "sync_rejection" not in payload
    assert health["queue_size"] == (0 if rejected else 1)
    assert health["dead_letter_size"] == (1 if rejected else 0)
    assert health["sync_review_required"] is rejected


def test_health_reports_retry_and_dead_letter_counts_separately_even_offline(monkeypatch, tmp_path):
    module, sync = _online_edge_whose_platform_answers(monkeypatch, tmp_path, 422)
    client = TestClient(module.app)
    assert _pest(client, _signed("/v1/inference/pest-detect")).status_code == 200
    sync.queue_result("pest_detect", {"field_id": "field-unit"}, tenant_id=_TENANT_B)
    monkeypatch.setattr(module, "OFFLINE_MODE", True)
    health = client.get("/healthz").json()
    assert health["queue_size"] == health["dead_letter_size"] == 1
    assert health["sync_review_required"] is True
    reply = client.post("/v1/sync/trigger", headers=_HEADERS).json()
    assert reply["status"] == "offline"
    assert reply["remaining_queue"] == reply["dead_letter_size"] == 1
    assert reply["sync_review_required"] is True


class _FakeOnnxSession:
    """A synthetic ONNX head with valid input metadata and deterministic output."""

    def __init__(self, n_classes, *, yield_kg_ha=None, score=0.95):
        self.n_classes = n_classes
        self.yield_kg_ha = yield_kg_ha
        self.score = score

    def get_inputs(self):
        dimensions = [1, 3, 640, 640] if self.yield_kg_ha is None else [1, 6]
        return [SimpleNamespace(name="input", type="tensor(float)", shape=dimensions)]

    def get_outputs(self):
        shape = [1, 4 + self.n_classes, 64] if self.yield_kg_ha is None else [1, 1]
        return [SimpleNamespace(name="output", type="tensor(float)", shape=shape)]

    def run(self, _names, feeds):
        import numpy as np

        assert feeds["input"].dtype == np.float32
        assert list(feeds["input"].shape) == self.get_inputs()[0].shape
        if self.yield_kg_ha is not None:
            return [np.array([[self.yield_kg_ha]], dtype=np.float32)]
        out = np.zeros(self.get_outputs()[0].shape, dtype=np.float32)
        out[0, :4, 0] = (320, 320, 40, 40)
        out[0, 4, 0] = self.score
        return [out]


def _manifest_len() -> int:
    doc = json.loads((EDGE / "models_manifest" / "pest_labels.json").read_text(encoding="utf-8"))
    return len(doc["labels"])


def test_a_model_wider_than_its_label_manifest_is_a_503_not_a_mislabelled_pest(
    monkeypatch, tmp_path
):
    """W1-19 (scout-9): 11 classes against a 10-label manifest used to be truncated."""
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    from models import model_bundle

    monkeypatch.setattr(
        model_bundle,
        "open_session",
        lambda _weights, _device: _FakeOnnxSession(_manifest_len() + 1),
    )
    client = TestClient(module.app)
    response = client.post(
        "/v1/inference/pest-detect",
        files={"file": ("a.png", io.BytesIO(_png(8, 8)), "image/png")},
        headers=_HEADERS,
    )
    assert response.status_code == 503, f"mismatched model answered: {response.text}"
    detail = response.json()["detail"]
    assert detail["reason"] == "pest_model_label_contract_violation", f"{detail}"


def test_a_model_matching_its_label_manifest_detects_with_a_taxonomy_code(monkeypatch, tmp_path):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    client = TestClient(module.app)
    response = client.post(
        "/v1/inference/pest-detect",
        files={"file": ("a.png", io.BytesIO(_png(8, 8)), "image/png")},
        headers=_HEADERS,
    )
    assert response.status_code == 200, f"matching model refused: {response.text}"
    [detection] = response.json()["detections"]
    assert detection["class_name"] == "aphid", f"{detection}"
    assert detection["taxonomy_code"] == "aphid", f"{detection}"


def _yield_of(client, image, field_id="field-unit"):
    return client.post(
        "/v1/inference/yield-estimate",
        files=[("files", ("a.png", io.BytesIO(image), "image/png"))],
        data={"image_count": "1", "field_id": field_id},
        headers=_HEADERS,
    )


@pytest.mark.parametrize("score", [1.2, 95.0, -0.2, float("nan"), float("inf")])
def test_a_score_that_is_no_share_alerts_nobody_and_queues_nothing(monkeypatch, tmp_path, score):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    from models import model_bundle

    session = _FakeOnnxSession(_manifest_len(), score=score)
    monkeypatch.setattr(model_bundle, "open_session", lambda _weights, _device: session)
    client = TestClient(module.app)
    refused = _pest(client, _signed("/v1/inference/pest-detect"), image=_png(8, 8))
    assert refused.status_code == 503, refused.text
    assert refused.json()["detail"]["detail"] == "pest_model_score_outside_0_1"
    assert refused.json()["detail"]["reason"] == "pest_model_output_contract_violation"
    assert "alert_ar" not in refused.text
    assert _queued(tmp_path) == []
    # The same service answers again as soon as the model does.
    session.score = 1.0000001
    healthy = _pest(client, _signed("/v1/inference/pest-detect"), image=_png(8, 8))
    assert healthy.status_code == 200, healthy.text
    assert healthy.json()["detections"][0]["confidence"] == 1.0
    assert healthy.json()["alert_ar"]
    assert len(_queued(tmp_path)) == 1


@pytest.mark.parametrize("answer", [-1.0, -0.01, float("nan"), float("inf")])
def test_a_yield_that_is_no_yield_is_refused_and_not_queued(monkeypatch, tmp_path, answer):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    from models import model_bundle

    monkeypatch.setattr(
        model_bundle, "open_session", lambda _w, _d: _FakeOnnxSession(0, yield_kg_ha=answer)
    )
    refused = _yield_of(TestClient(module.app), _png(8, 8))
    assert refused.status_code == 503, refused.text
    assert refused.json()["detail"]["reason"] == "yield_model_output_contract_violation"
    assert _queued(tmp_path) == []


@pytest.mark.parametrize("answer", [0.0, -0.001])
def test_a_yield_of_zero_is_a_yield(monkeypatch, tmp_path, answer):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    from models import model_bundle

    monkeypatch.setattr(
        model_bundle, "open_session", lambda _w, _d: _FakeOnnxSession(0, yield_kg_ha=answer)
    )
    found = _yield_of(TestClient(module.app), _png(8, 8))
    assert found.status_code == 200, found.text
    assert found.json()["estimated_yield_kg_ha"] == 0


def test_no_more_is_sent_than_the_platform_takes_and_the_rest_is_said(monkeypatch, tmp_path):
    """With 501 the farmer was alerted, and the platform refused the whole result."""
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    platform = EDGE.parent / "sahool-platform" / "api" / "edge_models.py"
    limit = re.search(r"^_MAX_DETECTIONS = (\d+)$", platform.read_text(encoding="utf-8"), re.M)
    assert int(limit.group(1)) == module.MAX_SENT_DETECTIONS
    monkeypatch.setattr(module, "MAX_SENT_DETECTIONS", 1)
    from models import model_bundle

    class Two(_FakeOnnxSession):
        def run(self, names, feeds):
            out = super().run(names, feeds)
            out[0][0, :4, 1] = (100, 100, 40, 40)
            out[0][0, 4, 1] = 0.7
            return out

    monkeypatch.setattr(model_bundle, "open_session", lambda _w, _d: Two(_manifest_len()))
    client = TestClient(module.app)
    found = _pest(client, _signed("/v1/inference/pest-detect"), image=_png(8, 8)).json()
    assert [d["confidence"] for d in found["detections"]] == [0.95]
    assert found["detections_omitted"] == 1
    # The one left out is not the only one that can live on the crop, and so raise the alert.
    scopes = iter(["out_of_scope", "in_scope"])

    def scoped(detections, _crop):
        return [d | {"crop_scope": next(scopes)} for d in detections]

    monkeypatch.setattr(module, "apply_crop_scope", scoped)
    found = _pest(client, _signed("/v1/inference/pest-detect"), image=_png(8, 8)).json()
    assert [d["crop_scope"] for d in found["detections"]] == ["in_scope"]


def _saved(image, kind="PNG", **options):
    buffer = io.BytesIO()
    image.save(buffer, kind, **options)
    return buffer.getvalue()


@pytest.mark.parametrize("kind", ["PNG", "TIFF"])
@pytest.mark.parametrize("orientation", range(1, 9))
def test_a_photo_is_read_upright_whichever_way_the_phone_was_held(orientation, kind):
    """The model read the stored rows: a leaf photographed upright lay on its side."""
    from models.image_decode import decode_rgb
    from PIL import Image, ImageOps

    stored = Image.new("RGB", (40, 24), (20, 90, 30))
    stored.paste((200, 40, 40), (0, 0, 10, 6))  # one corner tells all eight apart
    exif = Image.Exif()
    exif[0x0112] = orientation
    data = _saved(stored, kind=kind, exif=exif)
    seen = decode_rgb(data)
    assert seen.size == ((40, 24) if orientation < 5 else (24, 40))
    upright = ImageOps.exif_transpose(Image.open(io.BytesIO(_saved(stored, exif=exif))))
    assert seen.tobytes() == upright.tobytes()


def test_a_damaged_exif_block_is_no_reason_to_refuse_the_photo():
    from models.image_decode import decode_rgb
    from PIL import Image

    stored = Image.new("RGB", (40, 24), (20, 90, 30))
    stored.paste((200, 40, 40), (0, 0, 10, 6))
    data = _saved(stored, exif=b"no TIFF header here")
    with pytest.raises(SyntaxError):
        Image.open(io.BytesIO(data)).getexif()
    assert decode_rgb(data).tobytes() == stored.tobytes()


@pytest.mark.parametrize("mode", ["RGBA", "LA", "P"])
def test_what_lies_under_transparency_is_not_shown_to_a_model(mode):
    from models.image_decode import TRANSPARENT_AS, decode_rgb
    from PIL import Image

    image = Image.new("RGBA", (16, 16), (200, 30, 30, 0))  # a red nobody can see
    image.paste((30, 120, 40, 255), (0, 0, 8, 16))
    if mode == "P":
        flat = image.convert("RGB").quantize(2)
        data = _saved(flat, transparency=flat.getpixel((12, 8)))
    else:
        data = _saved(image.convert(mode))
    seen = decode_rgb(data)
    assert seen.getpixel((12, 8)) == TRANSPARENT_AS
    assert seen.getpixel((2, 8)) != TRANSPARENT_AS


def test_a_16_bit_picture_is_not_called_one_colour():
    """RGB conversion clips it to white, and the farmer was told to take it again."""
    import numpy as np
    from models.errors import ImageWithoutContent
    from models.image_decode import decode_rgb
    from PIL import Image

    steps = np.arange(256, dtype=np.uint16).reshape(16, 16) * 200 + 300
    for deep in (_saved(Image.fromarray(steps)), _saved(Image.fromarray(steps / 1.0), kind="TIFF")):
        with pytest.raises(ValueError, match="unsupported_pixel_depth") as refused:
            decode_rgb(deep)
        assert not isinstance(refused.value, ImageWithoutContent)


def test_the_flat_picture_among_several_is_named(monkeypatch, tmp_path):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    from models import model_bundle

    monkeypatch.setattr(
        model_bundle, "open_session", lambda _w, _d: _FakeOnnxSession(0, yield_kg_ha=2000.0)
    )
    pictures = [_png(8, 8), _one_colour(0), _png(8, 8)]
    refused = TestClient(module.app).post(
        "/v1/inference/yield-estimate",
        files=[("files", (f"{i}.png", io.BytesIO(p), "image/png")) for i, p in enumerate(pictures)],
        data={"image_count": "3", "field_id": "field-unit"},
        headers=_HEADERS,
    )
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["image_number"] == 2


def test_a_photo_too_large_to_keep_as_evidence_is_not_diagnosed(monkeypatch, tmp_path):
    """The detection passed at 10 MB and the store refused the photo it was made from at 8."""
    from models.image_decode import DEFAULT_MAX_IMAGE_PIXELS

    from shared.security import scout_photo

    assert DEFAULT_MAX_IMAGE_PIXELS == scout_photo.MAX_PHOTO_PIXELS
    client = TestClient(_load_edge(monkeypatch, tmp_path, approve=True).app)
    whole = _png(8, 8) + b"\0" * scout_photo.MAX_PHOTO_BYTES
    answers = {
        n: _pest(client, _signed("/v1/inference/pest-detect"), image=whole[:n]).status_code
        for n in (scout_photo.MAX_PHOTO_BYTES, scout_photo.MAX_PHOTO_BYTES + 1)
    }
    assert list(answers.values()) == [200, 413]
    assert _yield_of(client, whole[: scout_photo.MAX_PHOTO_BYTES + 1]).status_code == 413


def test_a_fault_of_the_labels_is_not_named_a_fault_of_the_answer(monkeypatch, tmp_path):
    from models.errors import ModelOutputContractError
    from models.pest_detector import EdgePestDetector

    client = TestClient(_load_edge(monkeypatch, tmp_path, approve=True).app)

    def unreadable(*_args, **_kwargs):
        raise ModelOutputContractError("pest_label_manifest_unreadable")

    monkeypatch.setattr(EdgePestDetector, "predict", unreadable)
    refused = _pest(client, _signed("/v1/inference/pest-detect"), image=_png(8, 8))
    assert refused.status_code == 503, refused.text
    assert refused.json()["detail"]["reason"] == "pest_model_label_contract_violation"


@pytest.mark.parametrize("picture", [_one_colour(0), _one_colour(255), _one_colour(120, noise=8)])
def test_a_picture_of_one_colour_is_taken_again_and_reaches_no_model(
    monkeypatch, tmp_path, picture
):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    from models import model_bundle

    ran = []

    class Watched(_FakeOnnxSession):
        def run(self, names, feeds):
            ran.append(names)
            return super().run(names, feeds)

    opened = {"kind": {}}
    monkeypatch.setattr(
        model_bundle, "open_session", lambda _w, _d: Watched(_manifest_len(), **opened["kind"])
    )
    client = TestClient(module.app)
    pest = client.post(
        "/v1/inference/pest-detect",
        files={"file": ("a.png", io.BytesIO(picture), "image/png")},
        headers=_HEADERS,
    )
    opened["kind"] = {"yield_kg_ha": 2000.0}
    yld = _yield_of(client, picture)
    for answer in (pest, yld):
        assert answer.status_code == 422, answer.text
        assert answer.json()["detail"]["reason"] == "image_shows_one_colour"
        assert "أعد التصوير" in answer.json()["detail"]["message_ar"]
    assert ran == [] and _queued(tmp_path) == []


@pytest.mark.parametrize(
    "bands", [((60, 60, 60), (69, 60, 60)), ((40, 90, 30), (55, 105, 40)), ((0, 0, 0), (0, 0, 9))]
)
def test_a_dim_or_single_tint_picture_is_still_a_picture(bands):
    """Only one flat colour is refused: a dark leaf, or a difference in one channel, is not."""
    from models.image_decode import decode_rgb
    from PIL import Image

    first, second = bands
    image = Image.new("RGB", (64, 48), first)
    image.paste(second, (0, 0, 32, 48))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    assert decode_rgb(buffer.getvalue()).size == (64, 48)


def _replace(path, content):
    staged = path.with_suffix(".next")
    staged.write_bytes(content)
    staged.replace(path)


def _pest_bundle(tmp_path, weights, *, reversed_labels=False):
    doc = json.loads((EDGE / "models_manifest" / "pest_labels.json").read_bytes())
    if reversed_labels:
        doc["labels"].reverse()
        for index, item in enumerate(doc["labels"]):
            item["index"] = index
    labels = json.dumps(doc).encode()
    _replace(tmp_path / "weights.onnx", weights)
    _replace(tmp_path / "labels.json", labels)
    return {
        "weights": "weights.onnx",
        "weights_sha256": hashlib.sha256(weights).hexdigest(),
        "labels": "labels.json",
        "labels_sha256": hashlib.sha256(labels).hexdigest(),
        "preprocessing": "rgb640-chw-f32-v1",
    }


def _real_pest(client, *, headers=_HEADERS, data=None):
    return client.post(
        "/v1/inference/pest-detect",
        data=data,
        files={"file": ("a.png", io.BytesIO(_png(8, 8)), "image/png")},
        headers=headers,
    )


def test_in_flight_detection_keeps_its_session_labels_and_provenance_at_bundle_switch(
    monkeypatch, tmp_path
):
    from starlette.datastructures import UploadFile

    module = _load_edge(monkeypatch, tmp_path, approve=True)
    from models import model_bundle

    manifest = tmp_path / "bundle.json"
    a = _pest_bundle(tmp_path, b"model A")
    _replace(manifest, json.dumps(a).encode())
    monkeypatch.setenv("PEST_MODEL_BUNDLE_MANIFEST", str(manifest))
    loaded = []

    def open_session(weights, _device):
        loaded.append(weights)
        return _FakeOnnxSession(_manifest_len(), score=0.95 if weights == b"model A" else 0.85)

    monkeypatch.setattr(model_bundle, "open_session", open_session)
    original = UploadFile.read
    b = None

    async def switch_while_reading(upload, size=-1):
        nonlocal b
        if b is None:
            assert loaded == [b"model A"]
            b = _pest_bundle(tmp_path, b"model B", reversed_labels=True)
            _replace(manifest, json.dumps(b).encode())
        return await original(upload, size)

    monkeypatch.setattr(UploadFile, "read", switch_while_reading)
    client = TestClient(module.app)
    first = _real_pest(client)
    second = _real_pest(client)
    repeated = _real_pest(client)
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert repeated.status_code == 200, repeated.text
    assert first.json()["detections"][0]["taxonomy_code"] == "aphid"
    assert second.json()["detections"][0]["taxonomy_code"] == "coffee_leaf_rust"
    assert first.json()["detections"][0]["confidence"] == pytest.approx(0.95)
    assert second.json()["detections"][0]["confidence"] == pytest.approx(0.85)
    assert first.json()["provenance"]["artifact_sha256"] == a["weights_sha256"]
    assert second.json()["provenance"]["artifact_sha256"] == b["weights_sha256"]
    assert (
        first.json()["provenance"]["bundle_sha256"] != second.json()["provenance"]["bundle_sha256"]
    )
    assert repeated.json()["provenance"] == second.json()["provenance"]
    assert loaded == [b"model A", b"model B"]


def test_yield_inference_keeps_its_verified_session_across_upload_and_rotation(
    monkeypatch, tmp_path
):
    from starlette.datastructures import UploadFile

    module = _load_edge(monkeypatch, tmp_path, approve=True)
    from models import model_bundle

    manifest = tmp_path / "yield-bundle.json"
    monkeypatch.setenv("YIELD_MODEL_BUNDLE_MANIFEST", str(manifest))

    def publish(weights):
        digest = hashlib.sha256(weights).hexdigest()
        _replace(tmp_path / "yield.onnx", weights)
        _replace(
            manifest,
            json.dumps(
                {
                    "weights": "yield.onnx",
                    "weights_sha256": digest,
                    "preprocessing": "rgb224-yield-features-v1",
                }
            ).encode(),
        )
        return digest

    original_sha = publish(b"yield A")
    monkeypatch.setattr(
        model_bundle,
        "open_session",
        lambda weights, _device: _FakeOnnxSession(
            0, yield_kg_ha=2500.0 if weights == b"yield A" else 2800.0
        ),
    )
    original_read = UploadFile.read
    next_sha = None

    async def rotate(upload, size=-1):
        nonlocal next_sha
        if next_sha is None:
            next_sha = publish(b"yield B")
        return await original_read(upload, size)

    monkeypatch.setattr(UploadFile, "read", rotate)
    client = TestClient(module.app)

    def estimate():
        result = client.post(
            "/v1/inference/yield-estimate",
            files=[("files", ("crop.png", io.BytesIO(_png(8, 8)), "image/png"))],
            data={"field_id": "field-unit", "image_count": "1"},
            headers=_HEADERS,
        )
        assert result.status_code == 200, result.text
        return result.json()

    first = estimate()
    second = estimate()
    assert first["estimated_yield_kg_ha"] == 2500.0
    assert second["estimated_yield_kg_ha"] == 2800.0
    assert first["model_artifact_sha256"] == original_sha
    assert second["model_artifact_sha256"] == next_sha
    assert first["model_bundle_sha256"] != second["model_bundle_sha256"]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"labels_sha256": "0" * 64}, "pest_label_sha256_mismatch"),
        ({"preprocessing": "rgb-unsupported"}, "model_preprocessing_unsupported"),
        ({"weights": "../weights.onnx"}, "model_bundle_manifest_invalid"),
    ],
)
def test_invalid_pest_bundle_blocks_readiness_and_inference(monkeypatch, tmp_path, change, reason):
    monkeypatch.setenv("EDGE_READINESS_MODE", "strict")
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    manifest = tmp_path / "bundle.json"
    candidate = _pest_bundle(tmp_path, b"pest-model")
    _replace(manifest, json.dumps({**candidate, **change}).encode())
    monkeypatch.setenv("PEST_MODEL_BUNDLE_MANIFEST", str(manifest))

    client = TestClient(module.app)
    ready = client.get("/readyz")
    result = _real_pest(client)
    assert ready.status_code == 503, ready.text
    assert ready.json()["capabilities"]["pest_detect"]["reason"] == reason
    assert result.status_code == 503, result.text
    assert result.json()["detail"]["reason"] == reason


@pytest.mark.parametrize(
    "pct,crop,band,step",
    [
        (4.99, "wheat", "low", "monitor"),
        (5, "wheat", "medium", "repeat_survey"),
        (25, "wheat", "high", "expert_review"),
        (40, "coffee", None, "expert_review"),
        (0, "wheat", None, "expert_review"),
        (None, "wheat", None, "expert_review"),
    ],
)
def test_damage_uses_scout_extent_not_box_or_model_score(
    monkeypatch, tmp_path, pct, crop, band, step
):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    monkeypatch.setattr(module, "get_pest_detector", lambda _bundle: _StubDetector())
    data = {"crop": crop}
    if pct is not None:
        data["damage_pct"] = str(pct)
    resp = TestClient(module.app).post(
        "/v1/inference/pest-detect",
        data=data,
        files={"file": ("leaf.jpg", b"sample", "image/jpeg")},
        headers=_HEADERS,
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()["damage_assessment"]
    assert report["severity"] == band
    assert report["next_step"] == step
    assert report["requires_expert_review"] is (step == "expert_review")
    assert report["treatment_authorized"] is False
    detection = {"class_name": "test", "confidence": 0.8, "crop_scope": "in_scope"}
    assert module.assess_damage([detection], 25, ambiguous=False)["severity"] is None


def test_damage_rejects_invalid_percentages_before_classification(monkeypatch, tmp_path):
    module = _load_edge(monkeypatch, tmp_path, approve=True)
    for pct in (-0.01, 100.01, float("nan"), float("inf"), True, "20"):
        with pytest.raises(ValueError, match="invalid damage percentage"):
            module.assess_damage([], pct, ambiguous=False)
