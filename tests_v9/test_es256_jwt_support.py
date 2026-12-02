"""ES256 (EC P-256) support across Auth, Platform, shared access tokens and MFA enrollment.

Real keys, generated in memory per run (nothing committed, nothing deployed). Algorithm choice
comes from ``SAHOOL_JWT_ALGORITHM`` (server config), never from a token header. Auth and Platform
are imported in a subprocess because both are top-level ``main``/``api`` packages with import-time
config.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from shared.security import access_tokens, mfa_enrollment_tokens
from shared.security.jwt_key_validation import (
    configured_asymmetric_algorithm,
    validate_key_pair,
    validate_private_key_pem,
    validate_public_key_pem,
)

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
SECRET = "unit-test-secret-0123456789-abcdefghijklmnopqrstuvwxyz"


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
def ec_pair_b():
    return _pems(ec.generate_private_key(ec.SECP256R1()))


@pytest.fixture(scope="module")
def ec384_pair():
    return _pems(ec.generate_private_key(ec.SECP384R1()))


@pytest.fixture(scope="module")
def rsa_pair():
    return _pems(rsa.generate_private_key(public_exponent=65537, key_size=2048))


def _claims(**over):
    now = int(time.time())
    base = {
        "sub": "7",
        "iss": "sahool-auth",
        "aud": "sahool",
        "jti": "j1",
        "iat": now,
        "exp": now + 300,
    }
    base.update(over)
    return base


# ── key validation ──────────────────────────────────────────────────────────
def test_valid_ec_pair_accepted(ec_pair):
    priv, pub = validate_key_pair(*ec_pair, "ES256")
    assert priv == ec_pair[0].strip() and pub == ec_pair[1].strip()


def test_wrong_curve_rejected(ec384_pair):
    with pytest.raises(ValueError, match="P-256"):
        validate_public_key_pem(ec384_pair[1], "ES256")
    with pytest.raises(ValueError, match="P-256"):
        validate_private_key_pem(ec384_pair[0], "ES256")


def test_rsa_key_rejected_for_es256_and_ec_for_rs256(ec_pair, rsa_pair):
    with pytest.raises(ValueError, match="EC P-256"):
        validate_public_key_pem(rsa_pair[1], "ES256")
    with pytest.raises(ValueError, match="EC P-256"):
        validate_private_key_pem(rsa_pair[0], "ES256")
    with pytest.raises(ValueError, match="RSA"):
        validate_public_key_pem(ec_pair[1], "RS256")
    with pytest.raises(ValueError, match="RSA"):
        validate_key_pair(*ec_pair, "RS256")


def test_mismatched_and_partial_pair_rejected(ec_pair, ec_pair_b):
    with pytest.raises(ValueError, match="matching EC pair"):
        validate_key_pair(ec_pair[0], ec_pair_b[1], "ES256")
    with pytest.raises(ValueError, match="configured together"):
        validate_key_pair(ec_pair[0], "", "ES256")


@pytest.mark.parametrize(
    "bad", ["not-a-key", "changeme", "-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----"]
)
def test_malformed_or_placeholder_public_key_rejected(bad):
    with pytest.raises(ValueError):
        validate_public_key_pem(bad, "ES256")


def test_algorithm_selection_is_validated():
    assert configured_asymmetric_algorithm("") == "RS256"
    assert configured_asymmetric_algorithm("ES256") == "ES256"
    for bad in ("HS256", "none", "es256 ", "ES384", "PS256"):
        if bad.strip() == "ES256":
            continue
        with pytest.raises(ValueError):
            configured_asymmetric_algorithm(bad)


# ── shared access tokens ────────────────────────────────────────────────────
def _env(monkeypatch, **kv):
    for k in ("JWT_PUBLIC_KEY", "JWT_SECRET", "SAHOOL_JWT_ALGORITHM", "SAHOOL_ALLOW_HS256_IN_PROD"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SAHOOL_ENV", kv.pop("SAHOOL_ENV", "production"))
    for k, v in kv.items():
        monkeypatch.setenv(k, v)


def test_shared_verification_key_es256(monkeypatch, ec_pair):
    _env(monkeypatch, JWT_PUBLIC_KEY=ec_pair[1], SAHOOL_JWT_ALGORITHM="ES256")
    key, alg = access_tokens.access_token_verification_key()
    assert alg == "ES256"
    token = jwt.encode(_claims(), ec_pair[0], algorithm="ES256")
    payload = access_tokens.decode_access_token(
        token, key, algorithm=alg, claim_semantics="pyjwt", site="t"
    )
    assert payload["sub"] == "7"


def test_shared_es256_wrong_key_rejected(monkeypatch, ec_pair, ec_pair_b):
    _env(monkeypatch, JWT_PUBLIC_KEY=ec_pair[1], SAHOOL_JWT_ALGORITHM="ES256")
    key, alg = access_tokens.access_token_verification_key()
    forged = jwt.encode(_claims(), ec_pair_b[0], algorithm="ES256")
    with pytest.raises(jwt.InvalidTokenError):
        access_tokens.decode_access_token(
            forged, key, algorithm=alg, claim_semantics="pyjwt", site="t"
        )


def test_shared_es256_key_with_rs256_default_is_rejected(monkeypatch, ec_pair):
    _env(monkeypatch, JWT_PUBLIC_KEY=ec_pair[1])  # algorithm unset => RS256 => EC key invalid
    with pytest.raises(ValueError):
        access_tokens.access_token_verification_key()


def test_shared_explicit_es256_without_key_never_falls_back_to_hs256(monkeypatch):
    _env(monkeypatch, SAHOOL_JWT_ALGORITHM="ES256", JWT_SECRET=SECRET, SAHOOL_ENV="development")
    with pytest.raises(ValueError, match="ES256 selected"):
        access_tokens.access_token_verification_key()


def test_algorithm_confusion_hmac_with_public_key_rejected(monkeypatch, ec_pair):
    """HS256 token signed with the public PEM as secret, and alg=none, are refused under ES256."""
    _env(monkeypatch, JWT_PUBLIC_KEY=ec_pair[1], SAHOOL_JWT_ALGORITHM="ES256")
    key, alg = access_tokens.access_token_verification_key()
    import base64
    import hashlib
    import hmac

    def b64(b):
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = b64(json.dumps(_claims()).encode())
    sig = b64(hmac.new(key.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
    with pytest.raises(jwt.InvalidTokenError):
        access_tokens.decode_access_token(
            f"{head}.{body}.{sig}", key, algorithm=alg, claim_semantics="pyjwt", site="t"
        )
    none_tok = f"{b64(json.dumps({'alg': 'none'}).encode())}.{body}."
    with pytest.raises(jwt.InvalidTokenError):
        access_tokens.decode_access_token(
            none_tok, key, algorithm=alg, claim_semantics="pyjwt", site="t"
        )


def test_rs256_token_rejected_by_es256_verifier_and_vice_versa(monkeypatch, ec_pair, rsa_pair):
    _env(monkeypatch, JWT_PUBLIC_KEY=ec_pair[1], SAHOOL_JWT_ALGORITHM="ES256")
    key, alg = access_tokens.access_token_verification_key()
    rs = jwt.encode(_claims(), rsa_pair[0], algorithm="RS256")
    with pytest.raises(jwt.InvalidTokenError):
        access_tokens.decode_access_token(rs, key, algorithm=alg, claim_semantics="pyjwt", site="t")
    _env(monkeypatch, JWT_PUBLIC_KEY=rsa_pair[1])
    key, alg = access_tokens.access_token_verification_key()
    assert alg == "RS256"
    es = jwt.encode(_claims(), ec_pair[0], algorithm="ES256")
    with pytest.raises(jwt.InvalidTokenError):
        access_tokens.decode_access_token(es, key, algorithm=alg, claim_semantics="pyjwt", site="t")


def test_regression_defaults(monkeypatch, rsa_pair):
    _env(monkeypatch, JWT_PUBLIC_KEY=rsa_pair[1])
    assert access_tokens.access_token_verification_key()[1] == "RS256"
    _env(monkeypatch)  # production, no key, no migration flag
    with pytest.raises(ValueError, match="required in production"):
        access_tokens.access_token_verification_key()
    _env(monkeypatch, SAHOOL_ALLOW_HS256_IN_PROD="1", JWT_SECRET=SECRET)
    assert access_tokens.access_token_verification_key() == (SECRET, "HS256")


# ── MFA enrollment tokens ───────────────────────────────────────────────────
def test_mfa_enrollment_es256_roundtrip(ec_pair):
    tok = mfa_enrollment_tokens.issue_enrollment_token(
        subject="7", stage="setup", state="s", key=ec_pair[0], algorithm="ES256"
    )
    claims = mfa_enrollment_tokens.verify_enrollment_token(
        tok, key=ec_pair[1], algorithm="ES256", stage="setup"
    )
    assert claims["sub"] == "7"
    with pytest.raises(jwt.InvalidTokenError):  # wrong stage
        mfa_enrollment_tokens.verify_enrollment_token(
            tok, key=ec_pair[1], algorithm="ES256", stage="activate"
        )


def test_mfa_enrollment_es256_rejections(ec_pair, ec_pair_b, rsa_pair):
    tok = mfa_enrollment_tokens.issue_enrollment_token(
        subject="7", stage="setup", state="s", key=ec_pair[0], algorithm="ES256"
    )
    with pytest.raises(jwt.InvalidTokenError):  # wrong key
        mfa_enrollment_tokens.verify_enrollment_token(
            tok, key=ec_pair_b[1], algorithm="ES256", stage="setup"
        )
    with pytest.raises(jwt.InvalidTokenError):  # pinned algorithm differs from header
        mfa_enrollment_tokens.verify_enrollment_token(
            tok, key=rsa_pair[1], algorithm="RS256", stage="setup"
        )
    with pytest.raises(jwt.PyJWTError):  # algorithm/key mismatch at issuance
        mfa_enrollment_tokens.issue_enrollment_token(
            subject="7", stage="setup", state="s", key=rsa_pair[0], algorithm="ES256"
        )
    with pytest.raises(ValueError):
        mfa_enrollment_tokens.issue_enrollment_token(
            subject="7", stage="setup", state="s", key=ec_pair[0], algorithm="ES384"
        )
    # an enrollment proof is never an access token
    with pytest.raises(jwt.InvalidTokenError):
        access_tokens.decode_access_token(
            tok, ec_pair[1], algorithm="ES256", claim_semantics="pyjwt", site="t"
        )


def test_mfa_enrollment_rs256_regression(rsa_pair):
    tok = mfa_enrollment_tokens.issue_enrollment_token(
        subject="7", stage="activate", state="s", key=rsa_pair[0], algorithm="RS256"
    )
    assert (
        mfa_enrollment_tokens.verify_enrollment_token(
            tok, key=rsa_pair[1], algorithm="RS256", stage="activate"
        )["stage"]
        == "activate"
    )


# ── Auth + Platform (subprocess; import-time config) ────────────────────────
def _run(service_dir: str, code: str, env_extra: dict[str, str]) -> subprocess.CompletedProcess:
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "JWT_PRIVATE_KEY",
            "JWT_PUBLIC_KEY",
            "JWT_SECRET",
            "SAHOOL_JWT_SECRET",
            "SAHOOL_JWT_ALGORITHM",
        }
    }
    env.update(
        {
            "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "services" / service_dir)]),
            "SAHOOL_ENV": "development",
            **env_extra,
        }
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT / "services" / service_dir,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )


_AUTH_ISSUE = """
import json, main
tok, _ = main.create_access_token(7, 'a@b.c', 'viewer', 'N', 'tenant-1')
print('RESULT' + json.dumps({'alg': main.JWT_ALGORITHM, 'token': tok, 'hdr': __import__('jwt').get_unverified_header(tok)['alg']}))
"""

_PLATFORM_VERIFY = """
import json, sys, os
import api.platform_runtime as m
from fastapi import HTTPException
try:
    u = m.get_current_user(authorization='Bearer ' + os.environ['TEST_TOKEN'], request=None)
    print('RESULT' + json.dumps({'alg': m.JWT_VERIFY_ALGORITHM, 'ok': True}))
except HTTPException as e:
    print('RESULT' + json.dumps({'alg': m.JWT_VERIFY_ALGORITHM, 'ok': False, 'status': e.status_code}))
"""


def _result(proc):
    assert proc.returncode == 0, proc.stderr[-2000:]
    line = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT")][-1]
    return json.loads(line[len("RESULT") :])


def test_auth_issues_es256_and_platform_verifies(ec_pair, ec_pair_b):
    env = {
        "JWT_PRIVATE_KEY": ec_pair[0],
        "JWT_PUBLIC_KEY": ec_pair[1],
        "SAHOOL_JWT_ALGORITHM": "ES256",
    }
    issued = _result(_run("auth", _AUTH_ISSUE, env))
    assert issued["alg"] == "ES256" and issued["hdr"] == "ES256"
    ok = _result(
        _run(
            "sahool-platform",
            _PLATFORM_VERIFY,
            {
                "JWT_PUBLIC_KEY": ec_pair[1],
                "SAHOOL_JWT_ALGORITHM": "ES256",
                "TEST_TOKEN": issued["token"],
            },
        )
    )
    assert ok == {"alg": "ES256", "ok": True}
    # Platform configured with a different EC key refuses the token (401).
    bad = _result(
        _run(
            "sahool-platform",
            _PLATFORM_VERIFY,
            {
                "JWT_PUBLIC_KEY": ec_pair_b[1],
                "SAHOOL_JWT_ALGORITHM": "ES256",
                "TEST_TOKEN": issued["token"],
            },
        )
    )
    assert bad["ok"] is False and bad["status"] == 401


def test_auth_and_platform_refuse_bad_es256_configuration(ec_pair, ec_pair_b, ec384_pair, rsa_pair):
    cases = [
        {"JWT_PRIVATE_KEY": ec_pair[0], "JWT_PUBLIC_KEY": ec_pair_b[1]},  # mismatched pair
        {"JWT_PRIVATE_KEY": ec384_pair[0], "JWT_PUBLIC_KEY": ec384_pair[1]},  # wrong curve
        {"JWT_PRIVATE_KEY": rsa_pair[0], "JWT_PUBLIC_KEY": rsa_pair[1]},  # RSA under ES256
        {},  # ES256 selected, no keys: no silent HS256
    ]
    for case in cases:
        env = {**case, "SAHOOL_JWT_ALGORITHM": "ES256", "JWT_SECRET": SECRET}
        assert _run("auth", "import main", env).returncode != 0, case
    for pub in (ec384_pair[1], rsa_pair[1], ""):
        env = {"JWT_PUBLIC_KEY": pub, "SAHOOL_JWT_ALGORITHM": "ES256", "SAHOOL_JWT_SECRET": SECRET}
        assert _run("sahool-platform", "import api.platform_runtime", env).returncode != 0


def test_auth_platform_default_behavior_unchanged(rsa_pair):
    env = {"JWT_PRIVATE_KEY": rsa_pair[0], "JWT_PUBLIC_KEY": rsa_pair[1]}
    issued = _result(_run("auth", _AUTH_ISSUE, env))
    assert issued["alg"] == "RS256"
    ok = _result(
        _run(
            "sahool-platform",
            _PLATFORM_VERIFY,
            {"JWT_PUBLIC_KEY": rsa_pair[1], "TEST_TOKEN": issued["token"]},
        )
    )
    assert ok == {"alg": "RS256", "ok": True}
    hs = _result(_run("auth", _AUTH_ISSUE, {"JWT_SECRET": SECRET}))
    assert hs["alg"] == "HS256"
    # production without any asymmetric key still refuses to start on Platform
    prod = _run(
        "sahool-platform",
        "import api.platform_runtime",
        {"SAHOOL_ENV": "production", "SAHOOL_JWT_SECRET": SECRET},
    )
    assert prod.returncode != 0
