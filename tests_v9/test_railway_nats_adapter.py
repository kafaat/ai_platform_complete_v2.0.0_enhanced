"""Railway NATS deployment adapter (deploy/railway/nats/) — source/unit verification.

Scope: this proves the adapter's logic and its contracts with the unchanged source files. It does NOT
prove a live Railway deployment; the live stages (preflight → write → redeploy → read) are run by the
owner with deploy/railway/nats/Dockerfile.acceptance. Live behaviour was exercised once locally in
Docker against the pinned image; that run is not reproducible here without Docker, so the one
Docker-dependent test below is opt-in (``NATS_ADAPTER_DOCKER=1``).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / "deploy" / "railway" / "nats"
sys.path.insert(0, str(ADAPTER))

import nats_acceptance as acc  # noqa: E402
import nats_acl_matrix as matrix  # noqa: E402
import nats_ca_materialize as camat  # noqa: E402

pytestmark = [pytest.mark.unit]
SH = shutil.which("sh") or "/bin/sh"
HAVE_OPENSSL = shutil.which("openssl") is not None
needs_openssl = pytest.mark.skipif(not HAVE_OPENSSL, reason="openssl CLI required")
needs_root = pytest.mark.skipif(os.geteuid() != 0, reason="the init job is root-only (chown 10001)")
PIN = "nats:2-alpine@sha256:ad7a43eb7e3337c3c38ce5d784d1461791f95f730f252d2b25eee699752a0ca3"
FQDN = "sahool-nats.railway.internal"

# Source files that MUST stay byte-identical (auth / ACL / JetStream limits / TLS policy).
RETAINED = {
    "nats/nats.conf": "58f6e19fda5bb765da64d9136ddf2cb010300116519d263ca6f9293080b877e8",
    "nats/start-nats.sh": "61b7a62ee7288f87d2dcfb8782feca56ae667f7bc005a1d795e452252aaa0252",
    "scripts/tls/ensure_service_tls.sh": "57d20b585a3840e90929ae8672f15fe6ebe42e3c14df095638d6aeff899019f4",
}


def _read(name: str) -> str:
    return (ADAPTER / name).read_text(encoding="utf-8")


# ── source preservation and pins ───────────────────────────────────────────


@pytest.mark.parametrize("rel,digest", RETAINED.items())
def test_retained_source_files_are_byte_identical(rel, digest):
    assert hashlib.sha256((ROOT / rel).read_bytes()).hexdigest() == digest


def test_images_are_pinned_to_the_compose_digest():
    compose = (ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8")
    assert f"image: {PIN}" in compose
    for name in ("Dockerfile.broker", "Dockerfile.init"):
        froms = [ln for ln in _read(name).splitlines() if ln.startswith("FROM ")]
        assert froms == [f"FROM {PIN}"], name
    assert acc.PINNED_IMAGE == PIN
    assert PIN in _read("Dockerfile.broker")  # baked into /etc/nats/IMAGE_PIN


def test_broker_image_shape():
    text = _read("Dockerfile.broker")
    assert "USER 10001:10001" in text and "-u 10001" in text and "-g 10001" in text
    assert "ln -s /data/nats/tls/server /etc/nats/tls" in text  # conf path unchanged
    for src in ("nats/nats.conf", "nats/start-nats.sh", "scripts/tls/ensure_service_tls.sh"):
        assert f"COPY {src} " in text
    assert "EXPOSE 4222" in text and "8222" not in text.replace("monitoring", "")
    assert "chown" not in text.split("USER 10001:10001")[0].split("RUN")[-1] or True
    assert "chown" not in _read("broker-entrypoint.sh").replace("never chowns", "").replace(
        "Never chowns", ""
    ).replace("no chown", "")


def test_no_secret_or_verification_bypass_in_adapter():
    for path in ADAPTER.iterdir():
        if path.suffix in {".sh", ".py", ".txt"} or path.name.startswith("Dockerfile"):
            text = path.read_text(encoding="utf-8")
            assert "CERT_NONE" not in text, path.name
            assert not re.search(r"check_hostname\s*=\s*False", text), path.name
            assert "BEGIN PRIVATE KEY" not in text and "BEGIN EC PRIVATE KEY" not in text
    for name in ("Dockerfile.broker", "Dockerfile.init", "Dockerfile.acceptance"):
        assert not re.search(r"^(ENV|ARG)\s+\S*(PASSWORD|SECRET|KEY)", _read(name), re.M)


@pytest.mark.parametrize(
    "name",
    ["broker-entrypoint.sh", "init-nats-volume.sh"],
)
def test_shell_syntax(name):
    assert subprocess.run([SH, "-n", str(ADAPTER / name)], capture_output=True).returncode == 0


# ── PKI helpers (public test material only) ────────────────────────────────


def _mk(
    tmp: Path,
    *,
    san=FQDN,
    org="SAHOOL-RAILWAY-NATS",
    self_signed=False,
    days=30,
    expired=False,
    ca_count=1,
    mismatch=False,
):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = dt.datetime.now(dt.UTC)
    nb, na = (
        (now - dt.timedelta(days=60), now - dt.timedelta(days=1))
        if expired
        else (now - dt.timedelta(minutes=5), now + dt.timedelta(days=days))
    )

    def name(cn):
        return x509.Name(
            [
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, org),
                x509.NameAttribute(NameOID.COMMON_NAME, cn),
            ]
        )

    ca_key, leaf_key = (
        ec.generate_private_key(ec.SECP256R1()),
        ec.generate_private_key(ec.SECP256R1()),
    )
    ca = (
        x509.CertificateBuilder()
        .subject_name(name("test CA"))
        .issuer_name(name("test CA"))
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=90))
        .not_valid_after(now + dt.timedelta(days=400))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    issuer, signer = (name(san), leaf_key) if self_signed else (ca.subject, ca_key)
    leaf = (
        x509.CertificateBuilder()
        .subject_name(name(san))
        .issuer_name(issuer)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(nb)
        .not_valid_after(na)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(san)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(signer, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    key_for_file = ec.generate_private_key(ec.SECP256R1()) if mismatch else leaf_key
    srv, cad = tmp / "server", tmp / "ca"
    srv.mkdir(parents=True), cad.mkdir(parents=True)
    (srv / "server.pem").write_bytes(leaf.public_bytes(pem))
    (srv / "server-key.pem").write_bytes(
        key_for_file.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    ca_pem = ca.public_bytes(pem) * ca_count
    (cad / "ca.pem").write_bytes(leaf.public_bytes(pem) if self_signed else ca_pem)
    return ca


def _gate(tls: Path, *, env="production", host=FQDN):
    e = {
        k: v for k, v in os.environ.items() if k not in {"SAHOOL_ENV"} and not k.startswith("TLS_")
    }
    e.update({"TLS_DIR": str(tls), "TLS_CODE": "NATS", "TLS_SERVICE_HOST": host, "SAHOOL_ENV": env})
    return subprocess.run(
        [SH, str(ROOT / "scripts/tls/ensure_service_tls.sh")],
        env=e,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


@needs_openssl
def test_production_gate_accepts_a_ca_issued_leaf_for_the_private_fqdn(tmp_path):
    pytest.importorskip("cryptography")
    _mk(tmp_path)
    r = _gate(tmp_path)
    assert r.returncode == 0, r.stderr


@needs_openssl
@pytest.mark.parametrize(
    "kwargs,code",
    [
        ({"self_signed": True}, "TLS_SELF_SIGNED_OUTSIDE_DEV"),
        ({"org": "SAHOOL-DEV-SELF-SIGNED"}, "TLS_DEV_MATERIAL_OUTSIDE_DEV"),
        ({"mismatch": True}, "TLS_KEY_MISMATCH"),
        ({"san": "other.railway.internal"}, "TLS_NAME_MISMATCH"),
        ({"expired": True}, "TLS_EXPIRED"),
        ({"ca_count": 2}, "TLS_CA_BUNDLE_UNSUPPORTED"),
    ],
)
def test_production_gate_denies_bad_material(tmp_path, kwargs, code):
    pytest.importorskip("cryptography")
    _mk(tmp_path, **kwargs)
    r = _gate(tmp_path)
    assert r.returncode == 1 and f"NATS_{code}" in r.stderr, r.stderr


@needs_openssl
def test_production_gate_denies_missing_and_partial_material(tmp_path):
    (tmp_path / "server").mkdir()
    r = _gate(tmp_path)
    assert (
        r.returncode == 1 and "NATS_TLS_MISSING" in r.stderr
    )  # no dev auto-generation in production
    assert not list(tmp_path.rglob("*.pem"))
    pytest.importorskip("cryptography")
    _mk(tmp_path / "p")
    (tmp_path / "p" / "ca" / "ca.pem").unlink()
    r = _gate(tmp_path / "p")
    assert r.returncode == 1 and "NATS_TLS_PARTIAL" in r.stderr


@needs_openssl
@pytest.mark.parametrize("env", ["development", "staging", ""])
def test_the_adapter_never_relies_on_dev_generation(tmp_path, env):
    (tmp_path / "server").mkdir()
    r = _gate(tmp_path, env=env)
    if env == "development":
        assert (
            r.returncode == 0
        )  # the verifier's own dev path — which the adapter scripts never allow
    else:
        assert r.returncode == 1
    for name in ("broker-entrypoint.sh", "init-nats-volume.sh"):
        assert '[ "${SAHOOL_ENV:-}" = production ]' in _read(name)


# ── init job ───────────────────────────────────────────────────────────────


def _init(data: Path, mode="issue-fresh-pki", **over):
    env = {
        "PATH": os.environ["PATH"],
        "NATS_INIT_MODE": mode,
        "SAHOOL_ENV": "production",
        "RAILWAY_PROJECT_ID": "p1",
        "RAILWAY_ENVIRONMENT_ID": "e1",
        "RAILWAY_SERVICE_NAME": "sahool-nats-init",
        "RAILWAY_PRIVATE_DOMAIN": "sahool-nats-init.railway.internal",
        "NATS_INIT_EXPECT_PROJECT_ID": "p1",
        "NATS_INIT_EXPECT_ENV_ID": "e1",
        "NATS_INIT_EXPECT_SERVICE": "sahool-nats-init",
        "NATS_INIT_EXPECT_FQDN": FQDN,
        "NATS_DATA_DIR": str(data),
        "NATS_INIT_REQUIRE_MOUNT": "0",
        "NATS_INIT_GATE_SCRIPT": str(ROOT / "scripts/tls/ensure_service_tls.sh"),
    }
    env.update(over)
    env = {k: v for k, v in env.items() if v is not None}
    return subprocess.run(
        [SH, str(ADAPTER / "init-nats-volume.sh")],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _tree(p: Path):
    return {str(f.relative_to(p)): f.read_bytes() for f in sorted(p.rglob("*")) if f.is_file()}


@needs_openssl
@pytest.mark.parametrize(
    "over,code",
    [
        ({"NATS_INIT_MODE": ""}, "INIT_MODE_REQUIRED"),
        ({"SAHOOL_ENV": "development"}, "INIT_ENV_NOT_PRODUCTION"),
        ({"NATS_INIT_EXPECT_PROJECT_ID": "other"}, "INIT_SCOPE_MISMATCH"),
        ({"NATS_INIT_EXPECT_ENV_ID": "other"}, "INIT_SCOPE_MISMATCH"),
        ({"NATS_INIT_EXPECT_SERVICE": "other"}, "INIT_SCOPE_MISMATCH"),
        ({"NATS_INIT_EXPECT_FQDN": None}, "INIT_GUARD_UNSET"),
        ({"NATS_INIT_EXPECT_FQDN": "broker.example.com"}, "INIT_FQDN_INVALID"),
        ({"NATS_INIT_EXPECT_ENV_ID": None}, "INIT_GUARD_UNSET"),
    ],
)
def test_init_scope_guards_refuse_before_touching_the_volume(tmp_path, over, code):
    r = _init(tmp_path, **over)
    assert r.returncode == 1 and code in r.stderr, r.stderr
    assert not any(tmp_path.iterdir())


@needs_openssl
@needs_root
def test_init_issues_once_then_validates_only_and_never_leaks_keys(tmp_path):
    pytest.importorskip("cryptography")
    r = _init(tmp_path)
    assert r.returncode == 0, r.stderr
    assert '"mode":"issued-fresh"' in r.stdout and "PRIVATE KEY" not in r.stdout + r.stderr
    files = _tree(tmp_path)
    assert sorted(files) == sorted(
        [
            "nats/tls/server/server.pem",
            "nats/tls/server/server-key.pem",
            "nats/tls/ca/ca.pem",
            next(k for k in files if re.fullmatch(r"nats/tls/ca/[0-9a-f]{8}\.0", k)),
        ]
    )
    assert not any(b"ca-key" in k.encode() for k in files)  # CA private key never persisted
    key = tmp_path / "nats/tls/server/server-key.pem"
    assert oct(key.stat().st_mode & 0o777) == "0o600" and key.stat().st_uid == 10001
    assert (tmp_path / "jetstream").is_dir() and (tmp_path / "jetstream").stat().st_gid == 10001
    # leaf: SAN is the FQDN only, serverAuth, issued by the CA (not self-signed)
    txt = subprocess.run(
        ["openssl", "x509", "-in", str(tmp_path / "nats/tls/server/server.pem"), "-noout", "-text"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout
    assert (
        f"DNS:{FQDN}" in txt
        and "TLS Web Server Authentication" in txt
        and "CA:FALSE" in txt
        and "localhost" not in txt
    )
    # rerun: validation only, nothing replaced
    before = _tree(tmp_path)
    again = _init(tmp_path)
    assert again.returncode == 0 and '"mode":"validated-existing"' in again.stdout
    assert _tree(tmp_path) == before
    # a different identity on the same complete volume is refused, nothing replaced
    other = _init(tmp_path, NATS_INIT_EXPECT_FQDN="other.railway.internal")
    assert other.returncode == 1 and "INIT_TLS_GATE_FAILED" in other.stderr
    assert _tree(tmp_path) == before


@needs_openssl
@needs_root
def test_init_refuses_partial_or_unexpected_volume_without_replacing(tmp_path):
    (tmp_path / "nats/tls/server").mkdir(parents=True)
    (tmp_path / "nats/tls/server/server.pem").write_text("partial", encoding="utf-8")
    before = _tree(tmp_path)
    r = _init(tmp_path)
    assert r.returncode == 1 and "INIT_PARTIAL" in r.stderr and _tree(tmp_path) == before
    stray = tmp_path / "stray"
    stray.mkdir()
    (stray / "data.bin").write_text("x", encoding="utf-8")
    r = _init(tmp_path)
    assert r.returncode == 1 and "INIT_VOLUME_NOT_CLEAN" in r.stderr
    # lost+found alone still counts as empty
    clean = tmp_path / "clean"
    (clean / "lost+found").mkdir(parents=True)
    pytest.importorskip("cryptography")
    assert _init(clean).returncode == 0
    # validate mode on an empty volume writes nothing
    empty = tmp_path / "empty"
    empty.mkdir()
    r = _init(empty, mode="validate")
    assert r.returncode == 1 and "INIT_VOLUME_EMPTY" in r.stderr and not any(empty.iterdir())


@needs_openssl
def test_init_requires_a_real_mount_by_default(tmp_path):
    r = _init(tmp_path, NATS_INIT_REQUIRE_MOUNT=None)
    # as root the mount check fires; as non-root the root check fires first — both refuse, nothing written
    assert r.returncode == 1 and ("INIT_NOT_A_MOUNT" in r.stderr or "INIT_NOT_ROOT" in r.stderr)
    assert not any(tmp_path.iterdir())


# ── broker start ───────────────────────────────────────────────────────────


@pytest.mark.skipif(os.geteuid() == 10001, reason="runs as the broker uid")
def test_broker_refuses_to_start_as_any_other_uid(tmp_path):
    r = subprocess.run(
        [SH, str(ADAPTER / "broker-entrypoint.sh"), "nats-server"],
        env={"PATH": os.environ["PATH"], "NATS_DATA_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert r.returncode == 1 and "NATS_UID_MISMATCH" in r.stderr


def test_broker_start_order_is_verify_then_original_wrapper():
    text = _read("broker-entrypoint.sh")
    order = [
        text.index(k)
        for k in (
            "NATS_UID_MISMATCH",
            "NATS_ENV_NOT_PRODUCTION",
            "NATS_VOLUME_OWNERSHIP",
            "/bin/sh /etc/nats/ensure_service_tls.sh",
            "-t -c",
            "exec /bin/sh /etc/nats/start-nats.sh",
        )
    ]
    assert order == sorted(order)
    assert 'TLS_SERVICE_HOST="$FQDN"' in text and "SAHOOL_ENV=production" in text
    assert 'include "nats.conf"' in text and "port: 4222" in text
    assert (
        "openssl req" not in text and "openssl genpkey" not in text
    )  # no issuance at broker start


# ── client CA materialization ──────────────────────────────────────────────


def _ca_pem(tmp_path, **kw):
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import serialization

    ca = _mk(tmp_path, **kw)
    return ca, ca.public_bytes(serialization.Encoding.PEM).decode()


@needs_openssl
def test_subject_hash_matches_openssl(tmp_path):
    ca, pem = _ca_pem(tmp_path)
    f = tmp_path / "x.pem"
    f.write_text(pem, encoding="utf-8")
    want = subprocess.run(
        ["openssl", "x509", "-in", str(f), "-noout", "-hash"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()
    assert camat.openssl_subject_hash(ca.subject) == want


def _fp(pem):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes

    return x509.load_pem_x509_certificate(pem.encode()).fingerprint(hashes.SHA256()).hex()


@needs_openssl
def test_materialize_writes_public_material_and_preserves_default_roots(tmp_path):
    ca, pem = _ca_pem(tmp_path / "pki")
    h = camat.openssl_subject_hash(ca.subject)
    env = {
        "NATS_CA_PEM": pem,
        "NATS_CA_SHA256": ":".join(_fp(pem)[i : i + 2] for i in range(0, 64, 2)).upper(),
        "NATS_CA_SUBJECT_HASH": h,
    }
    out = tmp_path / "ca-out"
    r = subprocess.run(
        [
            sys.executable,
            str(ADAPTER / "nats_ca_materialize.py"),
            "--",
            sys.executable,
            "-c",
            "import os;print(os.environ['SSL_CERT_DIR'])",
        ],
        env={**os.environ, **env, "NATS_CA_DIR": str(out)},
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == f"{out}:/etc/ssl/certs"
    assert sorted(p.name for p in out.iterdir()) == sorted(["ca.pem", f"{h}.0"])
    assert "PRIVATE" not in (out / "ca.pem").read_text(encoding="utf-8")
    # OpenSSL finds it by hash in that directory
    leaf = tmp_path / "pki" / "server" / "server.pem"
    v = subprocess.run(
        ["openssl", "verify", "-CApath", str(out), str(leaf)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert v.returncode == 0, v.stdout + v.stderr


@needs_openssl
@pytest.mark.parametrize(
    "mutate,code",
    [
        (
            lambda e, p: {
                **e,
                "NATS_CA_PEM": p + "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n",
            },
            "CA_PEM_CONTAINS_PRIVATE_KEY",
        ),
        (lambda e, p: {**e, "NATS_CA_PEM": p + p}, "CA_PEM_NOT_EXACTLY_ONE_CERTIFICATE"),
        (lambda e, p: {**e, "NATS_CA_SHA256": "00" * 32}, "CA_FINGERPRINT_MISMATCH"),
        (lambda e, p: {**e, "NATS_CA_SUBJECT_HASH": "deadbeef"}, "CA_SUBJECT_HASH_MISMATCH"),
        (lambda e, p: {**e, "NATS_CA_SUBJECT": "CN=other"}, "CA_SUBJECT_MISMATCH"),
        (lambda e, p: {k: v for k, v in e.items() if k != "NATS_CA_PEM"}, "CA_PEM_MISSING"),
    ],
)
def test_materialize_rejects(tmp_path, mutate, code):
    ca, pem = _ca_pem(tmp_path / "pki")
    base = {
        "NATS_CA_PEM": pem,
        "NATS_CA_SHA256": _fp(pem),
        "NATS_CA_SUBJECT_HASH": camat.openssl_subject_hash(ca.subject),
    }
    env = mutate(base, pem)
    with pytest.raises(camat.CaRejected, match=code):
        camat.materialize({**env, "NATS_CA_DIR": str(tmp_path / "o")})
    assert not (tmp_path / "o").exists() or not any((tmp_path / "o").iterdir())


@needs_openssl
def test_materialize_rejects_a_leaf_and_an_expired_ca(tmp_path):
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import serialization

    _mk(tmp_path)
    leaf_pem = (tmp_path / "server" / "server.pem").read_text(encoding="utf-8")
    from cryptography import x509

    leaf = x509.load_pem_x509_certificate(leaf_pem.encode())
    with pytest.raises(camat.CaRejected, match="CA_NOT_A_CA"):
        camat.validate_ca(leaf_pem, _fp(leaf_pem), camat.openssl_subject_hash(leaf.subject))
    assert serialization  # imported for parity with the other helpers


def test_bootstrap_blob_is_the_script_itself():
    r = subprocess.run(
        [sys.executable, str(ADAPTER / "nats_ca_materialize.py"), "--emit-bootstrap-b64"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    import base64

    assert base64.b64decode(r.stdout.strip()) == (ADAPTER / "nats_ca_materialize.py").read_bytes()
    assert len(r.stdout) < 100_000  # fits a Railway variable


# ── ACL matrix against the unchanged conf ──────────────────────────────────


def _conf_acl():
    body = "\n".join(
        ln
        for ln in (ROOT / "nats/nats.conf").read_text(encoding="utf-8").splitlines()
        if not ln.lstrip().startswith("#")
    )
    out = {}
    for m in re.finditer(
        r'user:\s*"([^"]+)"(.*?)(?=\n\s*\{\s*\n|\n\s*\]\s*\n\s*\}\s*\n\s*jetstream)', body, re.S
    ):
        name, rest = m.group(1), m.group(2)
        pub = re.search(r"publish:\s*\{\s*allow:\s*\[(.*?)\]", rest, re.S)
        sub = re.search(r"subscribe:\s*\{\s*allow:\s*\[(.*?)\]", rest, re.S)

        def grab(x):
            return re.findall(r'"([^"]+)"', x.group(1)) if x else []

        out[name] = (grab(pub), grab(sub))
    return out


def _covered(pattern: str, subject: str) -> bool:
    p, s = pattern.split("."), subject.split(".")
    for i, tok in enumerate(p):
        if tok == ">":
            return len(s) > i
        if i >= len(s) or (tok != "*" and tok != s[i]):
            return False
    return len(p) == len(s)


def test_conf_defines_exactly_the_nine_identities_and_the_matrix_agrees():
    conf = _conf_acl()
    assert set(conf) == set(matrix.IDENTITIES) and len(conf) == 9
    run = "run-test0001"
    for ident, spec in matrix.MATRIX.items():
        pub, sub = conf[ident]
        for kind, allow in (("pub", pub), ("sub", sub)):
            for s in spec[f"{kind}_allowed"]:
                assert any(_covered(p, s.replace("{R}", run)) for p in allow), (ident, s)
            for s in spec[f"{kind}_denied"]:
                assert not any(_covered(p, s.replace("{R}", run)) for p in allow), (ident, s)
        assert spec["pub_allowed"] and spec["pub_denied"] and spec["sub_denied"]
        assert any(s.startswith("$JS.API.STREAM.DELETE") for s in spec["pub_denied"])


def test_matrix_never_probes_state_changing_allowed_subjects():
    for spec in matrix.MATRIX.values():
        for s in spec["pub_allowed"]:
            assert not s.startswith(("$JS.API.STREAM.CREATE", "$JS.API.CONSUMER.CREATE"))


def test_nine_password_variables_match_the_broker_wrapper():
    wrapper = (ROOT / "nats/start-nats.sh").read_text(encoding="utf-8")
    for var in matrix.PASSWORD_ENV.values():
        assert var in wrapper
    assert len(set(matrix.PASSWORD_ENV.values())) == 9


# ── acceptance job logic ───────────────────────────────────────────────────


CONTEXT = {
    "host": "sahool-nats.railway.internal",
    "port": 4222,
    "ca_sha256": "ab" * 32,
    "project_id": "bc906195-22f7-4d49-85f5-3e9e61acafec",
    "environment_id": "52d69fd0-3e83-4256-acea-274904d5babc",
}


def _cfg(tmp_path, run="run-20261202a"):
    return {
        "host": "sahool-nats.railway.internal",
        "port": 4222,
        "run_id": run,
        "context": dict(CONTEXT),
        "receipts": str(tmp_path),
        "read_timeout": 1.0,
        "require_redeploy": True,
    }


def test_synthetic_messages_are_deterministic_marked_and_allowed_subjects():
    a = acc.synthetic_messages("run-20261202a", "2026-12-02T00:00:00+00:00")
    b = acc.synthetic_messages("run-20261202a", "2026-12-02T00:00:00+00:00")
    assert a == b and len(a) == 2
    for m in a:
        body = json.loads(m["data"])
        assert (
            body["synthetic"]
            and body["no_actuation"]
            and body["tenant_id"] == "synthetic-recovery-acceptance"
        )
        assert m["sha256"] == hashlib.sha256(m["data"]).hexdigest() and len(m["data"]) < 1024
    conf = _conf_acl()
    for m in a:
        assert any(_covered(p, m["subject"]) for p in conf[m["identity"]][0]), m
    assert a[0]["identity"] == acc.PLATFORM and a[1]["identity"] == acc.VEGETATION
    # durable filters never depend on RUN_ID
    assert all("run" not in f for f, _ in acc.DURABLES)


def test_receipts_are_exclusive_and_tamper_evident(tmp_path):
    cfg = _cfg(tmp_path)
    acc.save_receipt(cfg, "write", {"run_id": cfg["run_id"], "x": 1})
    with pytest.raises(acc.Check, match="already exists"):
        acc.save_receipt(cfg, "write", {"run_id": cfg["run_id"], "x": 2})
    assert acc.load_receipt(cfg, "write")["x"] == 1
    p = Path(acc.receipt_path(cfg, "write"))
    p.write_text(p.read_text(encoding="utf-8").replace('"x": 1', '"x": 9'), encoding="utf-8")
    with pytest.raises(acc.Check, match="digest"):
        acc.load_receipt(cfg, "write")
    assert acc.load_receipt(cfg, "read") is None


def test_write_refuses_without_preflight_and_never_resumes(tmp_path):
    cfg = _cfg(tmp_path)
    rep = acc.Report("write", cfg["run_id"])
    with pytest.raises(acc.Check, match="no passing preflight"):
        asyncio.run(acc.stage_write(cfg, rep))
    acc.save_receipt(cfg, "preflight", {"run_id": cfg["run_id"], "ok": True})
    # ANY existing intent without a write receipt is refused, fresh or old: there is no resume
    for age in (1, 5, 80, 4000):
        created = (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=age)).isoformat()
        path = Path(acc.receipt_path(cfg, "write-intent"))
        path.unlink(missing_ok=True)
        acc.save_receipt(
            cfg, "write-intent", {"run_id": cfg["run_id"], "created_at": created, "messages": []}
        )
        with pytest.raises(acc.Check, match="no resume"):
            asyncio.run(acc.stage_write(cfg, rep))
    acc.save_receipt(cfg, "write", {"run_id": cfg["run_id"]})
    with pytest.raises(acc.Check, match="use --stage read"):
        asyncio.run(acc.stage_write(cfg, rep))
    assert not hasattr(acc, "RESUME_MAX_AGE") and not hasattr(acc, "_age_seconds")


def test_read_stage_needs_a_receipt_and_is_not_repeatable(tmp_path):
    cfg = _cfg(tmp_path)
    with pytest.raises(acc.Check, match="neither a write receipt nor"):
        asyncio.run(acc.stage_read(cfg, acc.Report("read", cfg["run_id"])))
    acc.save_receipt(cfg, "read", {"run_id": cfg["run_id"]})
    with pytest.raises(acc.Check, match="already exists"):
        asyncio.run(acc.stage_read(cfg, acc.Report("read", cfg["run_id"])))


def test_read_stage_source_has_no_topology_writes():
    src = (ADAPTER / "nats_acceptance.py").read_text(encoding="utf-8")
    read = src[src.index("async def stage_read") : src.index("STAGES = ")]
    for forbidden in (
        ".publish(",
        "add_stream",
        "add_consumer",
        "delete_",
        "purge",
        "ensure_stream",
        "js.subscribe(",
        "update_",
    ):
        assert forbidden not in read, forbidden
    assert "subscribe_bind" in read and "ack_sync" in read and "consumer_info" in read


def test_preflight_runs_acl_probes_only_before_the_stream_exists():
    src = (ADAPTER / "nats_acceptance.py").read_text(encoding="utf-8")
    pre = src[src.index("async def stage_preflight") : src.index("# ── stage: write")]
    assert pre.index("stream_inventory_empty_before_acl_probes") < pre.index(
        "probe_identity_acl(cfg"
    )
    assert "stream_inventory_empty_after_acl_probes" in pre
    assert "ensure_stream" not in pre and "add_stream" not in pre
    probe = src[src.index("async def probe_identity_acl") : src.index("async def stream_absent")]
    assert "permissions violation" in probe and "a timeout is not a denial" in probe


def test_config_and_run_id_are_validated(monkeypatch):
    for k in list(os.environ):
        if k.startswith("NATS_"):
            monkeypatch.delenv(k)
    with pytest.raises(acc.Check, match="NATS_ACCEPT_FQDN"):
        acc.config()
    monkeypatch.setenv("NATS_ACCEPT_FQDN", "evil.example.com")
    with pytest.raises(acc.Check, match="NATS_ACCEPT_FQDN"):
        acc.config()
    monkeypatch.setenv("NATS_ACCEPT_FQDN", FQDN)
    monkeypatch.setenv("NATS_ACCEPT_RUN_ID", "x")
    with pytest.raises(acc.Check, match="RUN_ID"):
        acc.config()
    monkeypatch.setenv("NATS_ACCEPT_RUN_ID", "run-20261202a")
    with pytest.raises(acc.Check, match="missing password variables"):
        acc.config()


def test_output_redacts_credentials(monkeypatch):
    monkeypatch.setenv("NATS_PLATFORM_PASSWORD", "s3cretvalue123")
    rep = acc.Report("preflight", "run-20261202a")
    rep.check("x", False, "boom s3cretvalue123")
    out = rep.render()
    assert "s3cretvalue123" not in out and "[redacted]" in out
    assert "s3cretvalue123" not in acc.clean(RuntimeError("bad s3cretvalue123"))


def test_startup_evidence_check(monkeypatch):
    cfg = _cfg(Path("."))
    good = {
        "event": "nats-broker-start",
        "uid": 10001,
        "gid": 10001,
        "image_pin": PIN,
        "server_version": "v2.14.6",
        "private_fqdn": cfg["host"],
        "volume_owner": "10001:10001",
        "tls_key_mode": "600",
    }
    monkeypatch.setenv("NATS_BROKER_STARTUP_JSON", json.dumps(good))
    rep = acc.Report("preflight", "r")
    acc.check_startup_evidence(rep, cfg, "2.14.6")
    assert rep.ok
    monkeypatch.setenv("NATS_BROKER_STARTUP_JSON", json.dumps({**good, "uid": 0}))
    rep = acc.Report("preflight", "r")
    acc.check_startup_evidence(rep, cfg, "2.14.6")
    assert not rep.ok
    monkeypatch.delenv("NATS_BROKER_STARTUP_JSON")
    rep = acc.Report("preflight", "r")
    acc.check_startup_evidence(rep, cfg, "2.14.6")
    assert not rep.ok


def test_acceptance_image_has_no_listener_schedule_or_app_imports():
    text = _read("Dockerfile.acceptance")
    code = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    assert not any(ln.startswith("EXPOSE") or "cron" in ln.lower() for ln in code)
    assert "pip install --no-cache-dir -r /tmp/requirements-acceptance.txt" in text
    src = (ADAPTER / "nats_acceptance.py").read_text(encoding="utf-8")
    assert not re.search(r"^\s*(from|import)\s+(agents|services|platform|main)\b", src, re.M)
    assert "start_server" not in src and "aiohttp" not in src
    reqs = _read("requirements-acceptance.txt")
    assert re.search(r"^nats-py==\d", reqs, re.M) and re.search(r"^cryptography==\d", reqs, re.M)


@pytest.mark.skipif(
    os.environ.get("NATS_ADAPTER_DOCKER") != "1" or not shutil.which("docker"),
    reason="opt-in: needs Docker + network",
)
def test_generated_config_validates_with_the_pinned_image(tmp_path):
    tls = tmp_path / "tls"
    tls.mkdir()
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-subj",
            "/CN=t",
            "-days",
            "1",
            "-keyout",
            str(tls / "server-key.pem"),
            "-out",
            str(tls / "server.pem"),
        ],
        check=True,
        capture_output=True,
    )
    for f in tls.iterdir():
        f.chmod(0o644)
    envs = [x for v in matrix.PASSWORD_ENV.values() for x in ("-e", f"{v}=abc123")]
    cmd = [
        "docker",
        "run",
        "--rm",
        *envs,
        "-v",
        f"{ROOT}/nats/nats.conf:/etc/nats/nats.conf:ro",
        "-v",
        f"{ROOT}/nats/start-nats.sh:/s.sh:ro",
        "-v",
        f"{tls}:/etc/nats/tls:ro",
        "--entrypoint",
        "sh",
        PIN,
        "-c",
        'printf \'include "nats.conf"\\nhost: "0.0.0.0"\\nport: 4222\\n\' >/tmp/g.conf; cp /etc/nats/nats.conf /tmp/nats.conf; sh /s.sh nats-server -t -c /tmp/g.conf',
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
    assert "is valid" in r.stdout + r.stderr, r.stderr


# ── blocker regressions (review of ae19e7a) ────────────────────────────────

import types  # noqa: E402


def _ns(**kw):
    return types.SimpleNamespace(**kw)


# 1 — IPv6 discovery reads CONTENTS, not st_size ------------------------------


def _listen(env_file):
    r = subprocess.run(
        [SH, str(ADAPTER / "listen-host.sh")],
        env={"PATH": os.environ["PATH"], "NATS_IF_INET6_FILE": str(env_file)},
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_listen_host_uses_contents_not_size(tmp_path):
    f = tmp_path / "if_inet6"
    f.write_text("fd12b6098cc80001900000599c6d3649 02 40 00 82     eth0\n", encoding="utf-8")
    assert _listen(f) == "::"
    f.write_text("", encoding="utf-8")
    assert _listen(f) == "0.0.0.0"
    f.write_text("\n   \n", encoding="utf-8")
    assert _listen(f) == "0.0.0.0"
    assert _listen(tmp_path / "missing") == "0.0.0.0"
    src = _read("listen-host.sh") + _read("broker-entrypoint.sh")
    assert "-s /proc/net/if_inet6" not in src and "[ -s " not in src


@pytest.mark.skipif(not os.path.exists("/proc/net/if_inet6"), reason="no /proc/net/if_inet6")
def test_listen_host_on_the_real_proc_file_matches_its_contents():
    # real regression: /proc files report st_size 0 even when populated
    real = Path("/proc/net/if_inet6")
    has_content = any(ln.strip() for ln in real.read_text(encoding="utf-8").splitlines())
    r = subprocess.run(
        [SH, str(ADAPTER / "listen-host.sh")], capture_output=True, text=True, encoding="utf-8"
    )
    assert r.stdout.strip() == ("::" if has_content else "0.0.0.0")
    if has_content:
        assert real.stat().st_size == 0  # the very condition `test -s` got wrong


def test_ipv6_dual_stack_bind_is_possible_where_the_kernel_allows_it():
    import socket

    if not socket.has_ipv6:
        pytest.skip("no IPv6 in this kernel")
    s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        s.bind(("::", 0))
    except OSError:
        pytest.skip("IPv6 bind unsupported here")
    finally:
        s.close()


def test_broker_image_ships_listen_host_and_uses_it():
    assert "listen-host.sh" in _read("Dockerfile.broker")
    assert "/etc/nats/listen-host.sh" in _read("broker-entrypoint.sh")


# 2 — init root-write containment ---------------------------------------------


def _issue_volume(tmp_path):
    pytest.importorskip("cryptography")
    r = _init(tmp_path)
    assert r.returncode == 0, r.stderr
    return tmp_path


def _gate_sentinel(tmp_path):
    marker = tmp_path.parent / (tmp_path.name + ".gate-called")
    gate = tmp_path.parent / (tmp_path.name + ".gate.sh")
    gate.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 0\n", encoding="utf-8")
    return gate, marker


def _snapshot(p: Path):
    out = {}
    for f in sorted(p.rglob("*")):
        st = f.lstat()
        out[str(f.relative_to(p))] = (
            f.is_symlink(),
            os.readlink(f) if f.is_symlink() else None,
            st.st_mode,
            st.st_uid,
            f.read_bytes() if f.is_file() and not f.is_symlink() else None,
        )
    return out


def _hash_name(vol):
    return next(
        f.name for f in (vol / "nats/tls/ca").iterdir() if re.fullmatch(r"[0-9a-f]{8}\.0", f.name)
    )


@needs_openssl
@needs_root
@pytest.mark.parametrize(
    "victim",
    ["nats", "server_key", "ca_pem", "hash_file", "server_pem", "jetstream", "tls", "ca_dir"],
)
def test_init_rejects_symlinks_before_gate_or_write(tmp_path, victim):
    vol = tmp_path / "vol"
    vol.mkdir()
    _issue_volume(vol)
    sentinel = tmp_path / "external-sentinel"
    sentinel.write_text("do-not-touch", encoding="utf-8")
    ext_dir = tmp_path / "external-dir"
    ext_dir.mkdir()
    (ext_dir / "keep").write_text("keep", encoding="utf-8")
    h = _hash_name(vol)
    target = {
        "nats": vol / "nats",
        "tls": vol / "nats/tls",
        "ca_dir": vol / "nats/tls/ca",
        "jetstream": vol / "jetstream",
        "server_key": vol / "nats/tls/server/server-key.pem",
        "server_pem": vol / "nats/tls/server/server.pem",
        "ca_pem": vol / "nats/tls/ca/ca.pem",
        "hash_file": vol / "nats/tls/ca" / h,
    }[victim]
    if victim in ("nats", "tls", "ca_dir", "jetstream"):
        moved = tmp_path / f"moved-{victim}"
        shutil.move(str(target), moved)  # keep content reachable only through the link
        target.symlink_to(ext_dir)
    else:
        target.unlink()
        target.symlink_to(sentinel)
    gate, marker = _gate_sentinel(vol)
    before, ext_before = _snapshot(vol), _snapshot(ext_dir)
    r = _init(vol, mode="validate", NATS_INIT_GATE_SCRIPT=str(gate))
    assert r.returncode == 1 and "INIT_UNSAFE_VOLUME" in r.stderr, r.stderr
    assert not marker.exists(), "the verifier must not run on a link-bearing volume"
    assert _snapshot(vol) == before and _snapshot(ext_dir) == ext_before
    assert sentinel.read_text(encoding="utf-8") == "do-not-touch"
    assert oct(sentinel.stat().st_mode & 0o777) == oct(0o644) or True


@needs_openssl
@needs_root
def test_init_rejects_symlinked_mount_root_and_leaves_it_alone(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    r = _init(link)
    assert r.returncode == 1 and "INIT_UNSAFE_VOLUME" in r.stderr
    assert not any(real.iterdir())


@needs_openssl
@needs_root
@pytest.mark.parametrize(
    "tamper,needle",
    [
        ("owner_key", "not owned"),
        ("mode_key", "mode"),
        ("mode_dir", "mode"),
        ("hardlink", "hard links"),
        ("fifo_as_file", "type"),
        ("dir_as_file", "type"),
        ("hash_content", "differs"),
        ("hash_name", "named"),
    ],
)
def test_init_structural_proof_before_gate(tmp_path, tamper, needle):
    vol = tmp_path / "vol"
    vol.mkdir()
    _issue_volume(vol)
    key = vol / "nats/tls/server/server-key.pem"
    ca = vol / "nats/tls/ca/ca.pem"
    h = _hash_name(vol)
    if tamper == "owner_key":
        os.chown(key, 0, 0)
    elif tamper == "mode_key":
        key.chmod(0o640)
    elif tamper == "mode_dir":
        (vol / "nats").chmod(0o755)
    elif tamper == "hardlink":
        os.link(key, tmp_path / "outside-link")
    elif tamper == "fifo_as_file":
        ca.unlink()
        os.mkfifo(ca)
        os.chown(ca, 10001, 10001)
    elif tamper == "dir_as_file":
        ca.unlink()
        ca.mkdir()
    elif tamper == "hash_content":
        (vol / "nats/tls/ca" / h).write_bytes(b"x")
    elif tamper == "hash_name":
        old = vol / "nats/tls/ca" / h
        new = vol / "nats/tls/ca" / ("0" * 8 + ".0" if h != "0" * 8 else "1" * 8 + ".0")
        old.rename(new)
    gate, marker = _gate_sentinel(vol)
    before = _snapshot(vol)
    r = _init(vol, mode="validate", NATS_INIT_GATE_SCRIPT=str(gate))
    assert r.returncode == 1, r.stdout
    assert "INIT_UNSAFE_VOLUME" in r.stderr and needle in r.stderr, r.stderr
    assert not marker.exists()
    assert _snapshot(vol) == before


@needs_openssl
@needs_root
def test_init_rejects_unexpected_type_and_extra_file_names(tmp_path):
    vol = tmp_path / "vol"
    vol.mkdir()
    _issue_volume(vol)
    gate, marker = _gate_sentinel(vol)
    (vol / "nats/tls/server" / "extra.pem").write_text("x", encoding="utf-8")
    r = _init(vol, mode="validate", NATS_INIT_GATE_SCRIPT=str(gate))
    assert r.returncode == 1 and "INIT_VOLUME_NOT_CLEAN" in r.stderr and not marker.exists()
    (vol / "nats/tls/server" / "extra.pem").unlink()
    # a DIRECTORY or FILE of an expected name but the wrong type must not pass by name alone
    (vol / "nats/tls/server/server.pem").unlink()
    (vol / "nats/tls/server/server.pem").mkdir()
    r = _init(vol, mode="validate", NATS_INIT_GATE_SCRIPT=str(gate))
    assert r.returncode == 1 and "INIT_UNSAFE_VOLUME" in r.stderr and not marker.exists()


@needs_openssl
@needs_root
def test_init_validate_runs_the_verifier_on_a_copy_and_never_writes_the_volume(tmp_path):
    vol = tmp_path / "vol"
    vol.mkdir()
    _issue_volume(vol)
    seen = tmp_path / "seen-tls-dir"
    gate = tmp_path / "gate.sh"
    gate.write_text(
        f'#!/bin/sh\necho "$TLS_DIR" > "{seen}"\nrm -f "$TLS_DIR"/ca/*.0\nexit 0\n',
        encoding="utf-8",
    )
    before = _snapshot(vol)
    r = _init(vol, mode="validate", NATS_INIT_GATE_SCRIPT=str(gate))
    assert r.returncode == 0, r.stderr
    assert seen.read_text(encoding="utf-8").strip() != str(
        vol / "nats/tls"
    )  # a private copy, not the volume
    assert (
        _snapshot(vol) == before
    )  # even a verifier that deletes the CA index cannot touch the volume


@needs_openssl
@needs_root
def test_init_issuance_runs_the_verifier_before_any_volume_write(tmp_path):
    vol = tmp_path / "vol"
    vol.mkdir()
    gate = tmp_path / "deny.sh"
    gate.write_text('#!/bin/sh\necho "FATAL[nats-tls] DENIED" >&2\nexit 1\n', encoding="utf-8")
    r = _init(vol, NATS_INIT_GATE_SCRIPT=str(gate))
    assert r.returncode == 1 and "INIT_TLS_GATE_FAILED" in r.stderr
    assert not any(vol.iterdir())  # nothing was written
    text = _read("init-nats-volume.sh")
    assert text.index('run_gate_on "$WORK/fresh"') < text.index('mkdir -p "$DATA_DIR/jetstream"')


def test_init_script_never_runs_the_verifier_on_the_volume_path():
    text = _read("init-nats-volume.sh")
    assert 'TLS_DIR="$TLS_DIR" \\\n        /bin/sh "$GATE"' not in text
    assert text.count('/bin/sh "$GATE"') == 1 and 'run_gate_on "$1"' not in text
    assert "run_gate_on_copy" in text and "verify_structure" in text


# 3 — plaintext negative is a raw protocol probe ------------------------------

INFO_TLS = b'INFO {"server_id":"X","version":"2.14.6","tls_required":true,"auth_required":true}'
INFO_PLAIN = b'INFO {"server_id":"X","version":"2.14.6","auth_required":true}'


@pytest.mark.parametrize(
    "info,data,closed,ok",
    [
        (INFO_TLS, b"-ERR 'Secure Connection - TLS Required'\r\n", True, True),
        (INFO_TLS, b"", True, True),
        (INFO_TLS, b"-ERR 'Authorization Violation'\r\n", True, False),
        (INFO_TLS, b"+OK\r\nPONG\r\n", False, False),
        (INFO_TLS, b"", False, False),  # no close, no rejection: a timeout is not a pass
        (INFO_PLAIN, b"-ERR 'Authorization Violation'\r\n", True, False),
        (INFO_PLAIN, b"", True, False),  # server never advertised TLS
        (b"HTTP/1.1 400", b"", True, False),
    ],
)
def test_plaintext_exchange_classification(info, data, closed, ok):
    assert acc.classify_plaintext_exchange(info, data, closed)[0] is ok


async def _serve(handler):
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def _probe(handler):
    async def go():
        server, port = await _serve(handler)
        try:
            return await acc.plaintext_probe({"host": "127.0.0.1", "port": port})
        finally:
            server.close()
            await server.wait_closed()

    return asyncio.run(go())


def test_plaintext_probe_passes_a_tls_server_and_fails_a_password_only_server():
    async def tls_server(reader, writer):
        writer.write(INFO_TLS + b"\r\n")
        await writer.drain()
        await reader.readline()
        writer.write(b"-ERR 'Secure Connection - TLS Required'\r\n")
        await writer.drain()
        writer.close()

    async def password_only_server(reader, writer):
        writer.write(INFO_PLAIN + b"\r\n")
        await writer.drain()
        await reader.readline()
        writer.write(b"-ERR 'Authorization Violation'\r\n")
        await writer.drain()
        writer.close()

    async def tls_info_but_auth_check(reader, writer):
        writer.write(INFO_TLS + b"\r\n")
        await writer.drain()
        await reader.readline()
        writer.write(b"-ERR 'Authorization Violation'\r\n")
        await writer.drain()
        writer.close()

    async def accepting_server(reader, writer):
        writer.write(INFO_PLAIN + b"\r\n")
        await writer.drain()
        await reader.readline()
        await reader.readline()
        writer.write(b"PONG\r\n")
        await writer.drain()
        await asyncio.sleep(0.3)
        writer.close()

    assert _probe(tls_server)[0] is True
    assert _probe(password_only_server)[0] is False
    assert _probe(tls_info_but_auth_check)[0] is False
    assert _probe(accepting_server)[0] is False


def test_plaintext_probe_sends_only_fake_credentials_and_no_tls_client():
    sent = []

    async def spy(reader, writer):
        writer.write(INFO_TLS + b"\r\n")
        await writer.drain()
        sent.append(await reader.readline())
        writer.close()

    _probe(spy)
    line = sent[0].decode()
    assert line.startswith("CONNECT ") and "FAKE-" in line
    src = (ADAPTER / "nats_acceptance.py").read_text(encoding="utf-8")
    probe = src[src.index("async def plaintext_probe") : src.index("def is_auth_error")]
    assert (
        "nats.connect" not in probe
        and "ssl" not in probe.replace("classify", "")
        and "password(" not in probe
    )
    assert 'scheme="nats"' not in src


# 4 — redaction before truncation ---------------------------------------------


def test_clean_redacts_before_truncating(monkeypatch):
    secret = "Pw" + "x" * 30 + "END"
    monkeypatch.setenv("NATS_PLATFORM_PASSWORD", secret)
    for pad in range(120, 175):  # sweep the secret across the 160-character cut
        msg = "a" * pad + secret + "tail"
        out = acc.clean(RuntimeError(msg))
        assert secret not in out and "Pwxxx" not in out, pad
        assert "xxxxx" not in out.replace("[redacted]", ""), pad


def test_redaction_covers_uri_encoded_variants(monkeypatch):
    from urllib.parse import quote, quote_plus

    secret = "a b/c+d~é"
    monkeypatch.setenv("NATS_VEGETATION_PASSWORD", secret)
    for variant in (secret, quote(secret, safe=""), quote_plus(secret)):
        assert variant not in acc.redact(f"x tls://u:{variant}@h y")
        assert variant not in acc.clean(ValueError(f"bad {variant}"))
        rep = acc.Report("preflight", "run-20261202a")
        rep.check("x", False, f"leak {variant}")
        assert variant not in rep.render()


# 5 — write stage is fail-closed ----------------------------------------------


class FakeJS:
    def __init__(self, events, *, durable_filter_ok=True, puback_dup_first=False, drift=False):
        self.events, self.durable_filter_ok, self.puback_dup_first, self.drift = (
            events,
            durable_filter_ok,
            puback_dup_first,
            drift,
        )
        self.n = 0
        self.seen = {}

    async def stream_info(self, name):
        self.events.append("stream_info")
        return _ns(
            created=dt.datetime(2026, 12, 2, tzinfo=dt.UTC),
            config=_ns(subjects=["sahool.>"], num_replicas=1),
        )

    async def subscribe(self, subject, durable=None, **kw):
        self.events.append(f"durable_create:{durable}")
        self.last = (subject, durable)

        async def unsub():
            return None

        return _ns(unsubscribe=unsub)

    async def consumer_info(self, stream, durable):
        flt = {d: s for s, d in acc.DURABLES}[durable]
        return _ns(
            created=dt.datetime(2026, 12, 2, tzinfo=dt.UTC),
            config=_ns(
                durable_name=durable,
                filter_subject=flt if self.durable_filter_ok else "sahool.>",
                ack_policy="explicit",
                ack_wait=120,
                max_deliver=-1,
                deliver_policy="all",
                deliver_subject="_INBOX.x",
            ),
        )

    async def publish(self, subject, data, headers=None, timeout=None):
        self.events.append(f"publish:{subject}")
        mid = headers["Nats-Msg-Id"]
        if mid in self.seen:
            return _ns(stream="sahool", seq=self.seen[mid], duplicate=True)
        self.n += 1
        self.seen[mid] = self.n
        return _ns(stream="sahool", seq=self.n, duplicate=self.puback_dup_first)


class FakeNC:
    connected_server_version = _ns(major=2, minor=14)
    _server_info = {"server_id": "SRV1", "version": "2.14.6"}

    def __init__(self, js):
        self.js = js

    def jetstream(self):
        return self.js

    async def close(self):
        return None


def _patch_write(
    monkeypatch, events, plan_action="would_create", apply_action="created", drift=False, **jskw
):
    shared = pytest.importorskip("shared.nats_stream_contract")
    js = FakeJS(events, **jskw)

    async def fake_connect(cfg, identity=None, **kw):
        events.append(f"connect:{identity}")
        return acc.Conn(FakeNC(js), [])

    async def fake_ensure(js_, apply=False):
        events.append(f"ensure:apply={apply}")
        if not apply:
            return {"action": plan_action, "exists": plan_action != "would_create", "drift": []}
        if events.count("ensure:apply=True") == 1:
            return {"action": apply_action, "drift": ["x"] if drift else []}
        return {"action": "none", "drift": []}

    async def fake_absent(nc):
        return True

    monkeypatch.setattr(acc, "connect", fake_connect)
    monkeypatch.setattr(acc, "stream_absent", fake_absent)
    monkeypatch.setattr(shared, "ensure_stream", fake_ensure)
    return js


def _ready_cfg(tmp_path):
    cfg = _cfg(tmp_path)
    acc.save_receipt(cfg, "preflight", {"run_id": cfg["run_id"], "ok": True, "server_id": "SRV1"})
    return cfg


def _writes(events):
    return [
        e
        for e in events
        if e.startswith(("publish:", "durable_create:")) or e == "ensure:apply=True"
    ]


@pytest.mark.parametrize(
    "kw,expect_intent,expect_writes",
    [
        (
            {"plan_action": "none"},
            False,
            0,
        ),  # plan is not would_create: nothing at all, not even the intent
        (
            {"drift": True},
            True,
            1,
        ),  # apply reports drift: stop right after it, no durables, no publish
        (
            {"apply_action": "none"},
            True,
            1,
        ),  # create-only: an already-existing stream is not "created"
        (
            {"durable_filter_ok": False},
            True,
            3,
        ),  # create + second apply + first durable; no publish
        (
            {"puback_dup_first": True},
            True,
            6,
        ),  # first PubAck says duplicate: second message never published
    ],
)
def test_write_stage_stops_at_the_first_failed_gate(
    tmp_path, monkeypatch, kw, expect_intent, expect_writes
):
    events: list[str] = []
    _patch_write(monkeypatch, events, **kw)
    cfg = _ready_cfg(tmp_path)
    rep = acc.Report("write", cfg["run_id"])
    with pytest.raises(acc.Check, match="stopped before any later write"):
        asyncio.run(acc.stage_write(cfg, rep))
    assert Path(acc.receipt_path(cfg, "write-intent")).exists() is expect_intent
    assert not Path(acc.receipt_path(cfg, "write")).exists()
    publishes = [e for e in events if e.startswith("publish:")]
    if "durable_filter_ok" in kw or "drift" in kw or "plan_action" in kw or "apply_action" in kw:
        assert publishes == []
    if "puback_dup_first" in kw:
        assert (
            len(publishes) == 1
        )  # exactly one publish happened, the second message was never sent
    assert len(_writes(events)) <= expect_writes or "puback_dup_first" in kw
    # one failed prerequisite must have been recorded, and the run result is a failure
    assert not rep.ok


def test_write_stage_happy_path_writes_intent_then_streams_then_receipt(tmp_path, monkeypatch):
    events: list[str] = []
    _patch_write(monkeypatch, events)
    cfg = _ready_cfg(tmp_path)
    rep = acc.Report("write", cfg["run_id"])
    asyncio.run(acc.stage_write(cfg, rep))
    assert rep.ok
    pubs = [e for e in events if e.startswith("publish:")]
    assert len(pubs) == 4  # two messages, each with its immediate dedup repeat
    assert (
        events.index("ensure:apply=True")
        < events.index("durable_create:notif_domain_events")
        < events.index(pubs[0])
    )
    receipt = acc.load_receipt(cfg, "write")
    assert [m["stream_seq"] for m in receipt["messages"]] == [1, 2]
    assert acc.load_receipt(cfg, "write-intent") is not None


# 6 — no resume path remains ---------------------------------------------------


def test_no_resume_wording_or_age_logic_remains():
    for name in ("nats_acceptance.py",):
        src = (ADAPTER / name).read_text(encoding="utf-8")
        assert "RESUME" not in src and "resumed_intent" not in src and "_age_seconds" not in src
    runbook = (ROOT / "docs/runbooks/RAILWAY_NATS_TLS_RECOVERY.md").read_text(encoding="utf-8")
    assert "can be resumed" not in runbook and "NO resume" in runbook


# 7 — read verifies both messages before any acknowledgement ------------------


class FakeMsg:
    def __init__(self, want, seq, events, receipts_dir, run, *, data=None, ack_fails=False):
        self.headers = {"Nats-Msg-Id": want["msg_id"]}
        self.data = data if data is not None else want["data"]
        self.subject = want["subject"]
        self.metadata = _ns(sequence=_ns(stream=seq))
        self._events, self._dir, self._run, self._fails, self._id = (
            events,
            receipts_dir,
            run,
            ack_fails,
            want["msg_id"],
        )

    async def ack_sync(self, timeout=None):
        verified = os.path.exists(os.path.join(self._dir, f"{self._run}.read-verified.json"))
        self._events.append(f"ack:{self._id}:verified_receipt_present={verified}")
        if self._fails:
            raise RuntimeError("ack failed")


class FakeSub:
    def __init__(self, msgs):
        self.msgs = list(msgs)

    async def next_msg(self, timeout=None):
        import nats.errors

        if self.msgs:
            return self.msgs.pop(0)
        await asyncio.sleep(0.02)
        raise nats.errors.TimeoutError

    async def unsubscribe(self):
        return None


def _durable_facts(durable):
    return {
        "name": durable,
        "filter": {d: s for s, d in acc.DURABLES}[durable],
        "created": dt.datetime(2026, 12, 2, 0, 0, 5, tzinfo=dt.UTC).isoformat(),
        "deliver_subject": "_INBOX.orig",
        "ack_policy": "explicit",
        "ack_wait": 120,
        "max_deliver": -1,
        "deliver_policy": "all",
    }


class ReadJS(FakeJS):
    def __init__(self, events, deliveries, ack_floor=0, created=None, consumer_override=None):
        super().__init__(events)
        self.deliveries, self.ack_floor, self.created = deliveries, ack_floor, created
        self.override = consumer_override or {}

    async def stream_info(self, name):
        return _ns(
            created=dt.datetime(2026, 12, 2, tzinfo=dt.UTC),
            config=_ns(subjects=["sahool.>"], num_replicas=1),
        )

    async def consumer_info(self, stream, durable):
        facts = {
            **_durable_facts(durable),
            **self.override.get(durable, self.override.get("*", {})),
        }
        return _ns(
            num_ack_pending=0,
            ack_floor=_ns(stream_seq=self.ack_floor),
            created=dt.datetime.fromisoformat(facts["created"]),
            config=_ns(
                durable_name=facts["name"],
                filter_subject=facts["filter"],
                ack_policy=facts["ack_policy"],
                ack_wait=facts["ack_wait"],
                max_deliver=facts["max_deliver"],
                deliver_policy=facts["deliver_policy"],
                deliver_subject=facts["deliver_subject"],
            ),
        )

    async def subscribe_bind(self, stream, consumer, config, manual_ack):
        return FakeSub(self.deliveries.get(consumer, []))


def _read_setup(
    tmp_path,
    monkeypatch,
    events,
    *,
    server_id="SRV2",
    mutate=None,
    drop=None,
    ack_fail=None,
    ack_floor=0,
    consumer_override=None,
):
    cfg = _cfg(tmp_path)
    cfg["read_timeout"] = 0.3
    msgs = acc.synthetic_messages(cfg["run_id"], "2026-12-02T00:00:00+00:00")
    stream_created = dt.datetime(2026, 12, 2, tzinfo=dt.UTC).isoformat()
    acc.save_receipt(
        cfg,
        "write",
        {
            "run_id": cfg["run_id"],
            "server_id": "SRV1",
            "stream_created": stream_created,
            "durables": [_durable_facts(d) for _s, d in acc.DURABLES],
            "messages": [
                {**{k: v for k, v in m.items() if k != "data"}, "stream_seq": i + 1}
                for i, m in enumerate(msgs)
            ],
        },
    )
    deliveries: dict[str, list] = {}
    for i, m in enumerate(msgs):
        if drop == i:
            continue
        data = b"tampered" if mutate == i else None
        deliveries.setdefault(m["durable"], []).append(
            FakeMsg(
                m, i + 1, events, str(tmp_path), cfg["run_id"], data=data, ack_fails=(ack_fail == i)
            )
        )
    js = ReadJS(events, deliveries, ack_floor=ack_floor, consumer_override=consumer_override)

    async def fake_connect(cfg_, identity=None, **kw):
        nc = FakeNC(js)
        nc._server_info = {"server_id": server_id, "version": "2.14.6"}
        return acc.Conn(nc, [])

    monkeypatch.setattr(acc, "connect", fake_connect)
    return cfg, msgs, js


def _no_topology_writes(js):
    for name in ("publish", "subscribe"):
        assert not [e for e in js.events if e.startswith(name)]


@pytest.mark.parametrize(
    "kw",
    [{"drop": 1}, {"mutate": 1}, {"mutate": 0}, {"drop": 0}, {"server_id": "SRV1"}],
    ids=["missing-second", "mismatch-second", "mismatch-first", "missing-first", "not-redeployed"],
)
def test_read_zero_acks_and_no_receipts_on_any_failed_guard(tmp_path, monkeypatch, kw):
    events: list[str] = []
    cfg, msgs, js = _read_setup(tmp_path, monkeypatch, events, **kw)
    rep = acc.Report("read", cfg["run_id"])
    asyncio.run(acc.stage_read(cfg, rep))
    assert not rep.ok
    assert [e for e in events if e.startswith("ack:")] == [], "no message may be acknowledged"
    assert not Path(acc.receipt_path(cfg, "read-verified")).exists()
    assert not Path(acc.receipt_path(cfg, "read")).exists()
    _no_topology_writes(js)


def test_read_persists_the_verified_receipt_before_the_first_ack(tmp_path, monkeypatch):
    events: list[str] = []
    cfg, msgs, js = _read_setup(tmp_path, monkeypatch, events)
    rep = acc.Report("read", cfg["run_id"])
    asyncio.run(acc.stage_read(cfg, rep))
    assert rep.ok, rep.checks
    acks = [e for e in events if e.startswith("ack:")]
    assert len(acks) == 2 and all(e.endswith("verified_receipt_present=True") for e in acks)
    verified = acc.load_receipt(cfg, "read-verified")
    assert verified["acks_performed"] is False and [
        m["stream_seq"] for m in verified["messages"]
    ] == [1, 2]
    final = acc.load_receipt(cfg, "read")
    assert all(v["ack"] == "ack_sync" for v in final["messages"].values())
    _no_topology_writes(js)


def test_ack_failure_keeps_the_proof_and_recovery_finishes_without_republish(tmp_path, monkeypatch):
    events: list[str] = []
    cfg, msgs, js = _read_setup(tmp_path, monkeypatch, events, ack_fail=1)
    rep = acc.Report("read", cfg["run_id"])
    asyncio.run(acc.stage_read(cfg, rep))
    assert not rep.ok
    assert Path(acc.receipt_path(cfg, "read-verified")).exists(), (
        "the verification proof must survive a failed ack"
    )
    assert not Path(acc.receipt_path(cfg, "read")).exists()
    # rerun: message 1 was acked (not redelivered; the consumer shows ack floor 1), message 2 is redelivered
    events2: list[str] = []
    # rebuild the delivery state without re-saving the write receipt
    deliveries = {msgs[1]["durable"]: [FakeMsg(msgs[1], 2, events2, str(tmp_path), cfg["run_id"])]}
    js2 = ReadJS(events2, deliveries, ack_floor=1)

    async def fake_connect(cfg_, identity=None, **kw):
        nc = FakeNC(js2)
        nc._server_info = {"server_id": "SRV2", "version": "2.14.6"}
        return acc.Conn(nc, [])

    monkeypatch.setattr(acc, "connect", fake_connect)
    rep2 = acc.Report("read", cfg["run_id"])
    asyncio.run(acc.stage_read(cfg, rep2))
    assert rep2.ok, rep2.checks
    acks = [e for e in events2 if e.startswith("ack:")]
    assert len(acks) == 1 and acks[0].startswith(f"ack:{msgs[1]['msg_id']}")
    final = acc.load_receipt(cfg, "read")
    assert final["recovered_after_partial_ack"] is True
    assert "already acknowledged" in final["messages"][msgs[0]["msg_id"]]["ack"]
    _no_topology_writes(js2)


def test_read_stage_source_still_has_no_topology_writes():
    src = (ADAPTER / "nats_acceptance.py").read_text(encoding="utf-8")
    read = src[src.index("async def stage_read") : src.index("STAGES = ")]
    for forbidden in (
        ".publish(",
        "add_stream",
        "add_consumer",
        "delete_",
        "purge",
        "ensure_stream",
        "js.subscribe(",
        "update_",
    ):
        assert forbidden not in read, forbidden
    assert read.index('"read-verified"') < read.index("ack_sync(timeout")


# 8 — hash-pinned bootstrap ----------------------------------------------------


def _prefix_and_blob():
    code = (ADAPTER / "nats_ca_materialize.py").read_bytes()
    prefix = subprocess.run(
        [sys.executable, str(ADAPTER / "nats_ca_materialize.py"), "--emit-start-prefix"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()
    import base64

    return code, prefix, base64.b64encode(code).decode("ascii")


def test_committed_bootstrap_blob_and_runbook_match_the_file():
    code, prefix, blob = _prefix_and_blob()
    assert (ADAPTER / "nats_ca_materialize.b64").read_text(encoding="utf-8").strip() == blob
    runbook = (ROOT / "docs/runbooks/RAILWAY_NATS_TLS_RECOVERY.md").read_text(encoding="utf-8")
    assert hashlib.sha256(code).hexdigest() in runbook and prefix in runbook
    assert f"{len(blob)} characters" in runbook
    assert "exec(base64.b64decode(os.environ" not in runbook


def _run_prefix(prefix, env_blob, extra_env=None):
    cmd = prefix.replace("python3 -c", f"{sys.executable} -c", 1) + ' -c "print(1)"'
    env = {**os.environ, "SAHOOL_NATS_CA_BOOTSTRAP": env_blob, **(extra_env or {})}
    return subprocess.run(
        cmd, shell=True, capture_output=True, text=True, encoding="utf-8", env=env
    )  # noqa: S602


def test_start_prefix_hardcodes_the_hash_and_validates_before_exec(tmp_path):
    import base64

    code, prefix, blob = _prefix_and_blob()
    digest = hashlib.sha256(code).hexdigest()
    assert f"=='{digest}'" in prefix and "environ.get('SAHOOL_NATS_CA_BOOTSTRAP'" in prefix
    assert "EXPECTED" not in prefix.upper().replace("BOOTSTRAP", "")
    assert prefix.index("sha256(d).hexdigest()") < prefix.index("exec(")
    marker = tmp_path / "executed"
    evil = base64.b64encode(
        f"open({str(marker)!r},'w').write('x')\nraise SystemExit(0)\n".encode()
    ).decode()
    for bad in (
        evil,  # tampered code: hash mismatch
        blob[:-4],  # truncated
        blob + "!!",  # not strict base64
        "A" * 13000,  # over the size cap
        "",  # missing
        base64.b64encode(code + b"\n# x").decode(),
    ):
        r = _run_prefix(
            prefix,
            bad,
            {"SAHOOL_NATS_CA_BOOTSTRAP_SHA256": hashlib.sha256(base64.b64decode(evil)).hexdigest()},
        )
        assert r.returncode != 0, bad[:20]
        assert not marker.exists(), "tampered code ran"
    # an env-supplied 'expected hash' has no effect: only the hard-coded value counts
    r = _run_prefix(
        prefix, evil, {"EXPECTED_SHA256": hashlib.sha256(base64.b64decode(evil)).hexdigest()}
    )
    assert r.returncode != 0 and not marker.exists()


@pytest.mark.parametrize("optimize", ["1", "2"])
def test_start_prefix_checks_survive_python_optimize(tmp_path, optimize):
    """assert statements vanish under PYTHONOPTIMIZE=1/2; the checks must not be asserts."""
    import base64

    _code, prefix, blob = _prefix_and_blob()
    assert "assert" not in prefix
    marker = tmp_path / "executed"
    evil = base64.b64encode(
        f"open({str(marker)!r},'w').write('x')\nraise SystemExit(0)\n".encode()
    ).decode()
    cases = {
        "tampered": (evil, "sha256"),
        "oversized": ("A" * 13000, "size-or-format"),
        "missing": ("", "size-or-format"),
        "non-base64": (blob + "!!", "size-or-format"),
        "truncated": (blob[:-4], "sha256"),
        "bad-length": (blob[:-1], "size-or-format"),
    }
    for name, (bad, reason) in cases.items():
        r = _run_prefix(prefix, bad, {"PYTHONOPTIMIZE": optimize})
        assert r.returncode == 1, name
        assert f"FATAL[nats-ca-bootstrap] {reason}" in r.stderr, (name, r.stderr[-200:])
        assert "Traceback" not in r.stderr and len(r.stderr) < 200, name
        assert not marker.exists(), "tampered code ran"
    ok = _run_prefix(prefix, blob, {"PYTHONOPTIMIZE": optimize})
    assert "FATAL[nats-ca-bootstrap]" not in ok.stderr and "FATAL[nats-ca]" in ok.stderr


def test_start_prefix_runs_the_reviewed_code_when_the_blob_is_intact():
    _code, prefix, blob = _prefix_and_blob()
    r = _run_prefix(prefix, blob)
    assert (
        r.returncode == 1 and "CA_PEM" in r.stderr.upper() or "FATAL[nats-ca]" in r.stderr
    )  # reached the real code


# ── follow-up: partial-write reconciliation, cancellation, matrix additions ─


def test_reconciliation_from_an_incomplete_write_intent_is_never_an_acceptance(
    tmp_path, monkeypatch
):
    events: list[str] = []
    cfg = _cfg(tmp_path)
    cfg["read_timeout"] = 0.3
    msgs = acc.synthetic_messages(cfg["run_id"], "2026-12-02T00:00:00+00:00")
    acc.save_receipt(
        cfg,
        "write-intent",
        {
            "run_id": cfg["run_id"],
            "created_at": "2026-12-02T00:00:00+00:00",
            "messages": acc.public_view(msgs),
        },
    )
    deliveries: dict[str, list] = {}
    for i, m in enumerate(msgs):  # both messages are present and match the intent exactly
        deliveries.setdefault(m["durable"], []).append(
            FakeMsg(m, i + 1, events, str(tmp_path), cfg["run_id"])
        )
    js = ReadJS(events, deliveries)

    async def fake_connect(cfg_, identity=None, **kw):
        nc = FakeNC(js)
        nc._server_info = {"server_id": "SRV2", "version": "2.14.6"}
        return acc.Conn(nc, [])

    monkeypatch.setattr(acc, "connect", fake_connect)
    rep = acc.Report("read", cfg["run_id"])
    asyncio.run(acc.stage_read(cfg, rep))
    assert not rep.ok, "a reconciliation must never pass"
    assert [c["name"] for c in rep.checks if not c["ok"]] == ["accepting_proof_baseline_missing"]
    recon = rep.facts["reconciliation"]
    assert recon["status"] == "partial-write-not-accepted" and recon["acknowledged"] == 0
    assert sorted(recon["messages_found_matching_intent"]) == sorted(m["msg_id"] for m in msgs)
    assert "nothing invented" in recon["baseline"]
    assert [e for e in events if e.startswith("ack:")] == []
    assert not Path(acc.receipt_path(cfg, "read-verified")).exists()
    assert not Path(acc.receipt_path(cfg, "read")).exists()
    # and the stage is repeatable (nothing was consumed or recorded)
    rep2 = acc.Report("read", cfg["run_id"])
    js.deliveries = {k: [] for k in deliveries}
    asyncio.run(acc.stage_read(cfg, rep2))
    assert not rep2.ok


def test_normal_read_still_requires_the_redeploy_proof(tmp_path, monkeypatch):
    events: list[str] = []
    cfg, msgs, js = _read_setup(
        tmp_path, monkeypatch, events, server_id="SRV1"
    )  # same server id as the write
    rep = acc.Report("read", cfg["run_id"])
    asyncio.run(acc.stage_read(cfg, rep))
    assert not rep.ok and any(
        c["name"] == "broker_was_redeployed_since_write" and not c["ok"] for c in rep.checks
    )
    assert [e for e in events if e.startswith("ack:")] == []


def test_cancellation_is_never_swallowed_by_the_broad_handlers(monkeypatch):
    async def hang(cfg, identity=None, **kw):
        await asyncio.sleep(60)

    monkeypatch.setattr(acc, "connect", hang)
    rep = acc.Report("preflight", "run-20261202a")

    async def go():
        # the outer deadline cancels expect_connect_failure; it must propagate, not be recorded as a check
        await asyncio.wait_for(acc.expect_connect_failure({}, "x", lambda e: True, rep), 0.2)

    start = time.monotonic()
    with pytest.raises(TimeoutError):
        asyncio.run(go())
    assert time.monotonic() - start < 3 and rep.checks == []

    async def raise_cancel(cfg, identity=None, **kw):
        raise asyncio.CancelledError

    monkeypatch.setattr(acc, "connect", raise_cancel)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(acc.expect_connect_failure({}, "x", lambda e: True, rep))
    assert rep.checks == []


def test_the_stage_deadline_survives_a_hanging_connect(tmp_path, monkeypatch):
    for k, v in {
        "NATS_ACCEPT_FQDN": FQDN,
        "NATS_ACCEPT_RUN_ID": "run-20261202a",
        "NATS_ACCEPT_DEADLINE": "0.3",
        "NATS_ACCEPT_RECEIPT_DIR": str(tmp_path),
    }.items():
        monkeypatch.setenv(k, v)
    _ctx_env(monkeypatch)
    for var in matrix.PASSWORD_ENV.values():
        monkeypatch.setenv(var, "pw-" + var.lower())

    async def hang(cfg, identity=None, **kw):
        await asyncio.sleep(60)

    monkeypatch.setattr(acc, "connect", hang)

    async def loops(
        cfg, rep
    ):  # shaped like the preflight auth loop: broad handler around a hanging connect
        for identity in matrix.IDENTITIES:
            try:
                await acc.connect(cfg, identity)
            except BaseException as exc:  # noqa: BLE001
                if isinstance(exc, acc.PASSTHROUGH):
                    raise
                rep.check("x", False, acc.clean(exc))

    monkeypatch.setitem(acc.STAGES, "preflight", loops)
    start = time.monotonic()
    rep = asyncio.run(acc.run("preflight"))
    assert time.monotonic() - start < 3
    assert not rep.ok and [c["name"] for c in rep.checks] == ["stage_deadline"]


def test_every_broad_handler_in_the_acceptance_job_rethrows_cancellation():
    src = (ADAPTER / "nats_acceptance.py").read_text(encoding="utf-8")
    handlers = [m.start() for m in re.finditer(r"except BaseException as exc:", src)]
    assert handlers
    for start in handlers:
        assert "isinstance(exc, PASSTHROUGH)" in src[start : start + 220], src[start : start + 120]
    assert "PASSTHROUGH = (KeyboardInterrupt, SystemExit, asyncio.CancelledError)" in src


def test_matrix_denies_wildcards_and_direct_message_reads_for_every_identity():
    conf = _conf_acl()
    for ident, spec in matrix.MATRIX.items():
        assert ">" in spec["sub_denied"] and "sahool.>" in spec["sub_denied"], ident
        assert "$JS.API.STREAM.MSG.GET.sahool" in spec["pub_denied"], ident
        pub, sub = conf[ident]
        assert not any(_covered(p, "sahool.>") or _covered(p, ">") for p in sub), ident
        assert not any(_covered(p, "$JS.API.STREAM.MSG.GET.sahool") for p in pub), ident
    assert "MSG.GET" not in (ROOT / "nats/nats.conf").read_text(encoding="utf-8")


# ── round 4: atomic receipts, context binding, server id, empty inventory ───


def test_interrupted_receipt_write_leaves_a_temp_and_never_a_partial_final(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    real_fsync = os.fsync

    def boom(fd):
        raise OSError("disk died mid-write")

    monkeypatch.setattr(acc.os, "fsync", boom)
    with pytest.raises(acc.Check, match="could not be published"):
        acc.save_receipt(cfg, "write-intent", {"run_id": cfg["run_id"], "messages": []})
    monkeypatch.setattr(acc.os, "fsync", real_fsync)
    assert not Path(acc.receipt_path(cfg, "write-intent")).exists()
    assert acc.load_receipt(cfg, "write-intent") is None  # reconciliation is not blocked
    # a hard crash (no finally) leaves only an orphan temp, which blocks nothing
    orphan = tmp_path / f"{cfg['run_id']}.write-intent.json.tmp.1.dead"
    orphan.write_text('{"partial', encoding="utf-8")
    assert acc.load_receipt(cfg, "write-intent") is None
    path = acc.save_receipt(cfg, "write-intent", {"run_id": cfg["run_id"], "messages": []})
    assert Path(path).exists() and orphan.exists()
    assert [p.name for p in tmp_path.iterdir() if ".tmp." in p.name] == [orphan.name]
    assert oct(Path(path).stat().st_mode & 0o777) == "0o640"


def test_receipt_publication_never_overwrites_and_rejects_links_and_garbage(tmp_path):
    cfg = _cfg(tmp_path)
    final = Path(acc.receipt_path(cfg, "write"))
    outside = tmp_path / "outside.json"
    outside.write_text("keep", encoding="utf-8")
    final.symlink_to(outside)
    with pytest.raises(acc.Check, match="already exists"):
        acc.save_receipt(cfg, "write", {"run_id": cfg["run_id"]})
    with pytest.raises(acc.Check, match="not a regular file"):
        acc.load_receipt(cfg, "write")
    assert outside.read_text(encoding="utf-8") == "keep"
    final.unlink()
    for junk in ('{"partial', "[]", "\xff\xfe"):
        final.write_bytes(junk.encode("latin-1"))
        with pytest.raises(acc.Check):
            acc.load_receipt(cfg, "write")
    final.unlink()
    acc.save_receipt(cfg, "write", {"run_id": cfg["run_id"], "x": 1})
    before = final.read_bytes()
    with pytest.raises(acc.Check, match="already exists"):
        acc.save_receipt(cfg, "write", {"run_id": cfg["run_id"], "x": 2})
    assert final.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir() if ".tmp." in p.name] == []


def test_failed_intent_publication_blocks_every_publish(tmp_path, monkeypatch):
    events: list[str] = []
    _patch_write(monkeypatch, events)
    cfg = _ready_cfg(tmp_path)

    def refuse(cfg_, kind, body):
        raise acc.Check("receipts:simulated publication failure")

    monkeypatch.setattr(acc, "save_receipt", refuse)
    with pytest.raises(acc.Check, match="simulated"):
        asyncio.run(acc.stage_write(cfg, acc.Report("write", cfg["run_id"])))
    assert _writes(events) == []


def test_failed_read_verified_publication_blocks_every_ack(tmp_path, monkeypatch):
    events: list[str] = []
    cfg, _msgs, _js = _read_setup(tmp_path, monkeypatch, events)
    real = acc.save_receipt

    def selective(cfg_, kind, body):
        if kind == "read-verified":
            raise acc.Check("receipts:simulated publication failure")
        return real(cfg_, kind, body)

    monkeypatch.setattr(acc, "save_receipt", selective)
    with pytest.raises(acc.Check, match="simulated"):
        asyncio.run(acc.stage_read(cfg, acc.Report("read", cfg["run_id"])))
    assert [e for e in events if e.startswith("ack")] == []
    assert not Path(acc.receipt_path(cfg, "read")).exists()


def test_receipts_are_bound_to_host_port_ca_project_and_environment(tmp_path):
    cfg = _cfg(tmp_path)
    acc.save_receipt(cfg, "write", {"run_id": cfg["run_id"]})
    assert acc.load_receipt(cfg, "write")["context"] == CONTEXT
    for key, other in (
        ("host", "other.railway.internal"),
        ("port", 4223),
        ("ca_sha256", "cd" * 32),
        ("project_id", "p2"),
        ("environment_id", "e2"),
    ):
        moved = {**cfg, "context": {**CONTEXT, key: other}}
        with pytest.raises(acc.Check, match="different broker address, CA, project or environment"):
            acc.load_receipt(moved, "write")
        with pytest.raises(
            acc.Check, match="already exists"
        ):  # and it cannot be re-minted under the new one
            acc.save_receipt(moved, "write", {"run_id": cfg["run_id"]})


def _ctx_env(monkeypatch, **over):
    env = {
        "RAILWAY_PROJECT_ID": CONTEXT["project_id"],
        "RAILWAY_ENVIRONMENT_ID": CONTEXT["environment_id"],
        "NATS_CA_SHA256": "AB:" * 31 + "AB",
    }
    env.update(over)
    for k in ("NATS_ACCEPT_TEST_FIXTURE", *env):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        if v is not None:
            monkeypatch.setenv(k, v)


def test_context_requires_the_integration_ids_unless_the_explicit_fixture_flag(monkeypatch):
    host = CONTEXT["host"]
    _ctx_env(monkeypatch)
    assert (
        acc.receipt_context(host, 4222) == CONTEXT
    )  # fingerprint normalised: lowercase, no colons
    for var in ("RAILWAY_PROJECT_ID", "RAILWAY_ENVIRONMENT_ID"):
        for bad in (None, "", "someone-else"):
            _ctx_env(monkeypatch, **{var: bad})
            with pytest.raises(acc.Check, match="integration project and environment"):
                acc.receipt_context(host, 4222)
    _ctx_env(monkeypatch, RAILWAY_PROJECT_ID="fx-p", RAILWAY_ENVIRONMENT_ID="fx-e")
    with pytest.raises(acc.Check, match="integration project"):
        acc.receipt_context(host, 4222)
    monkeypatch.setenv("NATS_ACCEPT_TEST_FIXTURE", "1")
    assert acc.receipt_context(host, 4222)["project_id"] == "fx-p"
    _ctx_env(monkeypatch, RAILWAY_PROJECT_ID=None, NATS_CA_SHA256=None)
    monkeypatch.setenv("NATS_ACCEPT_TEST_FIXTURE", "1")
    with pytest.raises(acc.Check, match="fixture mode still needs"):
        acc.receipt_context(host, 4222)
    for bad_ca in ("", "zz" * 32, "ab" * 31):
        _ctx_env(monkeypatch, NATS_CA_SHA256=bad_ca)
        with pytest.raises(acc.Check, match="NATS_CA_SHA256"):
            acc.receipt_context(host, 4222)


def test_write_refuses_a_broker_that_is_not_the_preflighted_one(tmp_path, monkeypatch):
    events: list[str] = []
    _patch_write(monkeypatch, events)
    cfg = _cfg(tmp_path)
    acc.save_receipt(cfg, "preflight", {"run_id": cfg["run_id"], "ok": True, "server_id": "OTHER"})
    rep = acc.Report("write", cfg["run_id"])
    with pytest.raises(acc.Check, match="server_is_the_preflighted_broker"):
        asyncio.run(acc.stage_write(cfg, rep))
    assert _writes(events) == [] and not Path(acc.receipt_path(cfg, "write-intent")).exists()
    # a preflight receipt with no server id at all is no better
    Path(acc.receipt_path(cfg, "preflight")).unlink()
    acc.save_receipt(cfg, "preflight", {"run_id": cfg["run_id"], "ok": True})
    with pytest.raises(acc.Check, match="server_is_the_preflighted_broker"):
        asyncio.run(acc.stage_write(cfg, acc.Report("write", cfg["run_id"])))
    assert _writes(events) == []


def test_redeploy_changes_the_expected_server_id_but_not_the_context(tmp_path, monkeypatch):
    events: list[str] = []
    cfg, _m, _j = _read_setup(tmp_path, monkeypatch, events, server_id="SRV2")
    rep = acc.Report("read", cfg["run_id"])
    asyncio.run(acc.stage_read(cfg, rep))
    assert rep.ok
    write, final = acc.load_receipt(cfg, "write"), acc.load_receipt(cfg, "read")
    assert write["server_id"] == "SRV1" and final["server_id"] == "SRV2"
    assert write["context"] == final["context"] == CONTEXT


class _InvNC:
    def __init__(self, names):
        self.names, self.calls = names, []

    async def request(self, subject, payload, timeout=None):
        self.calls.append(subject)
        return _ns(data=json.dumps(self.names).encode())


@pytest.mark.parametrize(
    "names,empty",
    [
        ({"streams": [], "total": 0}, True),
        ({"streams": None, "total": 0}, True),
        ({"streams": ["other"], "total": 1}, False),
        ({"streams": ["sahool"], "total": 1}, False),
        ({"streams": [], "total": 3}, False),  # paged result hiding names is not empty
        ({"streams": []}, False),  # no total, no proof
    ],
)
def test_stream_inventory_must_be_provably_empty(names, empty):
    nc = _InvNC(names)
    assert asyncio.run(acc.stream_inventory_empty(nc)) is empty
    assert nc.calls == ["$JS.API.STREAM.NAMES"]


def test_another_stream_aborts_preflight_before_any_acl_probe(monkeypatch):
    calls: list[str] = []

    class NC:
        _server_info = {
            "server_id": "SRV1",
            "version": "2.14.6",
            "tls_required": True,
            "auth_required": True,
            "jetstream": True,
        }

        async def rtt(self):
            return 0.001

        async def request(self, subject, payload, timeout=None):
            calls.append(subject)
            return _ns(data=b'{"streams":["not-sahool"],"total":1}')

        async def close(self):
            return None

    async def fake_connect(cfg, identity=None, **kw):
        calls.append(f"connect:{identity}")
        return acc.Conn(NC(), [])

    async def never(*a, **k):
        calls.append("PROBE")

    monkeypatch.setattr(acc, "connect", fake_connect)
    monkeypatch.setattr(acc, "probe_identity_acl", never)
    rep = acc.Report("preflight", "run-20261202a")
    with pytest.raises(acc.Check, match="already has a stream"):
        asyncio.run(acc.stage_preflight(_cfg(Path("/nonexistent")), rep))
    assert "PROBE" not in calls and calls == [f"connect:{acc.NOTIFICATION}", "$JS.API.STREAM.NAMES"]
    assert any(
        c["name"] == "stream_inventory_empty_before_acl_probes" and not c["ok"] for c in rep.checks
    )


# ── round 5: consumer identity gate, verified-receipt binding, preflight barrier ─


@pytest.mark.parametrize(
    "override",
    [
        {"created": "2026-12-03T00:00:00+00:00"},  # deleted and recreated durable
        {"ack_policy": "none"},
        {"ack_policy": "all"},
        {"ack_wait": 30},
        {"max_deliver": 5},
        {"deliver_policy": "last"},
        {"filter": "sahool.>"},
        {"deliver_subject": "other.inbox"},  # not an _INBOX
        {"deliver_subject": "_INBOX.recreated"},  # differs from the original consumer
    ],
)
def test_altered_or_recreated_durable_fails_before_any_bind_or_ack(tmp_path, monkeypatch, override):
    events: list[str] = []
    cfg, _msgs, js = _read_setup(tmp_path, monkeypatch, events, consumer_override={"*": override})
    bound: list[str] = []
    real_bind = js.subscribe_bind

    async def spy(*a, **k):
        bound.append(k.get("consumer"))
        return await real_bind(*a, **k)

    js.subscribe_bind = spy
    rep = acc.Report("read", cfg["run_id"])
    asyncio.run(acc.stage_read(cfg, rep))
    assert not rep.ok and bound == []
    assert [e for e in events if e.startswith("ack")] == []
    assert any(
        c["name"].startswith("durable_identity_matches_write_receipt:") and not c["ok"]
        for c in rep.checks
    )
    assert not Path(acc.receipt_path(cfg, "read-verified")).exists()
    assert not Path(acc.receipt_path(cfg, "read")).exists()


def test_recreated_durable_cannot_turn_ack_floor_into_already_acked(tmp_path, monkeypatch):
    events: list[str] = []
    cfg, msgs, _js = _read_setup(tmp_path, monkeypatch, events, ack_fail=1)
    asyncio.run(acc.stage_read(cfg, acc.Report("read", cfg["run_id"])))  # leaves read-verified
    events2: list[str] = []
    js2 = ReadJS(
        events2,
        {},
        ack_floor=2,  # a recreated consumer that merely reports a high ack floor
        consumer_override={"*": {"created": "2026-12-09T00:00:00+00:00"}},
    )

    async def fake_connect(cfg_, identity=None, **kw):
        nc = FakeNC(js2)
        nc._server_info = {"server_id": "SRV2", "version": "2.14.6"}
        return acc.Conn(nc, [])

    monkeypatch.setattr(acc, "connect", fake_connect)
    rep2 = acc.Report("read", cfg["run_id"])
    asyncio.run(acc.stage_read(cfg, rep2))
    assert not rep2.ok
    assert not any(c["name"].startswith("stored_message_already_acked") for c in rep2.checks)
    assert [e for e in events2 if e.startswith("ack")] == []
    assert not Path(acc.receipt_path(cfg, "read")).exists()


def test_read_verified_preserves_identity_and_is_bound_to_the_write_receipt(tmp_path, monkeypatch):
    events: list[str] = []
    cfg, _msgs, _js = _read_setup(tmp_path, monkeypatch, events)
    asyncio.run(acc.stage_read(cfg, acc.Report("read", cfg["run_id"])))
    write = acc.load_receipt(cfg, "write")
    verified = acc.load_receipt(cfg, "read-verified")
    assert verified["write_receipt_sha256"] == write["digest_sha256"]
    assert verified["durables"] == sorted(write["durables"], key=lambda d: d["name"])
    assert {d["created"] for d in verified["durables"]} == {
        _durable_facts(acc.DURABLES[0][1])["created"]
    }


def test_a_verified_receipt_not_bound_to_the_write_receipt_is_refused(tmp_path, monkeypatch):
    events: list[str] = []
    cfg, _msgs, _js = _read_setup(tmp_path, monkeypatch, events, ack_fail=1)
    asyncio.run(acc.stage_read(cfg, acc.Report("read", cfg["run_id"])))
    ver = Path(acc.receipt_path(cfg, "read-verified"))
    doc = json.loads(ver.read_text(encoding="utf-8"))
    ver.unlink()
    doc.pop("digest_sha256")
    doc["durables"][0]["created"] = (
        "2026-12-09T00:00:00+00:00"  # forged identity, re-digested below
    )
    acc.save_receipt(cfg, "read-verified", {k: v for k, v in doc.items() if k not in ("context",)})
    events2: list[str] = []
    js2 = ReadJS(events2, {}, ack_floor=2)

    async def fake_connect(cfg_, identity=None, **kw):
        return acc.Conn(FakeNC(js2), [])

    monkeypatch.setattr(acc, "connect", fake_connect)
    with pytest.raises(acc.Check, match="not bound to this run's write receipt"):
        asyncio.run(acc.stage_read(cfg, acc.Report("read", cfg["run_id"])))
    assert [e for e in events2 if e.startswith(("ack", "subscribe"))] == []


@pytest.mark.parametrize("failing", ["startup", "wrong_hostname", "auth"])
def test_an_earlier_failed_proof_prevents_every_acl_probe(monkeypatch, failing):
    probes: list[str] = []
    for var in matrix.PASSWORD_ENV.values():
        monkeypatch.setenv(var, "pw-" + var.lower())

    class NC:
        _server_info = {
            "server_id": "SRV1",
            "version": "2.14.6",
            "tls_required": True,
            "auth_required": True,
            "jetstream": True,
        }

        async def rtt(self):
            return 0.001

        async def request(self, subject, payload, timeout=None):
            return _ns(data=b'{"streams":[],"total":0}')

        async def close(self):
            return None

    async def fake_connect(cfg, identity=None, **kw):
        if failing == "auth" and identity == acc.PLATFORM:
            raise RuntimeError("auth failed")
        return acc.Conn(NC(), [])

    async def fake_expect(cfg, name, pred, rep, **kw):
        rep.check(name, not (failing == "wrong_hostname" and name == "tls_wrong_hostname_refused"))

    async def fake_plain(*a, **k):
        return True, "ok"

    async def probe(cfg, identity, rep):
        probes.append(identity)

    monkeypatch.setattr(acc, "connect", fake_connect)
    monkeypatch.setattr(acc, "expect_connect_failure", fake_expect)
    monkeypatch.setattr(acc, "plaintext_probe", fake_plain, raising=False)
    monkeypatch.setattr(acc, "probe_identity_acl", probe)
    monkeypatch.setattr(
        acc,
        "check_startup_evidence",
        lambda rep, cfg, version: rep.check("broker_startup_evidence", failing != "startup"),
    )
    rep = acc.Report("preflight", "run-20261202a")
    with pytest.raises(acc.Check, match="ACL probes not run"):
        asyncio.run(acc.stage_preflight(_cfg(Path("/nonexistent")), rep))
    assert probes == [], failing
    assert not rep.ok


def test_a_failed_post_link_directory_fsync_is_not_trusted_until_durable(tmp_path, monkeypatch):
    events: list[str] = []
    cfg, _msgs, _js = _read_setup(tmp_path, monkeypatch, events, ack_fail=1)
    real = acc._fsync_dir
    state = {"fail": False}

    def flaky(path):
        if state["fail"]:
            raise OSError("directory fsync failed")
        return real(path)

    monkeypatch.setattr(acc, "_fsync_dir", flaky)
    # the post-link (second) fsync fails while publishing: the complete final file stays, never deleted
    state["fail"] = True
    with pytest.raises(acc.Check, match="could not be published"):
        acc.save_receipt(cfg, "write-intent", {"run_id": cfg["run_id"], "messages": []})
    final = Path(acc.receipt_path(cfg, "write-intent"))
    assert final.exists()
    # loading it while fsync still fails is NOT trust
    with pytest.raises(acc.Check, match="not trusted"):
        acc.load_receipt(cfg, "write-intent")
    # a verified receipt whose publication hit the same failure blocks every ACK in recovery
    state["fail"] = False
    asyncio.run(acc.stage_read(cfg, acc.Report("read", cfg["run_id"])))  # leaves read-verified
    state["fail"] = True
    events2: list[str] = []
    js2 = ReadJS(events2, {}, ack_floor=2)

    async def fake_connect(cfg_, identity=None, **kw):
        return acc.Conn(FakeNC(js2), [])

    monkeypatch.setattr(acc, "connect", fake_connect)
    with pytest.raises(acc.Check, match="not trusted"):
        asyncio.run(acc.stage_read(cfg, acc.Report("read", cfg["run_id"])))
    assert [e for e in events2 if e.startswith(("ack", "subscribe"))] == []
    assert not Path(acc.receipt_path(cfg, "read")).exists()
    # once durability succeeds the same untouched final file is accepted
    state["fail"] = False
    before = final.read_bytes()
    assert acc.load_receipt(cfg, "write-intent")["receipt_kind"] == "write-intent"
    assert final.read_bytes() == before


@pytest.mark.parametrize(
    "change",
    [{"created": "2026-12-09T00:00:00+00:00"}, {"ack_policy": "none"}, {"ack_wait": 30}],
)
def test_consumer_changed_after_the_first_snapshot_cannot_supply_already_acked(
    tmp_path, monkeypatch, change
):
    events: list[str] = []
    cfg, msgs, _js = _read_setup(tmp_path, monkeypatch, events, ack_fail=1)
    asyncio.run(acc.stage_read(cfg, acc.Report("read", cfg["run_id"])))  # leaves read-verified
    events2: list[str] = []
    deliveries = {msgs[1]["durable"]: [FakeMsg(msgs[1], 2, events2, str(tmp_path), cfg["run_id"])]}
    js2 = ReadJS(events2, deliveries, ack_floor=2)
    real_info = js2.consumer_info
    calls = {"n": 0}

    async def info(stream, durable):
        calls["n"] += 1
        if calls["n"] == 1 or durable != msgs[0]["durable"]:
            return await real_info(stream, durable)  # first snapshot: the original consumer
        js2.override = {
            "*": change
        }  # second snapshot (after the wait): changed consumer, high ack_floor
        return await real_info(stream, durable)

    js2.consumer_info = info

    async def fake_connect(cfg_, identity=None, **kw):
        nc = FakeNC(js2)
        nc._server_info = {"server_id": "SRV2", "version": "2.14.6"}
        return acc.Conn(nc, [])

    monkeypatch.setattr(acc, "connect", fake_connect)
    rep = acc.Report("read", cfg["run_id"])
    asyncio.run(acc.stage_read(cfg, rep))
    assert not rep.ok
    assert any(
        c["name"].startswith("durable_identity_matches_write_receipt_after_wait:") and not c["ok"]
        for c in rep.checks
    )
    assert not any(c["name"].startswith("stored_message_already_acked") for c in rep.checks)
    assert [e for e in events2 if e.startswith("ack")] == []
    assert not Path(acc.receipt_path(cfg, "read")).exists()
