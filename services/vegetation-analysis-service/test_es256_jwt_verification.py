"""Vegetation JWT verifier: server-pinned RS256 (default) / ES256, never header-driven."""

from __future__ import annotations

import importlib.util
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import HTTPException

SERVICE_DIR = Path(__file__).resolve().parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

pytestmark = pytest.mark.unit

_ENV_KEYS = (
    "SAHOOL_JWT_ALGORITHM",
    "JWT_PUBLIC_KEY",
    "JWT_SECRET",
    "SAHOOL_ENV",
    "SAHOOL_ALLOW_HS256_IN_PROD",
)
HS_SECRET = "legacy-dev-secret-" + "x" * 30


def _pems(key):
    priv = key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()).decode()
    pub = (
        key.public_key()
        .public_bytes(ser.Encoding.PEM, ser.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    return priv, pub


@pytest.fixture(scope="module")
def keys():
    return {
        "ec": _pems(ec.generate_private_key(ec.SECP256R1())),
        "ec_other": _pems(ec.generate_private_key(ec.SECP256R1())),
        "p384": _pems(ec.generate_private_key(ec.SECP384R1())),
        "rsa": _pems(rsa.generate_private_key(public_exponent=65537, key_size=2048)),
    }


def _load(monkeypatch, **env):
    for k in _ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    name = f"vegetation_runtime_jwt_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, SERVICE_DIR / "vegetation_runtime.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _claims(**over):
    now = int(time.time())
    base = {
        "sub": "user-1",
        "iss": "sahool-auth",
        "aud": "sahool",
        "jti": uuid.uuid4().hex,
        "tenant_id": "00000000-0000-0000-0000-0000000000a1",
        "iat": now,
        "exp": now + 300,
    }
    base.update(over)
    return base


def _cred(token):
    return SimpleNamespace(credentials=token)


def _sign(priv, alg, **over):
    return jwt.encode(_claims(**over), priv, algorithm=alg)


def _rejects(mod, token):
    with pytest.raises(HTTPException) as e:
        mod._verify_claims(_cred(token))
    return e.value.status_code


# ── success paths ──────────────────────────────────────────────────────────────
def test_rs256_default_when_selector_unset(monkeypatch, keys):
    priv, pub = keys["rsa"]
    m = _load(monkeypatch, JWT_PUBLIC_KEY=pub)
    assert m._VEG_JWT_ALG == "RS256"
    assert m._verify_claims(_cred(_sign(priv, "RS256")))["iss"] == "sahool-auth"


def test_explicit_rs256_accepts_rsa(monkeypatch, keys):
    priv, pub = keys["rsa"]
    m = _load(monkeypatch, JWT_PUBLIC_KEY=pub, SAHOOL_JWT_ALGORITHM="RS256")
    assert m._verify_claims(_cred(_sign(priv, "RS256")))["sub"] == "user-1"


def test_es256_p256_token_verifies(monkeypatch, keys):
    priv, pub = keys["ec"]
    m = _load(monkeypatch, JWT_PUBLIC_KEY=pub, SAHOOL_JWT_ALGORITHM="ES256")
    assert m._VEG_JWT_ALG == "ES256"
    claims = m._verify_claims(_cred(_sign(priv, "ES256")))
    assert m._tenant_from_claims(claims) == "00000000-0000-0000-0000-0000000000a1"


def test_legacy_dev_hs256_still_works_without_selector(monkeypatch):
    m = _load(monkeypatch, JWT_SECRET=HS_SECRET, SAHOOL_ENV="development")
    assert m._VEG_JWT_ALG == "HS256"
    assert m._verify_claims(_cred(_sign(HS_SECRET, "HS256")))["iss"] == "sahool-auth"


# ── algorithm / key mismatch, confusion, downgrade ─────────────────────────────
def test_es256_token_rejected_by_rs256_setup(monkeypatch, keys):
    m = _load(monkeypatch, JWT_PUBLIC_KEY=keys["rsa"][1])
    assert _rejects(m, _sign(keys["ec"][0], "ES256")) == 401


def test_rs256_token_rejected_by_es256_setup(monkeypatch, keys):
    m = _load(monkeypatch, JWT_PUBLIC_KEY=keys["ec"][1], SAHOOL_JWT_ALGORITHM="ES256")
    assert _rejects(m, _sign(keys["rsa"][0], "RS256")) == 401


def test_es256_wrong_signer_rejected(monkeypatch, keys):
    m = _load(monkeypatch, JWT_PUBLIC_KEY=keys["ec"][1], SAHOOL_JWT_ALGORITHM="ES256")
    assert _rejects(m, _sign(keys["ec_other"][0], "ES256")) == 401


@pytest.mark.parametrize("selector", [None, "ES256"])
def test_hs256_signed_with_public_pem_rejected(monkeypatch, keys, selector):
    pub = keys["ec"][1] if selector else keys["rsa"][1]
    env = {"JWT_PUBLIC_KEY": pub}
    if selector:
        env["SAHOOL_JWT_ALGORITHM"] = selector
    m = _load(monkeypatch, **env)
    assert _rejects(m, _forge_hs256(pub)) == 401


def _forge_hs256(secret: str) -> str:
    import base64
    import hashlib
    import hmac
    import json

    def b64(b):
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = b64(json.dumps(_claims()).encode())
    sig = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{b64(sig)}"


def test_alg_none_rejected(monkeypatch, keys):
    import base64
    import json

    def b64(b):
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

    m = _load(monkeypatch, JWT_PUBLIC_KEY=keys["ec"][1], SAHOOL_JWT_ALGORITHM="ES256")
    tok = (
        b64(json.dumps({"alg": "none"}).encode()) + "." + b64(json.dumps(_claims()).encode()) + "."
    )
    assert _rejects(m, tok) == 401


def test_header_cannot_downgrade_hs256_when_hs_secret_configured_with_public(monkeypatch, keys):
    # public key present => algorithm stays ES256 even if JWT_SECRET is also set
    m = _load(
        monkeypatch,
        JWT_PUBLIC_KEY=keys["ec"][1],
        SAHOOL_JWT_ALGORITHM="ES256",
        JWT_SECRET=HS_SECRET,
    )
    assert m._VEG_JWT_ALG == "ES256"
    assert _rejects(m, _sign(HS_SECRET, "HS256")) == 401


# ── fail-closed configuration ─────────────────────────────────────────────────
@pytest.mark.parametrize("bad", ["HS256", "ES384", "none", "RS512", "es256x", "PS256"])
def test_unsupported_selector_fails_at_import(monkeypatch, keys, bad):
    with pytest.raises(RuntimeError, match="algorithm"):
        _load(monkeypatch, JWT_PUBLIC_KEY=keys["ec"][1], SAHOOL_JWT_ALGORITHM=bad)


@pytest.mark.parametrize("sel", ["ES256", "RS256"])
@pytest.mark.parametrize("env", ["development", "production"])
def test_selector_without_public_key_fails_closed(monkeypatch, sel, env):
    with pytest.raises(RuntimeError, match="JWT_PUBLIC_KEY is not set"):
        _load(
            monkeypatch,
            SAHOOL_JWT_ALGORITHM=sel,
            JWT_SECRET=HS_SECRET,
            SAHOOL_ENV=env,
            SAHOOL_ALLOW_HS256_IN_PROD="1",
        )


@pytest.mark.parametrize(
    "case",
    ["malformed", "placeholder", "p384", "rsa_for_es256", "private_key"],
)
def test_bad_es256_public_key_fails_at_import(monkeypatch, keys, case):
    pub = {
        "malformed": "-----BEGIN PUBLIC KEY-----\nnot-base64!!\n-----END PUBLIC KEY-----",
        "placeholder": "CHANGE_ME",
        "p384": keys["p384"][1],
        "rsa_for_es256": keys["rsa"][1],
        "private_key": keys["ec"][0],
    }[case]
    with pytest.raises(RuntimeError, match="Invalid JWT_PUBLIC_KEY for ES256"):
        _load(monkeypatch, JWT_PUBLIC_KEY=pub, SAHOOL_JWT_ALGORITHM="ES256")


def test_ec_key_for_explicit_rs256_fails_at_import(monkeypatch, keys):
    with pytest.raises(RuntimeError, match="Invalid JWT_PUBLIC_KEY for RS256"):
        _load(monkeypatch, JWT_PUBLIC_KEY=keys["ec"][1], SAHOOL_JWT_ALGORITHM="RS256")


def test_production_without_public_key_still_refuses(monkeypatch):
    with pytest.raises(RuntimeError, match="RS256"):
        _load(monkeypatch, SAHOOL_ENV="production", JWT_SECRET=HS_SECRET)


def test_production_hs256_migration_escape_hatch_unchanged(monkeypatch):
    m = _load(
        monkeypatch,
        SAHOOL_ENV="production",
        JWT_SECRET=HS_SECRET,
        SAHOOL_ALLOW_HS256_IN_PROD="1",
    )
    assert m._VEG_JWT_ALG == "HS256"


def test_production_es256_with_key_boots(monkeypatch, keys):
    m = _load(
        monkeypatch,
        SAHOOL_ENV="production",
        JWT_PUBLIC_KEY=keys["ec"][1],
        SAHOOL_JWT_ALGORITHM="ES256",
    )
    assert m._VEG_JWT_ALG == "ES256"


# ── claim regressions preserved ───────────────────────────────────────────────
@pytest.fixture
def es(monkeypatch, keys):
    return _load(monkeypatch, JWT_PUBLIC_KEY=keys["ec"][1], SAHOOL_JWT_ALGORITHM="ES256")


def test_wrong_issuer_401(es, keys):
    assert _rejects(es, _sign(keys["ec"][0], "ES256", iss="evil")) == 401


def test_wrong_audience_401(es, keys):
    assert _rejects(es, _sign(keys["ec"][0], "ES256", aud="other")) == 401


def test_expired_401(es, keys):
    assert _rejects(es, _sign(keys["ec"][0], "ES256", exp=int(time.time()) - 600)) == 401


def test_missing_tenant_401(es, keys):
    claims = es._verify_claims(_cred(_sign(keys["ec"][0], "ES256", tenant_id="")))
    with pytest.raises(HTTPException) as e:
        es._tenant_from_claims(claims)
    assert e.value.status_code == 401


def test_platform_issuer_accepted(es, keys):
    assert es._verify_claims(_cred(_sign(keys["ec"][0], "ES256", iss="sahool-platform")))


def test_empty_token_401(es):
    assert _rejects(es, "") == 401
    with pytest.raises(HTTPException) as e:
        es._verify_claims(None)
    assert e.value.status_code == 401


def test_iat_future_behaviour_matches_decoder(es, keys):
    # decode_access_token keeps PyJWT iat semantics: a far-future iat is rejected
    tok = _sign(keys["ec"][0], "ES256", iat=int(time.time()) + 3600)
    assert _rejects(es, tok) == 401
