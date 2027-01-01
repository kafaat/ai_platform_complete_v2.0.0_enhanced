"""تخزين كائنات اختياري (S3/MinIO) لـCOGs المؤشّرات المقصوصة.

الهدف: جعل تخزين الـCOG قابلاً للتوصيل (pluggable) ليكون النظام قابلاً للتوسّع
أفقيّاً. اليوم يُكتب الـCOG على القرص المحلّي (UPLOAD_DIR) ويُخزَّن cog_url
كـ`file:///path` — وهذا لا يعمل عبر عدّة مضيفين (COG على مضيف ليس على آخر).

عند ضبط S3 (S3_BUCKET + S3_ENDPOINT) نرفع الـCOG ونخزّن `s3://bucket/key`،
وقراءة صور الحقول من S3 تتمّ بنطاقات مشروطة بنسخة الملفّ. عند عدم الضبط نُبقي سلوك `file://` الحالي
حرفيّاً دون أيّ تغيير.

⚠ boto3 اختياريّ: مطلوب فقط عند ضبط S3_*؛ مسار file:// يعمل دونه. لذا
import boto3 محروس داخل الدوالّ (try/except) كي يستورد هذا الموديول بلا boto3.
"""

from __future__ import annotations

import hashlib
import inspect
import io
import logging
import os
import re
import shutil
import time
from contextlib import closing, contextmanager
from functools import lru_cache
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4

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
    # Importing Rasterio names its own certificates here unless some are named already, and the
    # sources of an operator behind a private authority were then refused. As in curl, the file
    # replaces the public authorities: it has to hold them too where public sources are read.
    for name in ("CURL_CA_BUNDLE", "SSL_CERT_FILE"):
        bundle = os.getenv(name, "")
        if os.path.isfile(bundle) and os.path.getsize(bundle):
            os.environ.setdefault("GDAL_CURL_CA_BUNDLE", bundle)
            break
    for key, value in GDAL_HTTP_DEFAULTS.items():
        os.environ.setdefault(key, value)


class ObjectStoreUploadError(RuntimeError):
    """رفع COG إلى S3 المُهيّأة فشل — fail-closed (لا تدهور صامت إلى file://)."""


# Protect the full UUID names used by new NDVI uploads and the legacy short names.
_WRITTEN_ONCE = re.compile(r"ndvi_(?:[0-9a-f]{32}|[0-9a-f]{8})\.tif")
_BUSY_WAITS = (0.2, 0.5, 1.0)


def _write_once(client, local_path: str, key: str) -> None:
    """One conditional write; a lost response is safe only if the bytes match."""
    for wait in (*_BUSY_WAITS, None):
        try:
            with open(local_path, "rb") as body:
                client.put_object(Bucket=S3_BUCKET, Key=key, Body=body, IfNoneMatch="*")
            return
        except Exception as exc:  # noqa: BLE001 — inspect status, not SDK text
            response = getattr(exc, "response", {}) or {}
            status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status == 409 and wait is not None:
                time.sleep(wait)
                continue
            if status != 412:
                raise
            # A previous write may have succeeded while its response was lost. A
            # single GET is compared in bounded blocks; never overwrite on mismatch.
            with (
                open(local_path, "rb") as body,
                closing(client.get_object(Bucket=S3_BUCKET, Key=key)["Body"]) as remote,
            ):
                while True:
                    chunk = remote.read(1024 * 1024)
                    if not chunk:
                        if not body.read(1):
                            return
                        break
                    if chunk != body.read(len(chunk)):
                        break
            raise ObjectStoreUploadError("NDVI object already holds different bytes") from None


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
            logger.warning("%s — using S3_ALLOW_FILE_FALLBACK", msg)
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
                logger.warning("S3 create_bucket failed (continuing): %s", type(_ce).__name__)
        if _WRITTEN_ONCE.fullmatch(key.rpartition("/")[2]):
            _write_once(client, local_path, key)
        else:
            client.upload_file(local_path, S3_BUCKET, key)
        return f"s3://{S3_BUCKET}/{key}"
    except Exception as exc:  # noqa: BLE001 — SDK messages can include credentials or URLs
        kind = type(exc).__name__
    if _allow_file_fallback():
        logger.warning("S3 upload failed (%s), using S3_ALLOW_FILE_FALLBACK", kind)
        return f"file://{local_path}"
    logger.error("S3 upload failed (%s)", kind)
    # Raising outside the handler also keeps the SDK error out of __context__.
    raise ObjectStoreUploadError("S3 upload failed") from None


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


class StoreUnavailable(OSError):
    """The image store itself could not answer a read."""


class ImageMissing(OSError):
    """The initial S3 HEAD could not find this object. No bytes have been read."""


def require_image_bucket(path: str) -> None:
    """An ambiguous HEAD 404 must not allow a substitute if the bucket itself is gone."""
    bucket = to_gdal_path(path).removeprefix("/vsis3/").partition("/")[0]
    try:
        _read_client().head_bucket(Bucket=bucket)
        return
    except Exception:  # noqa: BLE001 — do not expose the SDK error
        pass
    raise StoreUnavailable("image store unavailable") from None


def _read_error(exc, *, initial=False):
    response = getattr(exc, "response", {}) or {}
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    code = response.get("Error", {}).get("Code")
    if initial and status == 404 and code != "NoSuchBucket":
        return ImageMissing("image missing")
    if status in (404, 412, 416) and code != "NoSuchBucket":
        return OSError("image missing or changed")
    return StoreUnavailable("image store unavailable")


# lru_cache runs simultaneous first calls side by side; building a client is slow CPU work.
_image_client_lock = Lock()


# Bound the SDK connection pool to one store. Only the transport is reused across opens.
@lru_cache(maxsize=1)
def _image_client(endpoint, region, access, secret, bundle, connect, timeout, retries):
    import boto3
    from botocore.client import Config

    return boto3.session.Session().client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access or None,
        aws_secret_access_key=secret or None,
        region_name=region,
        verify=bundle,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            # GDAL reads 0 as "no limit" and takes a decimal count; botocore refuses both.
            connect_timeout=float(connect) or None,
            read_timeout=float(timeout) or None,
            retries={"max_attempts": int(float(retries)), "mode": "standard"},
        ),
    )


def _read_client():
    if not enabled():
        raise OSError("image store unavailable")
    with _image_client_lock:
        return _image_client(
            _endpoint_url(),
            S3_REGION,
            S3_ACCESS_KEY,
            S3_SECRET_KEY,
            # GDAL_CURL_CA_BUNDLE can be a default set by importing Rasterio.
            os.getenv("AWS_CA_BUNDLE", "")
            or os.getenv("CURL_CA_BUNDLE", "")
            or os.getenv("SSL_CERT_FILE", "")
            or os.getenv("GDAL_CURL_CA_BUNDLE", "")
            or None,
            os.getenv(
                "GDAL_HTTP_CONNECTTIMEOUT",
                GDAL_HTTP_DEFAULTS["GDAL_HTTP_CONNECTTIMEOUT"],
            ),
            os.getenv("GDAL_HTTP_TIMEOUT", GDAL_HTTP_DEFAULTS["GDAL_HTTP_TIMEOUT"]),
            os.getenv("GDAL_HTTP_MAX_RETRY", GDAL_HTTP_DEFAULTS["GDAL_HTTP_MAX_RETRY"]),
        )


class _RangeReader(io.RawIOBase):
    """A seekable view, independent even if GDAL opens the same file twice."""

    def __init__(self, size, fetch):
        self.size, self.fetch, self.offset = size, fetch, 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.offset

    def seek(self, offset, whence=0):
        position = (0, self.offset, self.size)[whence] + offset
        if position < 0:
            raise OSError("invalid image offset")
        self.offset = position
        return position

    def readinto(self, buffer):
        count = min(len(buffer), self.size - self.offset)
        if count <= 0:
            return 0
        data = self.fetch(self.offset, count)
        buffer[: len(data)] = data
        self.offset += len(data)
        return len(data)


@contextmanager
def open_image(path, **options):
    """Open one image for reading. A cached GDAL response is no proof of availability.

    For S3 each open has its own file name and buffers, with every range pinned to the
    same ETag. GDAL must not resolve sidecars under unrelated or mutable object names.
    """
    import rasterio

    name = os.fspath(path)
    if not name.startswith(("s3://", "/vsis3/")):
        local = to_gdal_path(name)
        if os.path.exists(local) and not os.path.isfile(local):
            # GDAL waits on a pipe for ever, and holds one of the few image threads.
            raise OSError("image is not a file")
        with rasterio.open(path, **options) as src:
            yield src
        return

    bucket, _, key = to_gdal_path(name).removeprefix("/vsis3/").partition("/")
    head_error = None
    try:
        client = _read_client()
        meta = client.head_object(Bucket=bucket, Key=key)
    except Exception as exc:  # noqa: BLE001 - never forward SDK messages, URLs or response bodies
        head_error = _read_error(exc, initial=True)
    if head_error is not None:
        raise head_error from None
    size, etag = meta.get("ContentLength"), meta.get("ETag")
    if (
        type(size) is not int
        or size <= 0
        or not isinstance(etag, str)
        or not re.fullmatch(r'"[!#-~]+"', etag)
    ):
        raise OSError("missing image identity")

    failed = None

    @lru_cache(maxsize=2)
    def fetch(start, count):
        nonlocal failed
        if failed:
            return b""
        end = start + count - 1
        try:
            response = client.get_object(
                Bucket=bucket, Key=key, IfMatch=etag, Range=f"bytes={start}-{end}"
            )
            with closing(response["Body"]) as body:
                if (
                    response.get("ETag") != etag
                    or response.get("ContentRange") != f"bytes {start}-{end}/{size}"
                    or response.get("ContentLength") != count
                ):
                    failed = OSError("image version or range changed")
                    return b""
                data = body.read(count + 1)
                if len(data) != count:
                    failed = OSError("incomplete image range")
                    return b""
                return data
        except Exception as exc:  # noqa: BLE001 - don't let an SDK exception cross a GDAL callback
            failed = _read_error(exc)
            return b""

    filename = f"{uuid4().hex}.tif"

    def opener(requested, mode="rb"):
        if os.fspath(requested) != filename or mode not in ("r", "rb"):
            raise FileNotFoundError(requested)
        return io.BufferedReader(_RangeReader(size, fetch), buffer_size=128 * 1024)

    try:
        if "opener" in inspect.signature(rasterio.open).parameters:
            with rasterio.open(filename, opener=opener, **options) as src:
                yield src
        else:
            # Older Rasterio has no opener. Stage this version only for this read, off heap.
            with TemporaryDirectory() as work:
                local = os.path.join(work, filename)
                with opener(filename) as stream, open(local, "xb") as target:
                    shutil.copyfileobj(stream, target, 1024 * 1024)
                if failed is None:
                    with rasterio.open(local, **options) as src:
                        yield src
    finally:
        fetch.cache_clear()
        if failed:
            # Even a format driver that tolerated a short read cannot certify the result.
            raise failed from None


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
    (نؤجّل التحقّق من الوجود إلى rasterio — لا نستعلم عن الكائن هنا)."""
    if uri.startswith("file://"):
        return os.path.isfile(uri[len("file://") :])
    if uri.startswith("s3://") or uri.startswith("/vsis3"):
        return True
    # مسار قرص خام (بلا scheme) — افحصه كما هو.
    return os.path.isfile(uri)


# اضبط GDAL مرّة عند الاستيراد (S3 no-op إن لم يُضبط؛ مهلات HTTP دائماً).
gdal_http_defaults()
gdal_configure()


def zarr_commit_key(identity):
    """Address a publication only by the complete versioned owner identity."""
    import json

    required = (
        "tenant_id",
        "field_id",
        "indicator",
        "acquisition_date",
        "asset_id",
        "row_version",
        "scene_id",
        "geometry_revision",
        "field_geometry_hash",
        "algorithm_version",
        "qa_mask_version",
    )
    if set(identity) != set(required) or not all(identity.values()):
        raise ValueError("incomplete_zarr_identity")
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return "zarr/commits/v1/" + hashlib.sha256(encoded).hexdigest()


def _zarr_anchor(anchor):
    if not isinstance(anchor, str) or not re.fullmatch("[a-f0-9]{64}", anchor):
        raise ValueError("invalid_zarr_anchor")
    return anchor.encode("ascii")


def commit_zarr_generation(client, identity, anchor, *, verify_ready):
    """Commit one immutable manifest reference after verifying staged content and owner.

    Callers must resolve the current owner row on each read. A pointer is not a
    substitute for tenant authorization, a snapshot lease or an inventory check.
    """
    from pathlib import Path

    key = zarr_commit_key(identity)
    data = _zarr_anchor(anchor)
    if not enabled() or not S3_BUCKET or _allow_file_fallback():
        raise StoreUnavailable("conditional object store required")
    with TemporaryDirectory() as folder:
        marker = Path(folder) / "anchor"
        marker.write_bytes(data)
        if verify_ready(identity, anchor) is not True:
            raise ValueError("unverified_zarr_generation")
        _write_once(client, str(marker), key)
    return key


def require_zarr_generation(client, identity, anchor):
    """Refuse missing, replaced or malformed commit markers before using chunks."""
    expected = _zarr_anchor(anchor)
    key = zarr_commit_key(identity)
    with closing(client.get_object(Bucket=S3_BUCKET, Key=key)["Body"]) as stream:
        if stream.read(65) != expected:
            raise ValueError("zarr_commit_mismatch")
    return key
