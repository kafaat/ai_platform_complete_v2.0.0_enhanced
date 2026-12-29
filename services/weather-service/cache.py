from __future__ import annotations

import json
import os
from time import monotonic
from typing import Any
from uuid import uuid4

_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
TTL_S = float(os.getenv("WEATHER_CACHE_TTL_S", "600"))
STALE_TTL_S = float(os.getenv("WEATHER_CACHE_STALE_TTL_S", "3600"))
REDIS_URL = os.getenv("WEATHER_REDIS_URL") or os.getenv("REDIS_URL")
LOCAL_MAX_ENTRIES = max(1, int(os.getenv("WEATHER_CACHE_LOCAL_MAX_ENTRIES", "2048")))
_LOCAL_EXPIRED_EVICTIONS = 0
_LOCAL_SIZE_EVICTIONS = 0
_REDIS_CLIENT: Any | None = None
_REDIS_ERROR: str | None = None


def _redis():
    """Return a Redis client when configured and importable; otherwise memory cache remains active."""
    global _REDIS_CLIENT, _REDIS_ERROR
    if not REDIS_URL:
        return None
    if _REDIS_CLIENT is not None:
        return _REDIS_CLIENT
    try:
        import redis  # type: ignore

        _REDIS_CLIENT = redis.Redis.from_url(
            REDIS_URL, socket_timeout=0.25, socket_connect_timeout=0.25
        )
        _REDIS_CLIENT.ping()
        if not _CACHE:
            _REDIS_ERROR = None
        return _REDIS_CLIENT
    except Exception as exc:  # noqa: BLE001 - cache backend must not break weather runtime
        _REDIS_ERROR = type(exc).__name__
        _REDIS_CLIENT = None
        return None


def _fresh_key(key: str) -> str:
    return f"sahool:weather:fresh:{key}"


def _stale_key(key: str) -> str:
    return f"sahool:weather:stale:{key}"


def _age_from_ttl(client: Any, redis_key: str, ttl_total: float) -> int | None:
    """عمرُ المدخلة من عدّاد الخادم: ``العمر = المدّة الكاملة − المتبقّي``.

    **لماذا الخادم لا الساعة المحلّيّة:** ``time.monotonic()`` نقطةُ مرجعيّتها غير
    معرَّفة بنصّ PEP 418، فلا تعني شيئاً خارج العمليّة التي قرأتها. وتخزينُها في
    Redis مشترَك — وهو ما كان يقع — يجعل الطرحَ بين عمليّتين حسابَ فرقٍ بين مبدأَين
    مختلفَين: على مُضيفٍ آخر أو بعد إقلاعٍ آخر يخرج عمرٌ سالب أو ضخم. و``TTL``
    يُعَدّ كلُّه داخل Redis، فتسقط مسألةُ الساعات من أصلها.

    و**المجهولُ يُقال مجهولاً**: ``None`` لا ``0``. الصفرُ المُلفَّق هو العطل نفسه —
    لا يُميَّز من «كُتِبت للتوّ»، فيقرؤه المستهلِك طزاجةً كاملة وهي ساعات.
    """
    try:
        remaining = int(client.ttl(redis_key))
    except Exception:  # noqa: BLE001 - عدّادٌ غائب/عاطل ⇒ لا عمر، لا رقم مُختلَق
        return None
    if remaining < 0:
        # ‑1 = بلا انتهاء · ‑2 = غير موجود (سباقُ انتهاءٍ بين القراءتين).
        return None
    age = int(ttl_total) - remaining
    # سالبٌ يعني انحرافَ عدّادٍ أو ``TTL_S`` تغيّرت بعد الكتابة — لا يعني مستقبلاً.
    return age if age > 0 else 0


def get(key: str) -> tuple[dict[str, Any] | None, str, int | None]:
    # A failed write can leave an older value (or only one half of the pair)
    # in Redis. The local fallback is authoritative here until expiry or rewrite.
    expired_age = None
    local = _CACHE.get(key)
    if local is not None:
        ts, value = local
        age = int(monotonic() - ts)
        if age <= TTL_S:
            return value, "fresh", age
        if age <= STALE_TTL_S:
            return value, "stale", age
        _CACHE.pop(key, None)
        expired_age = age
    client = _redis()
    if client is not None:
        try:
            raw = client.get(_fresh_key(key))
            if raw:
                payload = json.loads(raw)
                return payload.get("value"), "fresh", _age_from_ttl(client, _fresh_key(key), TTL_S)
            raw = client.get(_stale_key(key))
            if raw:
                payload = json.loads(raw)
                # لا ``max(age, TTL_S)`` هنا: كان يرفع رقماً بلا معنى إلى حدٍّ معقول
                # المظهر فيُخفي فساده. وعدُّ الخادم يُخرِج العمر الحقيقيّ، وهو أصلاً
                # أكبر من ``TTL_S`` لأنّ المفتاح الطازج انتهى قبل بلوغ هذا الفرع.
                return (
                    payload.get("value"),
                    "stale",
                    _age_from_ttl(client, _stale_key(key), STALE_TTL_S),
                )
        except Exception as exc:  # noqa: BLE001 - fail open to memory cache
            global _REDIS_ERROR
            _REDIS_ERROR = type(exc).__name__
    if expired_age is not None:
        return None, "expired", expired_age
    return None, "miss", None


def set(key: str, value: dict[str, Any]) -> None:
    global _REDIS_ERROR
    client = _redis()
    if client is not None:
        # لا ``stored_monotonic`` ولا ``age_hint_s`` بعد اليوم: الأولى ساعةٌ محلّيّة لا
        # معنى لها عند قارئٍ آخر، والثانية كانت تُكتب ``0`` **حرفيّاً** وتُقرأ عمراً —
        # فكلّ إصابةٍ طازجة على Redis تُبلِّغ «عمرها صفر» مهما بلغت. العمرُ يُشتقّ الآن
        # من ``TTL`` عند القراءة، فلا حاجة إلى تخزين زمنٍ أصلاً.
        payload = json.dumps({"value": value}, default=str)
        try:
            client.setex(_fresh_key(key), int(TTL_S), payload)
            client.setex(_stale_key(key), int(STALE_TTL_S), payload)
            _CACHE.pop(key, None)
            if not _CACHE:
                _REDIS_ERROR = None
            return
        except Exception as exc:  # noqa: BLE001
            _REDIS_ERROR = type(exc).__name__
    _CACHE[key] = (monotonic(), value)
    _bound_local_cache()


def _bound_local_cache() -> None:
    """PERF-07: keep the in-process fallback bounded.

    Entries were removed only when the same key was read again after expiry, so keys that
    were never requested again stayed for the life of the process. On every local write:
    drop what is past the stale window, then, above ``LOCAL_MAX_ENTRIES``, drop the oldest
    writes first. An entry still inside its stale window is removed only by the size bound.
    """
    global _LOCAL_EXPIRED_EVICTIONS, _LOCAL_SIZE_EVICTIONS
    now = monotonic()
    expired = [k for k, (ts, _) in _CACHE.items() if now - ts > STALE_TTL_S]
    for k in expired:
        _CACHE.pop(k, None)
    _LOCAL_EXPIRED_EVICTIONS += len(expired)
    overflow = len(_CACHE) - LOCAL_MAX_ENTRIES
    if overflow > 0:
        for k, _ in sorted(_CACHE.items(), key=lambda item: item[1][0])[:overflow]:
            _CACHE.pop(k, None)
        _LOCAL_SIZE_EVICTIONS += overflow


def stats() -> dict[str, Any]:
    client = _redis()
    backend = "redis" if client is not None else "memory"
    payload: dict[str, Any] = {
        "cache_owner": "weather-service",
        "cache_scope": "service_cache",
        "backend": backend,
        "ttl_s": int(TTL_S),
        "stale_ttl_s": int(STALE_TTL_S),
        "redis_configured": bool(REDIS_URL),
    }
    if backend == "memory":
        payload["entries"] = len(_CACHE)
    else:
        payload["entries"] = None
    payload["local_entries"] = len(_CACHE)
    payload["local_max_entries"] = LOCAL_MAX_ENTRIES
    payload["local_expired_evictions"] = _LOCAL_EXPIRED_EVICTIONS
    payload["local_size_evictions"] = _LOCAL_SIZE_EVICTIONS
    if _REDIS_ERROR:
        payload["redis_error"] = _REDIS_ERROR
    return payload


def probe() -> dict[str, Any]:
    """Exercise both cache namespaces even on first boot and after ACL changes."""
    global _REDIS_ERROR
    result = stats()
    client = _REDIS_CLIENT
    if result["backend"] != "redis":
        return result
    if client is None:
        result["redis_error"] = "ClientUnavailable"
        return result
    try:
        if client.ping() is not True:
            result["redis_error"] = "PingFailed"
            return result
        # Probe keys have their own short expiry. No DEL permission or application
        # cache state is needed, and concurrent workers cannot read each other's probe.
        token = "__readyz__:" + uuid4().hex
        for key in (_fresh_key(token), _stale_key(token)):
            if not (
                client.setex(key, 15, b"ok")
                and client.get(key) == b"ok"
                and 0 < client.ttl(key) <= 15
            ):
                result["redis_error"] = "RoundTripFailed"
                return result
    except Exception as exc:
        # Never echo the connection string or server message to the readiness endpoint.
        result["redis_error"] = type(exc).__name__
        return result
    result["roundtrip_verified"] = True
    result.pop("redis_error", None)
    _REDIS_ERROR = None
    return result
