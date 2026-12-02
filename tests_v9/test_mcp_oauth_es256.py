"""Configured ES256 for the shared MCP OAuth middleware (Weather MCP, WOFOST MCP, ...).

Real EC/RSA keys per run. The middleware is imported in a subprocess exactly as the
container lays it out (repo ``shared/`` merged with ``services/mcp_servers/shared/``), so the
top-level ``shared`` package collision of the test process is avoided. The algorithm comes
only from ``SAHOOL_JWT_ALGORITHM`` (server config), never from a token header.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

jwt = pytest.importorskip("jwt")
pytest.importorskip("fastapi")
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec, rsa  # noqa: E402

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
SECRET = "unit-test-secret-0123456789-abcdefghijklmnopqrstuvwxyz"
TENANT = "tenant_" + uuid.uuid4().hex[:8]

_PROBE = r"""
import json, sys
from fastapi import HTTPException
import shared.oauth_middleware as m
token, scope = sys.argv[1], sys.argv[2]
try:
    key_alg = m.access_token_key()[1]
except HTTPException as e:
    print(json.dumps({"key": e.status_code})); sys.exit(0)
try:
    p = m._authenticate_token(token, scope)
    print(json.dumps({"ok": True, "alg": key_alg, "tenant": p["tenant_id"]}))
except HTTPException as e:
    print(json.dumps({"ok": False, "status": e.status_code, "alg": key_alg}))
"""


@pytest.fixture(scope="module")
def container(tmp_path_factory):
    """Replicate the Dockerfile layout: shared/ (repo) + services/mcp_servers/shared/ merged."""
    app = tmp_path_factory.mktemp("mcp_app")
    shutil.copytree(ROOT / "shared", app / "shared", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(
        ROOT / "services/mcp_servers/shared",
        app / "shared",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    return app


def _pems(key):
    priv = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    pub = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    return priv, pub


@pytest.fixture(scope="module")
def ec_pair():
    return _pems(ec.generate_private_key(ec.SECP256R1()))


@pytest.fixture(scope="module")
def ec_other():
    return _pems(ec.generate_private_key(ec.SECP256R1()))


@pytest.fixture(scope="module")
def ec384_pair():
    return _pems(ec.generate_private_key(ec.SECP384R1()))


@pytest.fixture(scope="module")
def rsa_pair():
    return _pems(rsa.generate_private_key(public_exponent=65537, key_size=2048))


def _token(key, alg, **over):
    now = int(time.time())
    claims = {
        "sub": "7",
        "iss": "sahool-auth",
        "aud": "sahool",
        "scope": "weather:read",
        "tenant_id": TENANT,
        "iat": now,
        "exp": now + 300,
    }
    claims.update(over)
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, key, algorithm=alg)


def _forged_hs256_with_pem(pem):
    """HS256 signed with the public PEM as HMAC secret (PyJWT refuses to build it)."""
    import base64
    import hashlib
    import hmac

    def b64(b):
        return base64.urlsafe_b64encode(b).rstrip(b"=")

    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = b64(
        json.dumps(
            {"sub": "7", "iss": "sahool-auth", "aud": "sahool", "scope": "weather:read",
             "tenant_id": TENANT, "exp": int(time.time()) + 300}
        ).encode()
    )
    sig = hmac.new(pem.encode(), head + b"." + body, hashlib.sha256).digest()
    return (head + b"." + body + b"." + b64(sig)).decode()


def _run(container, token, scope="weather:read", **env):
    full = {k: v for k, v in os.environ.items() if not k.startswith(("JWT_", "SAHOOL_"))}
    full.update({"SAHOOL_ENV": "development", "PYTHONPATH": str(container), **env})
    out = subprocess.run(
        [sys.executable, "-c", _PROBE, token, scope],
        cwd=container,
        env=full,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr[-800:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_configured_es256_accepts_valid_token(container, ec_pair):
    priv, pub = ec_pair
    res = _run(container, _token(priv, "ES256"), JWT_PUBLIC_KEY=pub, SAHOOL_JWT_ALGORITHM="ES256")
    assert res == {"ok": True, "alg": "ES256", "tenant": TENANT}


def test_default_is_rs256_and_rejects_es256(container, rsa_pair, ec_pair):
    priv, pub = rsa_pair
    ok = _run(container, _token(priv, "RS256"), JWT_PUBLIC_KEY=pub)
    assert ok["ok"] is True and ok["alg"] == "RS256"
    assert _run(container, _token(ec_pair[0], "ES256"), JWT_PUBLIC_KEY=pub)["ok"] is False


def test_es256_config_rejects_other_algorithms_and_keys(container, ec_pair, ec_other, rsa_pair):
    pub = ec_pair[1]
    env = {"JWT_PUBLIC_KEY": pub, "SAHOOL_JWT_ALGORITHM": "ES256"}
    assert _run(container, _token(rsa_pair[0], "RS256"), **env)["ok"] is False
    assert _run(container, _token(SECRET, "HS256"), JWT_SECRET=SECRET, **env)["ok"] is False
    assert _run(container, _forged_hs256_with_pem(pub), **env)["ok"] is False
    assert _run(container, _token(ec_other[0], "ES256"), **env)["ok"] is False


def test_es256_keeps_issuer_scope_tenant_audience_expiry(container, ec_pair):
    priv, pub = ec_pair
    env = {"JWT_PUBLIC_KEY": pub, "SAHOOL_JWT_ALGORITHM": "ES256"}
    assert _run(container, _token(priv, "ES256", iss="evil"), **env) == {
        "ok": False, "status": 401, "alg": "ES256"}
    assert _run(container, _token(priv, "ES256", scope="market:read"), **env)["status"] == 403
    assert _run(container, _token(priv, "ES256", scope="admin"), **env)["ok"] is True
    assert _run(container, _token(priv, "ES256", tenant_id=None), **env)["status"] == 401
    assert _run(container, _token(priv, "ES256", tenant_id="bad tenant!"), **env)["status"] == 400
    assert _run(container, _token(priv, "ES256", aud="other"), **env)["ok"] is False
    assert _run(container, _token(priv, "ES256", exp=int(time.time()) - 10), **env)["ok"] is False
    assert _run(container, _token(priv, "ES256", scope=["weather:read"]), **env)["status"] == 403


def test_wofost_scope_is_enforced_under_es256(container, ec_pair):
    priv, pub = ec_pair
    env = {"JWT_PUBLIC_KEY": pub, "SAHOOL_JWT_ALGORITHM": "ES256"}
    tok = _token(priv, "ES256", scope="crop:read")
    assert _run(container, tok, "crop:read", **env)["ok"] is True
    assert _run(container, tok, "weather:read", **env)["status"] == 403


def test_bad_es256_configuration_fails_closed_with_503(container, ec_pair, rsa_pair, ec384_pair):
    tok = _token(ec_pair[0], "ES256")
    # selected without a key (JWT_SECRET configured must NOT become an HS256 fallback)
    assert _run(container, tok, SAHOOL_JWT_ALGORITHM="ES256", JWT_SECRET=SECRET) == {"key": 503}
    for pub in (rsa_pair[1], ec384_pair[1], "not a pem"):
        assert _run(container, tok, SAHOOL_JWT_ALGORITHM="ES256", JWT_PUBLIC_KEY=pub) == {
            "key": 503
        }
    assert _run(container, tok, SAHOOL_JWT_ALGORITHM="none", JWT_PUBLIC_KEY=ec_pair[1]) == {
        "key": 503
    }
    assert _run(container, tok, SAHOOL_JWT_ALGORITHM="HS256", JWT_SECRET=SECRET) == {"key": 503}


def test_production_without_public_key_is_still_refused(container, ec_pair):
    res = _run(container, _token(ec_pair[0], "ES256"), SAHOOL_ENV="production", JWT_SECRET=SECRET)
    assert res == {"key": 503}


def test_hs256_dev_fallback_unchanged(container):
    res = _run(container, _token(SECRET, "HS256"), JWT_SECRET=SECRET)
    assert res["ok"] is True and res["alg"] == "HS256"
