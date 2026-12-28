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

import hashlib
import logging
import os
from contextlib import closing
import re
import time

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
    # GDAL remembers what it read of an object, and also that it could not read it: after one failed
    # answer of the store the image stayed unreadable until the process ended. Every open asks again.
    # Prefixes an operator lists are kept.
    prefix, listed = f"/vsis3/{S3_BUCKET}/", os.environ.get("CPL_VSIL_CURL_NON_CACHED", "")
    if prefix not in listed.split(":"):
        os.environ["CPL_VSIL_CURL_NON_CACHED"] = f"{listed}:{prefix}".lstrip(":")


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
    bundle = os.getenv("CURL_CA_BUNDLE") or os.getenv("SSL_CERT_FILE")
    if bundle:
        os.environ.setdefault("GDAL_CURL_CA_BUNDLE", bundle)
    for key, value in GDAL_HTTP_DEFAULTS.items():
        os.environ.setdefault(key, value)


class ObjectStoreUploadError(RuntimeError):
    """رفع COG إلى S3 المُهيّأة فشل — fail-closed (لا تدهور صامت إلى file://)."""


#: The file name of an NDVI image. Figures prepared from it are given out by this name without
#: opening it again (``layer_lookup.stored_object_key``), so it must never come to mean another image.
WRITTEN_ONCE = re.compile(r"ndvi_[0-9a-f]{8}\.tif")


#: Seconds between the attempts of a write that met another one of the same name (409).
_BUSY_WAITS = (0.2, 0.5, 1.0)


def _write_once(client, local_path: str, key: str) -> None:
    """Store an image under a name nobody has used; the store itself decides, in one step."""
    for wait in (*_BUSY_WAITS, None):
        try:
            with open(local_path, "rb") as body:
                client.put_object(Bucket=S3_BUCKET, Key=key, Body=body, IfNoneMatch="*")
            return
        except Exception as exc:  # noqa: BLE001 — botocore's ClientError, imported only with boto3
            status = (getattr(exc, "response", None) or {}).get("ResponseMetadata", {})
            status = status.get("HTTPStatusCode")
            if status == 409 and wait is not None:
                time.sleep(wait)  # S3 asks for a repeat; the condition still decides
                continue
            if status == 409:
                raise ObjectStoreUploadError(
                    f"the store answered 409 to {len(_BUSY_WAITS) + 1} attempts: "
                    f"another write of this name did not end ({exc})"
                ) from exc
            if status in (400, 501):
                raise ObjectStoreUploadError(
                    f"the store answered {status} to a write that must not replace anything; "
                    f"NDVI images need a store that supports If-None-Match on PutObject ({exc})"
                ) from exc
            if status != 412:
                raise
            # boto3 repeats a request whose answer was lost, and then finds its own first one.
            with open(local_path, "rb") as body:
                remote = client.get_object(Bucket=S3_BUCKET, Key=key)["Body"]
                try:
                    while True:
                        chunk = remote.read(1024 * 1024)
                        if chunk == b"" and not body.read(1):
                            return
                        if not chunk or chunk != body.read(len(chunk)):
                            raise ObjectStoreUploadError(
                                "this name already holds another image"
                            ) from exc
                finally:
                    remote.close()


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
        if WRITTEN_ONCE.fullmatch(key.rpartition("/")[2]):
            _write_once(client, local_path, key)
        else:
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


def _client():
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
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def version(uri: str) -> tuple:
    """What tells one version of a stored file from the next. An unreadable file raises."""
    if uri.startswith("s3://"):
        bucket, _, key = uri[len("s3://") :].partition("/")
        return ("etag", _client().head_object(Bucket=bucket, Key=key)["ETag"])
    seen = os.stat(to_gdal_path(uri))
    return seen.st_dev, seen.st_ino, seen.st_size, seen.st_mtime_ns, seen.st_ctime_ns


def sha256(uri: str, seen: tuple) -> str:
    """SHA-256 of the bytes of the version ``seen`` (from :func:`version`). Blocking."""
    if uri.startswith("s3://"):
        bucket, _, key = uri[len("s3://") :].partition("/")
        stream = _client().get_object(Bucket=bucket, Key=key, IfMatch=seen[1])["Body"]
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
