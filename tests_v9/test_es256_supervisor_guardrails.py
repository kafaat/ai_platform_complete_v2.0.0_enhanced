"""Configured ES256 (SAHOOL_JWT_ALGORITHM) for Supervisor and Guardrails.

Real EC/RSA keys generated per run. Each service is imported in a subprocess (import-time
config, top-level ``main``). The algorithm comes from server config, never a token header.
"""

from __future__ import annotations

import json
import os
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
TENANT = str(uuid.uuid4())

_PROBE = r"""
import asyncio, importlib.util, json, os, sys
svc, token = sys.argv[1], sys.argv[2]
sys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), "services", svc)]
try:
    spec = importlib.util.spec_from_file_location("m", f"services/{svc}/main.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
except Exception as e:
    print(json.dumps({"boot": type(e).__name__, "msg": str(e)[:200]})); sys.exit(0)
try:
    if svc == "supervisor-agent":
        from types import SimpleNamespace
        r = asyncio.run(m._get_current_user(SimpleNamespace(credentials=token)))
    else:
        r = m._gr_authn("Bearer " + token)
    print(json.dumps({"ok": True, "sub": r["sub"]}))
except Exception as e:
    print(json.dumps({"ok": False, "status": getattr(e, "status_code", None)}))
"""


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
def rsa_pair():
    return _pems(rsa.generate_private_key(public_exponent=65537, key_size=2048))


def _token(key, alg, **over):
    now = int(time.time())
    claims = {
        "sub": "7",
        "iss": "sahool-auth",
        "aud": "sahool",
        "role": "admin",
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

    now = int(time.time())
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = b64(
        json.dumps(
            {"sub": "7", "iss": "sahool-auth", "aud": "sahool", "role": "admin",
             "tenant_id": TENANT, "exp": now + 300}
        ).encode()
    )
    sig = hmac.new(pem.encode(), head + b"." + body, hashlib.sha256).digest()
    return (head + b"." + body + b"." + b64(sig)).decode()


def _run(svc, token, **env):
    full = {
        k: v for k, v in os.environ.items() if not k.startswith(("JWT_", "SAHOOL_"))
    }
    full.update({"SAHOOL_ENV": "development", "PYTHONPATH": str(ROOT), **env})
    out = subprocess.run(
        [sys.executable, "-c", _PROBE, svc, token],
        cwd=ROOT,
        env=full,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr[-800:]
    return json.loads(out.stdout.strip().splitlines()[-1])


SERVICES = ("supervisor-agent", "guardrails-engine")


@pytest.mark.parametrize("svc", SERVICES)
def test_configured_es256_accepts_valid_token(svc, ec_pair):
    priv, pub = ec_pair
    res = _run(
        svc, _token(priv, "ES256"), JWT_PUBLIC_KEY=pub, SAHOOL_JWT_ALGORITHM="ES256"
    )
    assert res == {"ok": True, "sub": "7"}


@pytest.mark.parametrize("svc", SERVICES)
def test_default_rs256_still_works_and_rejects_es256(svc, rsa_pair, ec_pair):
    priv, pub = rsa_pair
    assert _run(svc, _token(priv, "RS256"), JWT_PUBLIC_KEY=pub)["ok"] is True
    assert _run(svc, _token(ec_pair[0], "ES256"), JWT_PUBLIC_KEY=pub)["ok"] is False


@pytest.mark.parametrize("svc", SERVICES)
def test_es256_config_rejects_rs256_hs256_and_wrong_key(svc, ec_pair, ec_other, rsa_pair):
    _, pub = ec_pair
    env = {"JWT_PUBLIC_KEY": pub, "SAHOOL_JWT_ALGORITHM": "ES256"}
    assert _run(svc, _token(rsa_pair[0], "RS256"), **env)["ok"] is False
    assert _run(svc, _token(SECRET, "HS256"), **env)["ok"] is False
    assert _run(svc, _token(ec_other[0], "ES256"), **env)["ok"] is False
    # HS256 signed with the public PEM as secret (algorithm confusion) is refused
    assert _run(svc, _forged_hs256_with_pem(pub), **env)["ok"] is False


@pytest.mark.parametrize("svc", SERVICES)
def test_es256_keeps_issuer_audience_expiry_checks(svc, ec_pair):
    priv, pub = ec_pair
    env = {"JWT_PUBLIC_KEY": pub, "SAHOOL_JWT_ALGORITHM": "ES256"}
    assert _run(svc, _token(priv, "ES256", iss="evil"), **env)["ok"] is False
    assert _run(svc, _token(priv, "ES256", aud="other"), **env)["ok"] is False
    assert _run(svc, _token(priv, "ES256", exp=int(time.time()) - 10), **env)["ok"] is False


def test_guardrails_es256_requires_tenant(ec_pair):
    priv, pub = ec_pair
    env = {"JWT_PUBLIC_KEY": pub, "SAHOOL_JWT_ALGORITHM": "ES256"}
    assert _run("guardrails-engine", _token(priv, "ES256", tenant_id=None), **env)["ok"] is False


def test_guardrails_boot_fails_closed_on_bad_es256_config(rsa_pair, ec_pair):
    tok = _token(ec_pair[0], "ES256")
    # ES256 selected without a key, with an RSA key, and with an unsupported value
    assert _run("guardrails-engine", tok, SAHOOL_JWT_ALGORITHM="ES256", JWT_SECRET=SECRET)["boot"]
    assert _run(
        "guardrails-engine", tok, SAHOOL_JWT_ALGORITHM="ES256", JWT_PUBLIC_KEY=rsa_pair[1]
    )["boot"]
    assert _run(
        "guardrails-engine", tok, SAHOOL_JWT_ALGORITHM="none", JWT_PUBLIC_KEY=ec_pair[1]
    )["boot"]


@pytest.mark.parametrize("svc", SERVICES)
def test_production_without_public_key_still_refuses_boot(svc, ec_pair):
    res = _run(
        svc,
        _token(ec_pair[0], "ES256"),
        SAHOOL_ENV="production",
        JWT_SECRET=SECRET,
        SAHOOL_JWT_ALGORITHM="ES256",
    )
    assert "boot" in res


def test_supervisor_es256_with_rsa_key_rejects(rsa_pair, ec_pair):
    res = _run(
        "supervisor-agent",
        _token(ec_pair[0], "ES256"),
        JWT_PUBLIC_KEY=rsa_pair[1],
        SAHOOL_JWT_ALGORITHM="ES256",
    )
    assert res["ok"] is False
