#!/usr/bin/env python3
"""provision_models.py — تهيئةُ نماذج Ollama لمرّةٍ واحدة قبل مستهلكيها (``sahool-ollama-models``).

**العطلُ المقيس** (تدقيقُ التشغيل الحيّ 2026-09-29، ``docker-compose.v9.yml`` على آلةٍ نظيفة):
فحصُ صحّة ``sahool-ollama`` هو ``ollama list`` — ينجح وفي Ollama **صفرُ نماذج**. و``sahool-qdrant-seed``
(``restart: no``) كان يشترط ``service_healthy`` عليه وحده، فأقلع قبل وجود أيّ نموذج: أوّلُ تضمينٍ عاد
``404 model not found`` فخرج البذرُ بـ1 ولم يُعِده أحد — Qdrant بصفر مجموعات. وسحبَ ``local-ai-rag``
النماذجَ بنفسه ثمّ استسلم بعد محاولاته، فأعاد ``rag-retrieval`` 503 و``ai-agronomist`` 502 بينما
Docker يُظهرها كلَّها ``healthy``. فـ«الـAPI حيّ» كان يُقرَأ «النموذجُ حاضر».

**العقد:** يخصّ نطاق ``embedding`` في Compose التضمين وحده، ويقيس متّجهًا منتهيًا وبُعده. يتطلب
نطاق ``generation`` بصمة النموذج واختبار توليد فعلي. يحافظ الاستدعاء القديم بلا نطاق على
فحص النوعين، مع ``/api/show`` بوصفه شاهد حضور للتوليد. تُقارن أي بصمة مُعلنة بسجل ``/api/tags``
قبل استعمال المخبأ وبعد السحب والفحص.

* السحبُ متدفّق (NDJSON) بمهلةِ **ركود** لا مهلةٍ كلّيّة: نموذجٌ بـ2GB على خطٍّ بطيء ليس فشلاً ما دام
  التقدّمُ يصل، وسطرُ ``{"error": …}`` داخل التدفّق فشلٌ ولو كان الردّ 200.
* كلُّ سحبٍ يُعاد بحدود (``OLLAMA_PROVISION_PULL_ATTEMPTS``) وتراجعٍ أسّيٍّ مسقوف؛ Ollama يستأنف
  الطبقاتِ الجزئيّة، فالإعادةُ لا تبدأ من الصفر.
مكتبةٌ قياسيّة فقط: يعمل في ``python:3.11-slim-bookworm`` بلا ``pip``. الاختبار:
``tests_v9/test_ollama_model_provisioning.py``.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass

DEFAULT_BASE_URL = "http://sahool-ollama:11434"
EMBED_PROBE_PROMPT = "SAHOOL model provisioning probe"
GENERATION_PROBE_PROMPT = "Reply with the single word READY."
_SHA256 = re.compile(r"[0-9a-f]{64}")


class ProvisionError(Exception):
    """فشلٌ مُسمّى: ``code`` ثابتٌ يُبحَث عنه في السجلّ، و``detail`` يقول ما قِيس."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Config:
    base_url: str
    embed_model: str | None
    generation_model: str | None
    pull_attempts: int = 5
    backoff_base_s: float = 5.0
    backoff_cap_s: float = 60.0
    api_wait_s: float = 300.0
    stall_timeout_s: float = 600.0
    embed_digest: str | None = None
    generation_digest: str | None = None
    embed_dimension: int | None = None
    generation_probe: bool = False


def canonical(name: str) -> str:
    """Ollama يُعيد وسم ``latest`` صراحةً لطلبٍ بلا وسم — المقارنةُ على الشكل القانونيّ."""
    name = name.strip()
    return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"


def _number(env: Mapping[str, str], key: str, default: float, *, integer: bool = False) -> float:
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw) if integer else float(raw)
    except ValueError as exc:
        raise ProvisionError("OLLAMA_PROVISION_CONFIG", f"{key}={raw!r} is not a number") from exc
    if not math.isfinite(value) or value < (1 if integer else 0):
        raise ProvisionError("OLLAMA_PROVISION_CONFIG", f"{key}={raw!r} is out of range")
    return value


def load_config(env: Mapping[str, str]) -> Config:
    scope = (env.get("OLLAMA_PROVISION_SCOPE") or "both").strip()
    if scope not in {"both", "embedding", "generation"}:
        raise ProvisionError("OLLAMA_PROVISION_CONFIG", "invalid OLLAMA_PROVISION_SCOPE")
    embed = (env.get("OLLAMA_REQUIRED_EMBED_MODEL") or "").strip()
    generation = (env.get("OLLAMA_REQUIRED_GENERATION_MODEL") or "").strip()
    required = {}
    if scope != "generation":
        required["OLLAMA_REQUIRED_EMBED_MODEL"] = embed
    if scope != "embedding":
        required["OLLAMA_REQUIRED_GENERATION_MODEL"] = generation
    if scope == "generation":
        required["OLLAMA_REQUIRED_GENERATION_DIGEST"] = (
            env.get("OLLAMA_REQUIRED_GENERATION_DIGEST") or ""
        ).strip()
    missing = [key for key, value in required.items() if not value]
    if missing:
        # لا افتراضَ صامت لاسم نموذج: القائمةُ تُعلَن في compose بجوار مستهلكيها وتُطابَق باختبار.
        raise ProvisionError(
            "OLLAMA_PROVISION_CONFIG", f"required settings not declared: {missing}"
        )
    embed_dimension = None
    if scope != "generation" and (env.get("OLLAMA_REQUIRED_EMBED_DIMENSION") or "").strip():
        embed_dimension = int(_number(env, "OLLAMA_REQUIRED_EMBED_DIMENSION", 1, integer=True))
    return Config(
        base_url=((env.get("OLLAMA_BASE_URL") or "").strip() or DEFAULT_BASE_URL).rstrip("/"),
        embed_model=embed if scope != "generation" else None,
        generation_model=generation if scope != "embedding" else None,
        pull_attempts=int(_number(env, "OLLAMA_PROVISION_PULL_ATTEMPTS", 5, integer=True)),
        backoff_base_s=_number(env, "OLLAMA_PROVISION_BACKOFF_BASE_S", 5.0),
        backoff_cap_s=_number(env, "OLLAMA_PROVISION_BACKOFF_CAP_S", 60.0),
        api_wait_s=_number(env, "OLLAMA_PROVISION_API_WAIT_S", 300.0),
        stall_timeout_s=_number(env, "OLLAMA_PROVISION_STALL_TIMEOUT_S", 600.0),
        embed_digest=_configured_digest(env, "OLLAMA_REQUIRED_EMBED_DIGEST")
        if scope != "generation"
        else None,
        generation_digest=_configured_digest(env, "OLLAMA_REQUIRED_GENERATION_DIGEST")
        if scope != "embedding"
        else None,
        embed_dimension=embed_dimension,
        generation_probe=scope == "generation",
    )


def _digest(value: object) -> str | None:
    if isinstance(value, str):
        normalized = value.strip().lower().removeprefix("sha256:")
        if _SHA256.fullmatch(normalized):
            return normalized
    return None


def _configured_digest(env: Mapping[str, str], key: str) -> str | None:
    raw = (env.get(key) or "").strip()
    value = _digest(raw)
    if raw and value is None:
        raise ProvisionError("OLLAMA_PROVISION_CONFIG", f"{key} must be a SHA-256 digest")
    return value


def backoff_seconds(attempt: int, *, base: float, cap: float) -> float:
    """``base·2^(attempt-1)`` مسقوفاً بـ``cap`` — بمضاعفةٍ محدودة لا أسٍّ مفتوح."""
    delay = float(base)
    for _ in range(max(0, attempt - 1)):
        if delay >= cap:
            break
        delay *= 2
    return float(min(cap, delay))


def _error_text(exc: urllib.error.HTTPError) -> str:
    try:
        body = exc.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 — جسمٌ غير مقروء لا يُخفي رمز الحالة
        body = ""
    try:
        return str(json.loads(body).get("error") or body)[:300]
    except (ValueError, AttributeError):
        return body[:300]


class OllamaClient:
    """عميلُ HTTP صغير لـOllama (``urllib``) — ما يقرؤه المستهلكون بالضبط، لا واجهةٌ أوسع."""

    def __init__(self, base_url: str, *, timeout_s: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s

    def _json(
        self, method: str, path: str, payload: dict | None = None, timeout: float | None = None
    ):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        with urllib.request.urlopen(req, timeout=timeout or self.timeout_s) as resp:  # noqa: S310 - internal Ollama URL
            raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}

    def version(self) -> str:
        return str(self._json("GET", "/api/version").get("version") or "")

    def installed(self) -> dict[str, str | None]:
        body = self._json("GET", "/api/tags")
        models = body.get("models") if isinstance(body, dict) else None
        if not isinstance(models, list):
            raise ValueError("/api/tags is missing the model list")
        installed: dict[str, str | None] = {}
        for model in models:
            name = (model.get("name") or model.get("model")) if isinstance(model, dict) else None
            if not isinstance(name, str) or not name.strip():
                continue
            name = canonical(name)
            digest = _digest(model.get("digest"))
            if name in installed and installed[name] != digest:
                raise ValueError("/api/tags reported conflicting digests for a model")
            installed[name] = digest
        return installed

    def pull(self, model: str, *, stall_timeout_s: float, progress: Callable[[str], None]) -> None:
        """سحبٌ متدفّق؛ النجاحُ **فقط** بسطر ``{"status": "success"}`` أخير وبلا ``error``."""
        req = urllib.request.Request(
            f"{self.base_url}/api/pull",
            data=json.dumps({"model": model, "name": model, "stream": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        last_status = None
        last_report: tuple[str, int] | None = None
        try:
            # مهلةُ المقبس تسري على كلّ قراءة: ركودٌ أطولُ منها فشل، والتدفّقُ الحيّ لا ينتهي بها.
            with urllib.request.urlopen(req, timeout=stall_timeout_s) as resp:  # noqa: S310 - internal Ollama URL
                for raw in resp:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line:
                        continue
                    try:
                        message = json.loads(line)
                    except ValueError as exc:
                        raise ProvisionError(
                            "OLLAMA_MODEL_PULL_FAILED",
                            f"{model}: malformed progress line {line[:120]!r}",
                        ) from exc
                    if message.get("error"):
                        raise ProvisionError(
                            "OLLAMA_MODEL_PULL_FAILED", f"{model}: {message['error']}"
                        )
                    last_status = str(message.get("status") or "")
                    total, completed = message.get("total"), message.get("completed")
                    if isinstance(total, int) and total > 0 and isinstance(completed, int):
                        bucket = min(100, completed * 100 // total) // 10 * 10
                        report = (last_status, bucket)
                    else:
                        report = (last_status, -1)
                    if report != last_report:
                        last_report = report
                        suffix = f" {report[1]}%" if report[1] >= 0 else ""
                        progress(f"{model}: {last_status}{suffix}")
        except urllib.error.HTTPError as exc:
            raise ProvisionError(
                "OLLAMA_MODEL_PULL_FAILED", f"{model}: HTTP {exc.code}: {_error_text(exc)}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ProvisionError(
                "OLLAMA_MODEL_PULL_FAILED", f"{model}: {type(exc).__name__}: {exc}"
            ) from exc
        if last_status != "success":
            raise ProvisionError(
                "OLLAMA_MODEL_PULL_FAILED",
                f"{model}: stream ended without success (last status: {last_status!r})",
            )

    def embed(self, model: str, prompt: str) -> list:
        # المسارُ نفسُه الذي يستدعيه qdrant-seed وrag-retrieval (/api/embeddings) — يُثبَت ما سيُستعمَل.
        return self._json(
            "POST", "/api/embeddings", {"model": model, "prompt": prompt}, timeout=300.0
        ).get("embedding")

    def show(self, model: str) -> dict:
        return self._json("POST", "/api/show", {"model": model, "name": model})

    def generate_probe(self, model: str) -> dict:
        return self._json(
            "POST",
            "/api/generate",
            {
                "model": model,
                "prompt": GENERATION_PROBE_PROMPT,
                "stream": False,
                "options": {"num_predict": 32, "temperature": 0},
            },
            timeout=60.0,
        )


def wait_for_api(
    client: OllamaClient,
    *,
    deadline_s: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> str:
    start = clock()
    last = "no attempt yet"
    while True:
        try:
            return client.version() or "unknown"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last = f"{type(exc).__name__}: {exc}"
        if clock() - start >= deadline_s:
            raise ProvisionError(
                "OLLAMA_UNREACHABLE",
                f"{client.base_url}/api/version did not answer within {deadline_s:.0f}s ({last})",
            )
        sleep(2.0)


def pull_with_retry(
    client: OllamaClient,
    model: str,
    cfg: Config,
    *,
    sleep: Callable[[float], None],
    out: Callable[[str], None],
) -> int:
    last_detail = "no attempt made"
    for attempt in range(1, cfg.pull_attempts + 1):
        out(f"pulling {model} (attempt {attempt}/{cfg.pull_attempts})")
        try:
            client.pull(model, stall_timeout_s=cfg.stall_timeout_s, progress=out)
            return attempt
        except ProvisionError as exc:
            last_detail = exc.detail
            if attempt < cfg.pull_attempts:
                delay = backoff_seconds(attempt, base=cfg.backoff_base_s, cap=cfg.backoff_cap_s)
                out(f"pull failed ({exc.detail}) — retrying in {delay:.0f}s")
                sleep(delay)
    raise ProvisionError(
        "OLLAMA_MODEL_PULL_FAILED", f"{last_detail} — gave up after {cfg.pull_attempts} attempts"
    )


def verify_embedding(client: OllamaClient, model: str) -> int:
    try:
        vector = client.embed(model, EMBED_PROBE_PROMPT)
    except urllib.error.HTTPError as exc:
        raise ProvisionError(
            "OLLAMA_EMBEDDING_FAILED", f"{model}: HTTP {exc.code}: {_error_text(exc)}"
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise ProvisionError(
            "OLLAMA_EMBEDDING_FAILED", f"{model}: {type(exc).__name__}: {exc}"
        ) from exc
    if (
        not isinstance(vector, list)
        or not vector
        or any(type(v) not in (int, float) or not math.isfinite(v) for v in vector)
    ):
        raise ProvisionError(
            "OLLAMA_EMBEDDING_INVALID",
            f"{model}: /api/embeddings returned no finite non-empty vector",
        )
    return len(vector)


def _inventory(client: OllamaClient) -> dict[str, str | None]:
    try:
        return client.installed()
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise ProvisionError("OLLAMA_UNREACHABLE", f"/api/tags: {type(exc).__name__}") from exc


def _verify_digests(present: Mapping[str, str | None], pins: Mapping[str, str]) -> None:
    for model, expected in pins.items():
        if present.get(model) != expected:
            raise ProvisionError(
                "OLLAMA_MODEL_DIGEST_MISMATCH", f"{model}: live tag does not match its SHA-256 pin"
            )


def _verify_generation(client: OllamaClient, model: str, *, smoke: bool) -> None:
    if not smoke:
        try:
            client.show(model)
        except urllib.error.HTTPError as exc:
            raise ProvisionError(
                "OLLAMA_MODEL_MISSING", f"{model}: /api/show HTTP {exc.code}: {_error_text(exc)}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise ProvisionError("OLLAMA_UNREACHABLE", f"/api/show: {type(exc).__name__}") from exc
        return
    try:
        response = client.generate_probe(model)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise ProvisionError("OLLAMA_GENERATION_FAILED", f"{model}: {type(exc).__name__}") from exc
    text = response.get("response") if isinstance(response, dict) else None
    if not isinstance(text, str) or not text.strip() or response.get("done") is not True:
        raise ProvisionError("OLLAMA_GENERATION_INVALID", f"{model}: probe did not return text")


def provision(
    cfg: Config,
    *,
    client: OllamaClient | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    out: Callable[[str], None] = lambda line: print(f"ollama-models: {line}", flush=True),
) -> dict:
    embed = canonical(cfg.embed_model) if cfg.embed_model else None
    generation = canonical(cfg.generation_model) if cfg.generation_model else None
    if embed == generation and cfg.embed_digest and cfg.generation_digest:
        if cfg.embed_digest != cfg.generation_digest:
            raise ProvisionError("OLLAMA_PROVISION_CONFIG", "conflicting pins for a shared model")
    required = list(dict.fromkeys(model for model in (embed, generation) if model))
    pins = {
        model: digest
        for model, digest in ((embed, cfg.embed_digest), (generation, cfg.generation_digest))
        if model and digest
    }
    if not required or (cfg.generation_probe and (not generation or not cfg.generation_digest)):
        raise ProvisionError(
            "OLLAMA_PROVISION_CONFIG", "model and required digest must be declared"
        )
    client = client or OllamaClient(cfg.base_url)
    version = wait_for_api(client, deadline_s=cfg.api_wait_s, sleep=sleep, clock=clock)
    out(f"Ollama {version}; required: {', '.join(required)}")
    present = _inventory(client)
    _verify_digests(present, {model: digest for model, digest in pins.items() if model in present})
    pulled: list[str] = []
    for model in required:
        if model in present:
            out(f"{model}: already present")
            continue
        pull_with_retry(client, model, cfg, sleep=sleep, out=out)
        pulled.append(model)
    present = _inventory(client)
    absent = [m for m in required if m not in present]
    if absent:
        raise ProvisionError(
            "OLLAMA_MODEL_MISSING", f"still absent after pull: {', '.join(absent)}"
        )
    _verify_digests(present, pins)
    dim = verify_embedding(client, embed) if embed else None
    if cfg.embed_dimension is not None and dim != cfg.embed_dimension:
        raise ProvisionError(
            "OLLAMA_EMBEDDING_DIMENSION_MISMATCH",
            f"{embed}: expected {cfg.embed_dimension}, got {dim}",
        )
    if generation:
        _verify_generation(client, generation, smoke=cfg.generation_probe)
    if pins:
        present = _inventory(client)
        _verify_digests(present, pins)
    summary = {
        "embed_model": embed,
        "embedding_dim": dim,
        "embed_digest": present.get(embed) if embed else None,
        "generation_model": generation,
        "generation_digest": present.get(generation) if generation else None,
        "generation_probe_passed": True if cfg.generation_probe else None,
        "pulled": pulled,
    }
    out(
        f"READY embed={summary['embed_model']} (dim={dim}) generation={generation} "
        f"pulled={pulled or 'none'}"
    )
    return summary


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    del argv  # لا وسائط: الإعدادُ كلُّه من بيئة compose
    try:
        cfg = load_config(os.environ if env is None else env)
    except ProvisionError as exc:
        print(f"FATAL[ollama-models] {exc.code}: {exc.detail}", file=sys.stderr, flush=True)
        return 2
    try:
        receipt = provision(cfg)
    except ProvisionError as exc:
        print(f"FATAL[ollama-models] {exc.code}: {exc.detail}", file=sys.stderr, flush=True)
        return 1
    print(f"ollama-models-receipt: {json.dumps(receipt, sort_keys=True)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
