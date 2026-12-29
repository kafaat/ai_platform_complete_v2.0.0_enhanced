"""تخزين كائنات اختياري (S3/MinIO) لـCOGs المؤشّرات المقصوصة.

الهدف: جعل تخزين الـCOG قابلاً للتوصيل (pluggable) ليكون النظام قابلاً للتوسّع
أفقيّاً. اليوم يُكتب الـCOG على القرص المحلّي (UPLOAD_DIR) ويُخزَّن cog_url
كـ`file:///path` — وهذا لا يعمل عبر عدّة مضيفين (COG على مضيف ليس على آخر).

عند ضبط S3 (S3_BUCKET + S3_ENDPOINT) نرفع الـCOG ونخزّن `s3://bucket/key`،
والقراءة تتمّ عبر GDAL `/vsis3/`. عند عدم الضبط نُبقي سلوك `file://` الحالي
حرفيّاً دون أيّ تغيير.

⚠ boto3 اختياريّ: مطلوب فقط عند ضبط S3_*؛ مسار file:// يعمل دونه. لذا
import boto3 محروس داخل الدوالّ (try/except) كي يستورد هذا الموديول بلا boto3.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import shutil
import tempfile
import threading
import time
from contextlib import closing
from types import SimpleNamespace

from shared.storage.s3_endpoint_security import (
    EndpointPolicyError,
    hint_for,
    require_path_style_service_root,
    resolve_configured_s3_endpoint,
)

logger = logging.getLogger("raster-service.object_store")

# ─── الإعداد من البيئة ────────────────────────────────────────────
S3_ENDPOINT = os.getenv("S3_ENDPOINT", "")
S3_BUCKET = os.getenv("S3_BUCKET", "")
S3_ACCESS_KEY = os.getenv("S3_ACCESS_KEY", "")
S3_SECRET_KEY = os.getenv("S3_SECRET_KEY", "")
S3_REGION = os.getenv("S3_REGION", "us-east-1")
S3_USE_SSL = os.getenv("S3_USE_SSL")
S3_ALLOW_PLAINTEXT_INTERNAL = os.getenv("S3_ALLOW_PLAINTEXT_INTERNAL", "false")
S3_ALLOW_PLAINTEXT_LOOPBACK = os.getenv("S3_ALLOW_PLAINTEXT_LOOPBACK", "false")
# fail-closed افتراضيّاً: حين تكون S3 مُهيّأة لكنّ الرفع يفشل، لا نتدهور بصمت إلى
# file:// (غير قابل للخدمة عبر المضيفين ويُخزَّن في raster_assets كأنّه صالح). نرفع
# استثناءً صريحاً فيسجّله المُستدعي (cog_url=None، سبب موثَّق). للتطوير فقط: يمكن
# استعادة التدهور اللطيف عبر S3_ALLOW_FILE_FALLBACK=1. غياب S3 (تطوير) يبقى file://. v3-Finding-9
S3_ALLOW_FILE_FALLBACK = os.getenv("S3_ALLOW_FILE_FALLBACK", "false")


def _allow_file_fallback() -> bool:
    return str(S3_ALLOW_FILE_FALLBACK).strip().lower() in ("1", "true", "yes", "on")


def _s3_endpoint_decision():
    try:
        decision = resolve_configured_s3_endpoint(
            S3_ENDPOINT,
            S3_USE_SSL,
            S3_ALLOW_PLAINTEXT_INTERNAL,
            S3_ALLOW_PLAINTEXT_LOOPBACK,
        )
        require_path_style_service_root(decision, S3_BUCKET)
        return decision
    except EndpointPolicyError as exc:
        raise ObjectStoreUploadError(
            f"unsafe S3 endpoint configuration: {exc}{hint_for(exc)}"
        ) from exc


def _use_ssl() -> bool:
    return _s3_endpoint_decision().tls


def _endpoint_url() -> str:
    return _s3_endpoint_decision().endpoint_url


def enabled() -> bool:
    """True إذا ضُبط S3_BUCKET و S3_ENDPOINT.

    ملاحظة: لا نطلب S3_ACCESS_KEY/S3_SECRET_KEY هنا حتى لا يفشل docker compose
    أو الاستيراد في بيئات التطوير التي لا تستخدم S3. عند تفعيل S3 فعلياً بدون
    مفاتيح، يفشل upload_cog برسالة صريحة بدلاً من تدهور صامت إلى file://.
    """
    return bool(S3_BUCKET.strip()) and bool(S3_ENDPOINT.strip())


def gdal_configure() -> None:
    """يضبط متغيّرات بيئة GDAL/AWS كي تعمل rasterio `/vsis3/` ضدّ MinIO.

    آمنٌ للاستدعاء دائماً (no-op إن لم يكن enabled()). يُستدعى مرّة عند الاستيراد.
    """
    if S3_BUCKET.strip() and not S3_ENDPOINT.strip():
        raise ObjectStoreUploadError("S3 bucket configured without S3 endpoint")
    if not enabled():
        return
    decision = _s3_endpoint_decision()
    os.environ["AWS_S3_ENDPOINT"] = decision.authority
    if S3_ACCESS_KEY:
        os.environ["AWS_ACCESS_KEY_ID"] = S3_ACCESS_KEY
    if S3_SECRET_KEY:
        os.environ["AWS_SECRET_ACCESS_KEY"] = S3_SECRET_KEY
    os.environ["AWS_DEFAULT_REGION"] = S3_REGION
    os.environ["AWS_HTTPS"] = "YES" if decision.tls else "NO"
    # MinIO يستخدم path-style (bucket في المسار) لا virtual-hosting (bucket في النطاق).
    os.environ["AWS_VIRTUAL_HOSTING"] = "FALSE"
    # تحسين القراءة الجزئيّة من /vsis3 (لا فهرسة دليل عند الفتح).
    os.environ["GDAL_DISABLE_READDIR_ON_OPEN"] = "EMPTY_DIR"
    os.environ["CPL_VSIL_CURL_ALLOWED_EXTENSIONS"] = ".tif"


def open_image(path: str, **options):
    """``rasterio.open`` for a stored image, whose failure is not remembered.

    GDAL remembers what it read of an object, and also that it could not read it: after one failed
    answer the image stayed unreadable until the process ended. An open without the cache, whatever
    it finds, drops what is remembered of this image alone: the next one asks the store again.
    The cache itself stays: without it each open reads the header anew, and one tile waits for the
    download of another while it holds the interpreter's lock.
    """
    import rasterio  # after this module: it names its own certificates when it is imported

    try:
        return rasterio.open(path, **options)
    except rasterio.errors.RasterioIOError:
        if str(path).startswith("/vsis3/"):
            with (
                rasterio.Env(CPL_VSIL_CURL_NON_CACHED=path, **_ASK_ONCE),
                contextlib.suppress(Exception),
            ):
                rasterio.open(path).close()
        raise


_ASK_ONCE = {
    "GDAL_HTTP_MAX_RETRY": "0",
    "GDAL_HTTP_TIMEOUT": "2",
    "GDAL_HTTP_CONNECTTIMEOUT": "2",
}


@contextlib.contextmanager
def open_remembered(path: str):
    """What GDAL still holds of an image whose store has just not answered: it is not waited for
    a second time."""
    import rasterio

    with rasterio.Env(**_ASK_ONCE), open_image(path) as src:
        yield src


@contextlib.contextmanager
def open_to_decide(path: str, *, within: float = 60, **options):
    """``rasterio.open`` over the bytes the store gives now, for an answer to decide on.

    Once GDAL has read an object it answers from memory, and asks nobody: an image deleted or
    replaced since, or behind a store that is down, would still be decided on. One request for the
    whole object leaves no memory in between and cannot mix two versions of it.

    ``FileNotFoundError``: the store holds no such image. ``ConnectionError``: it did not say, or
    the image did not arrive ``within`` so many seconds.
    """
    if not str(path).startswith("/vsis3/"):
        with open_image(path, **options) as src:
            yield src
        return
    import rasterio

    with tempfile.NamedTemporaryFile(suffix=".tif") as copy:
        _fetch(path, copy, within)
        with rasterio.open(copy.name, **options) as src:
            yield src


# A store that lets a request wait holds one of the few readers for as long: after one such wait the
# next readers of that image are told at once, and it is asked for again when this has passed. One
# slow image is not a silent store: the others are refused with it only when none of them came
# while the last attempt waited. Who waits longer, a decision, still asks for an image that the map
# gave up.
SILENT_FOR_S = 10
_silent_until: dict[tuple, float] = {}
_answered_at: dict[tuple, float] = {}


def _fetch(path: str, copy, within: float) -> None:
    bucket, _, key = path[len("/vsis3/") :].partition("/")
    begun, settings = time.monotonic(), _settings()
    until, limits = begun + within, READ_LIMITS if within < 60 else DECISION_LIMITS
    waits = READ_LIMITS["read_timeout"], DECISION_LIMITS["read_timeout"]
    images = {wait: (*settings, path, wait) for wait in waits}
    told = [settings, *(images[wait] for wait in waits if wait >= limits["read_timeout"])]
    if time.monotonic() < max(_silent_until.get(one, 0) for one in told):
        raise ConnectionError("image store did not answer a moment ago")

    def read(size):
        if time.monotonic() > until:
            raise TimeoutError
        return body.read(size)

    try:
        with closing(_reader(limits).get_object(Bucket=bucket, Key=key)["Body"]) as body:
            shutil.copyfileobj(SimpleNamespace(read=read), copy, 64 * 1024)
        _answered_at[settings] = time.monotonic()
        for one in (settings, *images.values()):
            _silent_until.pop(one, None)
        copy.flush()
    except Exception as exc:  # noqa: BLE001 - whatever stopped it, only "no such key" is an answer
        answer = getattr(exc, "response", None) or {}
        if (answer.get("Error") or {}).get("Code") == "NoSuchKey":
            raise FileNotFoundError("image not in the store") from exc
        # The number tells a full disk here from a store that is down.
        said = type(exc).__name__, getattr(exc, "errno", None)
        logger.warning("image store did not answer: %s (errno %s)", *said)
        if said[0] in ("ConnectTimeoutError", "ReadTimeoutError"):
            now = time.monotonic()
            for one, end in list(_silent_until.items()):
                if end < now:
                    _silent_until.pop(one, None)
            _silent_until[images[limits["read_timeout"]]] = now + SILENT_FOR_S
            if _answered_at.get(settings, 0) < now - limits["read_timeout"]:
                _silent_until[settings] = now + SILENT_FOR_S
        raise ConnectionError("image store did not answer") from exc


# R9: بلا مهلة، قراءة GDAL HTTP (/vsicurl · /vsis3) من COG بطيء تنتظر بلا حدّ وتحبس خيطاً.
# افتراضات محافظة يغلبها ضبط المشغّل للمتغيّر نفسه (setdefault) — GDAL يقرأ البيئة كإعداد.
GDAL_HTTP_DEFAULTS = {
    "GDAL_HTTP_TIMEOUT": "30",
    "GDAL_HTTP_CONNECTTIMEOUT": "10",
    "GDAL_HTTP_MAX_RETRY": "2",
    "GDAL_HTTP_RETRY_DELAY": "1",
}


def gdal_http_defaults() -> None:
    """Bound every GDAL HTTP read; an operator-set variable of the same name wins."""
    # Rasterio can otherwise select certifi instead of the operator's CA bundle.
    for name, bundle in (
        ("CURL_CA_BUNDLE", os.getenv("CURL_CA_BUNDLE")),
        ("SSL_CERT_FILE", os.getenv("SSL_CERT_FILE")),
    ):
        if bundle and os.path.isfile(bundle):
            os.environ.setdefault("GDAL_CURL_CA_BUNDLE", bundle)
            break
        if bundle:  # GDAL would refuse every connection
            logger.warning("%s names no file; GDAL does not use it", name)
    if trusted := os.getenv("GDAL_CURL_CA_BUNDLE"):
        os.environ.setdefault("AWS_CA_BUNDLE", trusted)  # boto reads the same store
    for key, value in GDAL_HTTP_DEFAULTS.items():
        os.environ.setdefault(key, value)


class ObjectStoreUploadError(RuntimeError):
    """رفع COG إلى S3 المُهيّأة فشل — fail-closed (لا تدهور صامت إلى file://)."""


def upload_cog(local_path: str, key: str) -> str:
    """يرفع COG محلّي إلى الدلو تحت `key` ويُرجِع `s3://{bucket}/{key}`.

    إن لم يكن enabled() (بلا S3 — تطوير) يُرجِع `file://{local_path}` مباشرة (سلوك
    مشروع). أمّا حين تكون S3 مُهيّأة والرفع يفشل فهذا خطأ بنية حقيقيّ: نرفع
    ``ObjectStoreUploadError`` (fail-closed) بدل إرجاع file:// غير القابل للخدمة
    عبر المضيفين — إلّا إذا ضُبط S3_ALLOW_FILE_FALLBACK=1 (تطوير) فنتدهور بتحذير عالٍ.
    """
    if S3_BUCKET.strip() and not S3_ENDPOINT.strip():
        raise ObjectStoreUploadError("S3 bucket configured without S3 endpoint")
    if not enabled():
        return f"file://{local_path}"
    _s3_endpoint_decision()  # a rejected endpoint raises here, before any file:// degradation
    if not S3_ACCESS_KEY or not S3_SECRET_KEY:
        # S3 مُهيّأة (bucket/endpoint) لكن بلا مفاتيح: fail-closed افتراضاً كبقيّة أخطاء
        # الرفع — إلّا إذا سُمِح fallback (تطوير) فنتدهور إلى file:// بتحذير (لا رفع صامت
        # ولا استثناء يكسر التطوير حين S3_ALLOW_FILE_FALLBACK=1).
        msg = (
            "S3_BUCKET/S3_ENDPOINT are configured but S3_ACCESS_KEY/S3_SECRET_KEY are missing; "
            "set S3_SECRET_KEY in .env or leave S3_BUCKET empty for local file:// storage"
        )
        if _allow_file_fallback():
            logger.warning("%s — S3_ALLOW_FILE_FALLBACK ⇒ file://%s", msg, local_path)
            return f"file://{local_path}"
        raise ObjectStoreUploadError(msg)
    try:
        client = _client()
        # أنشئ الدلو إن لم يكن موجوداً (best-effort — قد يكون موجوداً سلفاً).
        try:
            client.head_bucket(Bucket=S3_BUCKET)
        except Exception:  # noqa: BLE001 — الدلو غير موجود/لا صلاحية رأس → جرّب الإنشاء
            try:
                client.create_bucket(Bucket=S3_BUCKET)
            except Exception as _ce:  # noqa: BLE001 — قد يكون موجوداً (سباق) أو لا صلاحية
                logger.warning("create_bucket(%s) failed (continuing): %s", S3_BUCKET, _ce)
        client.upload_file(local_path, S3_BUCKET, key)
        return f"s3://{S3_BUCKET}/{key}"
    except Exception as _e:  # noqa: BLE001 — نقرّر حسب سياسة fail-closed أدناه
        if _allow_file_fallback():
            logger.warning(
                "upload_cog to s3://%s/%s failed; S3_ALLOW_FILE_FALLBACK ⇒ file://%s (تطوير): %s",
                S3_BUCKET,
                key,
                local_path,
                _e,
            )
            return f"file://{local_path}"
        # fail-closed: S3 مُهيّأة لكنّ الرفع فشل ⇒ لا نُخزِّن URL غير قابل للخدمة.
        logger.error(
            "upload_cog to s3://%s/%s failed — fail-closed (لا file:// صامت): %s",
            S3_BUCKET,
            key,
            _e,
        )
        raise ObjectStoreUploadError(f"S3 upload failed for s3://{S3_BUCKET}/{key}: {_e}") from _e


# A store that hangs is given up before the browser gives up on the map (15 s).
READ_LIMITS = {"connect_timeout": 2, "read_timeout": 4, "retries": {"total_max_attempts": 2}}
# A decision has nothing to fall back on: it waits longer for the first byte of a busy store,
# and still ends before the browser gives up.
DECISION_LIMITS = READ_LIMITS | {"read_timeout": 6}
_readers: dict[tuple, object] = {}
_reader_lock = threading.Lock()


def _settings() -> tuple:
    return S3_ENDPOINT, S3_USE_SSL, S3_ACCESS_KEY, S3_SECRET_KEY, S3_REGION


def _reader(limits: dict | None = None):
    """The client that reads images: kept, because making one costs more than reading an image."""
    limits = limits or READ_LIMITS
    settings, wait = _settings(), limits["read_timeout"]
    with _reader_lock:
        if (settings, wait) not in _readers:
            for old in [key for key in _readers if key[0] != settings]:
                del _readers[old]
            _readers[settings, wait] = _client(**limits)
        return _readers[settings, wait]


def _client(**limits):
    """S3 client for the configured store; path-style, as MinIO needs."""
    import boto3
    from botocore.client import Config

    return boto3.client(
        "s3",
        endpoint_url=_endpoint_url(),
        aws_access_key_id=S3_ACCESS_KEY or None,
        aws_secret_access_key=S3_SECRET_KEY or None,
        region_name=S3_REGION,
        use_ssl=_use_ssl(),
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}, **limits),
    )


def version(uri: str) -> tuple:
    """What tells one version of a stored file from the next. An unreadable file raises."""
    if uri.startswith("s3://"):
        bucket, _, key = uri[len("s3://") :].partition("/")
        return ("etag", _reader().head_object(Bucket=bucket, Key=key)["ETag"])
    seen = os.stat(to_gdal_path(uri))
    return seen.st_dev, seen.st_ino, seen.st_size, seen.st_mtime_ns, seen.st_ctime_ns


def sha256(uri: str, seen: tuple) -> str:
    """SHA-256 of the bytes of the version ``seen`` (from :func:`version`). Blocking."""
    if uri.startswith("s3://"):
        bucket, _, key = uri[len("s3://") :].partition("/")
        stream = _reader().get_object(Bucket=bucket, Key=key, IfMatch=seen[1])["Body"]
    else:
        stream = open(to_gdal_path(uri), "rb")  # noqa: SIM115 - closed below with the remote one
    found = hashlib.sha256()
    with closing(stream):
        while chunk := stream.read(1024 * 1024):
            found.update(chunk)
    return found.hexdigest()


def to_gdal_path(uri: str) -> str:
    """يحوّل URI مخزَّن إلى مسار تفهمه rasterio.open / tile_render.

    `s3://b/k` → `/vsis3/b/k`؛ `file://p` → `p`؛ أيّ شيء آخر يُعاد كما هو.
    """
    if uri.startswith("s3://"):
        return "/vsis3/" + uri[len("s3://") :]
    if uri.startswith("file://"):
        return uri[len("file://") :]
    return uri


def exists_locally(uri: str) -> bool:
    """فحص التوافر: لـ`file://` نفحص القرص؛ لـ`s3://`/`/vsis3` نُرجِع True
    (نؤجّل التحقّق من الوجود إلى rasterio — لا نستعلم عن الكائن هنا).

    ما ليس ملفّاً عاديّاً (أنبوب، مجلّد) غير متاح: فتحُ GDAL لأنبوب ينتظر بلا حدّ. ويفتح GDAL المسار
    بعد هذا الفحص بنفسه، فمجلّد الصور يجب ألّا يكتب فيه غير هذه الخدمة."""
    if uri.startswith("file://"):
        return os.path.isfile(uri[len("file://") :])
    if uri.startswith("s3://") or uri.startswith("/vsis3"):
        return True
    # مسار قرص خام (بلا scheme) — افحصه كما هو.
    return os.path.isfile(uri)


# اضبط GDAL مرّة عند الاستيراد (S3 no-op إن لم يُضبط؛ مهلات HTTP دائماً).
gdal_http_defaults()
gdal_configure()
