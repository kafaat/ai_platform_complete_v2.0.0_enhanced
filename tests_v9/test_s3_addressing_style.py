"""S3_ADDRESSING_STYLE: path (default, MinIO) or virtual (opt-in, Railway Buckets).

One validated server-side decision drives boto3 (``upload_cog``), GDAL ``/vsis3/`` reads
(``gdal_configure``) and the legacy TiTiler gate. No network: botocore's HTTP send is replaced
by a recorder, and GDAL's variables are read back from ``os.environ``.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
OBJECT_STORE = ROOT / "services" / "raster-service" / "object_store.py"
GATE = ROOT / "shared" / "storage" / "gdal_s3_env_gate.py"
RAILWAY = "https://t3.storageapi.dev"
BUCKET = "sahool-rasters-jdhhd8oe18xi"
_AWS = ("AWS_S3_ENDPOINT", "AWS_HTTPS", "AWS_VIRTUAL_HOSTING")


def _load_store(monkeypatch, **env):
    for k in (
        "S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY", "S3_SECRET_KEY", "S3_REGION", "S3_USE_SSL",
        "S3_ADDRESSING_STYLE", "S3_ALLOW_PLAINTEXT_INTERNAL", "S3_ALLOW_PLAINTEXT_LOOPBACK",
        "S3_ALLOW_FILE_FALLBACK", *_AWS,
    ):  # fmt: skip
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location("object_store_under_test", OBJECT_STORE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # gdal_configure() runs at import, as in production
    return module


def _railway(**extra):
    return {
        "S3_ENDPOINT": RAILWAY,
        "S3_BUCKET": BUCKET,
        "S3_ACCESS_KEY": "test-access",
        "S3_SECRET_KEY": "test-secret",
        "S3_REGION": "auto",
        **extra,
    }


def _minio(**extra):
    return {
        "S3_ENDPOINT": "http://sahool-minio:9000",
        "S3_ALLOW_PLAINTEXT_INTERNAL": "true",
        "S3_BUCKET": "sahool-rasters",
        "S3_ACCESS_KEY": "test-access",
        "S3_SECRET_KEY": "test-secret",
        **extra,
    }


@pytest.fixture
def recorded_urls(monkeypatch):
    """Replace botocore's transport; record every request URL, answer 200."""
    from botocore.awsrequest import AWSResponse
    from botocore.httpsession import URLLib3Session

    urls: list[str] = []

    class _Raw:
        def stream(self, *a, **k):
            return iter(())

        def read(self, *a, **k):
            return b""

    def _send(self, request):
        urls.append(request.url)
        return AWSResponse(request.url, 200, {}, _Raw())

    monkeypatch.setattr(URLLib3Session, "send", _send)
    return urls


def _upload(store, tmp_path):
    f = tmp_path / "a.tif"
    f.write_bytes(b"x")
    assert store.upload_cog(str(f), "tenant/a.tif") == f"s3://{store.S3_BUCKET}/tenant/a.tif"


# ── default and path: MinIO unchanged ───────────────────────────────────────
@pytest.mark.parametrize("style", [None, "", "path", " PATH "])
def test_default_and_path_keep_minio_semantics(monkeypatch, recorded_urls, tmp_path, style):
    extra = {} if style is None else {"S3_ADDRESSING_STYLE": style}
    store = _load_store(monkeypatch, **_minio(**extra))
    assert os.environ["AWS_VIRTUAL_HOSTING"] == "FALSE"
    assert os.environ["AWS_S3_ENDPOINT"] == "sahool-minio:9000"
    assert os.environ["AWS_HTTPS"] == "NO"
    _upload(store, tmp_path)
    assert recorded_urls and all(
        u.startswith("http://sahool-minio:9000/sahool-rasters") for u in recorded_urls
    )


def test_railway_endpoint_with_default_style_is_still_path(monkeypatch, recorded_urls, tmp_path):
    store = _load_store(monkeypatch, **_railway())
    assert os.environ["AWS_VIRTUAL_HOSTING"] == "FALSE"
    _upload(store, tmp_path)
    assert all(u.startswith(f"{RAILWAY}/{BUCKET}") for u in recorded_urls)


# ── virtual: Railway bucket ─────────────────────────────────────────────────
def test_virtual_style_boto3_url_and_gdal_config_agree(monkeypatch, recorded_urls, tmp_path):
    store = _load_store(monkeypatch, **_railway(S3_ADDRESSING_STYLE="virtual"))
    # GDAL range reads: endpoint authority is the service root, bucket goes in the host.
    assert os.environ["AWS_VIRTUAL_HOSTING"] == "TRUE"
    assert os.environ["AWS_S3_ENDPOINT"] == "t3.storageapi.dev"
    assert os.environ["AWS_HTTPS"] == "YES"
    assert os.environ["AWS_DEFAULT_REGION"] == "auto"
    assert store.to_gdal_path(f"s3://{BUCKET}/tenant/a.tif") == f"/vsis3/{BUCKET}/tenant/a.tif"
    # boto3 upload: the same decision, bucket as sub-domain, key in the path.
    _upload(store, tmp_path)
    assert recorded_urls
    assert all(u.startswith(f"https://{BUCKET}.t3.storageapi.dev/") for u in recorded_urls)
    assert all(f"/{BUCKET}/" not in u for u in recorded_urls)
    assert any(u.endswith("/tenant/a.tif") for u in recorded_urls)


# ── fail closed ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "bad", ["virtual-hosted", "vhost", "true", "1", "auto", "dns", "path,virtual"]
)
def test_invalid_value_fails_closed_at_import_and_never_degrades(monkeypatch, bad):
    with pytest.raises(Exception, match="invalid_addressing_style"):
        _load_store(monkeypatch, **_railway(S3_ADDRESSING_STYLE=bad, S3_ALLOW_FILE_FALLBACK="1"))


@pytest.mark.parametrize(
    ("env", "code"),
    [
        (  # virtual over plaintext (even the allowlisted MinIO host)
            _minio(S3_ADDRESSING_STYLE="virtual"),
            "virtual_style_requires_https_dns_endpoint",
        ),
        (  # IP literal host
            {**_railway(S3_ADDRESSING_STYLE="virtual"), "S3_ENDPOINT": "https://10.1.2.3:9000"},
            "virtual_style_requires_https_dns_endpoint",
        ),
        (  # bucket that is not a single lowercase DNS label
            _railway(S3_ADDRESSING_STYLE="virtual", S3_BUCKET="Bad.Bucket"),
            "virtual_style_invalid_bucket_name",
        ),
        (  # bucket already in the endpoint host
            {
                **_railway(S3_ADDRESSING_STYLE="virtual"),
                "S3_ENDPOINT": f"https://{BUCKET}.t3.storageapi.dev",
            },
            "bucket_prefixed_endpoint_forbidden_in_path_style",
        ),
    ],
)
def test_virtual_rejects_unsafe_endpoint_or_bucket(monkeypatch, env, code):
    with pytest.raises(Exception, match=code):
        _load_store(monkeypatch, **env)


def test_virtual_does_not_loosen_endpoint_security(monkeypatch):
    for endpoint, code in (
        ("http://t3.storageapi.dev", "plaintext_external_forbidden"),
        ("https://user:pw@t3.storageapi.dev", "userinfo_forbidden"),
        ("https://t3.storageapi.dev/extra", "endpoint_must_be_host_only"),
    ):
        with pytest.raises(Exception, match=code):
            _load_store(
                monkeypatch, **{**_railway(S3_ADDRESSING_STYLE="virtual"), "S3_ENDPOINT": endpoint}
            )
    with pytest.raises(Exception, match="scheme_flag_conflict"):
        _load_store(monkeypatch, **_railway(S3_ADDRESSING_STYLE="virtual", S3_USE_SSL="false"))


def test_style_is_not_read_from_object_uris_or_tokens(monkeypatch):
    store = _load_store(monkeypatch, **_railway(S3_ADDRESSING_STYLE="virtual"))
    # to_gdal_path only rewrites the scheme; no URL/host from a stored URI is ever trusted
    assert store.to_gdal_path("s3://evil.example/k.tif") == "/vsis3/evil.example/k.tif"
    assert store.to_gdal_path("https://evil.example/k.tif") == "https://evil.example/k.tif"
    assert os.environ["AWS_S3_ENDPOINT"] == "t3.storageapi.dev"


# ── legacy TiTiler gate agrees ──────────────────────────────────────────────
def _gate():
    spec = importlib.util.spec_from_file_location("gate_under_test_addr", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_titiler_gate_follows_the_same_decision():
    gate = _gate()
    base = {"S3_ENDPOINT": RAILWAY, "S3_BUCKET": BUCKET}
    assert gate.derive_gdal_env(base)["AWS_VIRTUAL_HOSTING"] == "FALSE"
    assert (
        gate.derive_gdal_env({**base, "S3_ADDRESSING_STYLE": "path"})["AWS_VIRTUAL_HOSTING"]
        == "FALSE"
    )
    virtual = gate.derive_gdal_env({**base, "S3_ADDRESSING_STYLE": "virtual"})
    assert virtual == {
        "AWS_S3_ENDPOINT": "t3.storageapi.dev",
        "AWS_HTTPS": "YES",
        "AWS_VIRTUAL_HOSTING": "TRUE",
    }
    for env in (
        {**base, "S3_ADDRESSING_STYLE": "bogus"},
        {"S3_ENDPOINT": "http://sahool-minio:9000", "S3_ALLOW_PLAINTEXT_INTERNAL": "true",
         "S3_BUCKET": "b", "S3_ADDRESSING_STYLE": "virtual"},
    ):  # fmt: skip
        with pytest.raises(gate.EndpointPolicyError):
            gate.derive_gdal_env(env)


def test_gate_ignores_inherited_aws_virtual_hosting():
    gate = _gate()
    env = {"S3_ENDPOINT": RAILWAY, "S3_BUCKET": BUCKET, "AWS_VIRTUAL_HOSTING": "TRUE"}
    gate.apply_gdal_env(env)
    assert env["AWS_VIRTUAL_HOSTING"] == "FALSE"  # only S3_ADDRESSING_STYLE can opt in


# ── gate and object_store reject the same ambiguous configurations before any I/O ──────────
_AMBIGUOUS = [
    ("virtual", {"S3_ENDPOINT": "https://10.1.2.3"}, "virtual_style_requires_https_dns_endpoint"),
    ("virtual", {"S3_ENDPOINT": "https://[::1]:9000"}, "virtual_style_requires_https_dns_endpoint"),
    ("virtual", {"S3_ENDPOINT": "https://localhost"}, "virtual_style_requires_https_dns_endpoint"),
    ("virtual", {"S3_ENDPOINT": "https://storage"}, "virtual_style_requires_https_dns_endpoint"),
    (
        "virtual",
        {"S3_BUCKET": "my.bucket"},
        "virtual_style_invalid_bucket_name",
    ),  # dot breaks TLS wildcard
    ("virtual", {"S3_BUCKET": "UPPER"}, "virtual_style_invalid_bucket_name"),
    ("virtual", {"S3_BUCKET": "-lead"}, "virtual_style_invalid_bucket_name"),
    ("virtual", {"S3_BUCKET": "a"}, "virtual_style_invalid_bucket_name"),
    ("virtual", {"S3_USE_SSL": "false"}, "scheme_flag_conflict"),  # contradiction with endpoint
    ("auto", {}, "invalid_addressing_style"),
    ("path-style", {}, "invalid_addressing_style"),
]


@pytest.mark.parametrize(("style", "override", "code"), _AMBIGUOUS)
def test_gate_and_object_store_reject_ambiguous_config_identically(
    monkeypatch, style, override, code
):
    env = {"S3_ENDPOINT": RAILWAY, "S3_BUCKET": BUCKET, "S3_ADDRESSING_STYLE": style, **override}
    gate = _gate()
    with pytest.raises(gate.EndpointPolicyError, match=code):
        gate.derive_gdal_env(env)
    with pytest.raises(Exception, match=code):
        _load_store(monkeypatch, **{**env, "S3_ACCESS_KEY": "a", "S3_SECRET_KEY": "b"})


def test_gate_and_object_store_agree_on_every_accepted_style(monkeypatch):
    for style, expected in ((None, "FALSE"), ("path", "FALSE"), ("virtual", "TRUE")):
        env = {"S3_ENDPOINT": RAILWAY, "S3_BUCKET": BUCKET}
        if style:
            env["S3_ADDRESSING_STYLE"] = style
        derived = _gate().derive_gdal_env(env)
        _load_store(monkeypatch, **env)
        assert derived["AWS_VIRTUAL_HOSTING"] == os.environ["AWS_VIRTUAL_HOSTING"] == expected
        assert derived["AWS_S3_ENDPOINT"] == os.environ["AWS_S3_ENDPOINT"]
