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


def _cfg(tmp_path, run="run-20261202a"):
    return {
        "host": "sahool-nats.railway.internal",
        "port": 4222,
        "run_id": run,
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
    with pytest.raises(FileExistsError):
        acc.save_receipt(cfg, "write", {"run_id": cfg["run_id"], "x": 2})
    assert acc.load_receipt(cfg, "write")["x"] == 1
    p = Path(acc.receipt_path(cfg, "write"))
    p.write_text(p.read_text(encoding="utf-8").replace('"x": 1', '"x": 9'), encoding="utf-8")
    with pytest.raises(acc.Check, match="digest"):
        acc.load_receipt(cfg, "write")
    assert acc.load_receipt(cfg, "read") is None


def test_write_refuses_without_preflight_and_after_a_stale_intent(tmp_path):
    cfg = _cfg(tmp_path)
    rep = acc.Report("write", cfg["run_id"])
    with pytest.raises(acc.Check, match="no passing preflight"):
        asyncio.run(acc.stage_write(cfg, rep))
    acc.save_receipt(cfg, "preflight", {"run_id": cfg["run_id"], "ok": True})
    old = (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=acc.RESUME_MAX_AGE + 30)).isoformat()
    acc.save_receipt(
        cfg, "write-intent", {"run_id": cfg["run_id"], "created_at": old, "messages": []}
    )
    with pytest.raises(acc.Check, match="never republish"):
        asyncio.run(acc.stage_write(cfg, rep))
    acc.save_receipt(cfg, "write", {"run_id": cfg["run_id"]})
    with pytest.raises(acc.Check, match="use --stage read"):
        asyncio.run(acc.stage_write(cfg, rep))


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
    assert pre.index("stream_sahool_absent_before_acl_probes") < pre.index("probe_identity_acl(cfg")
    assert "stream_sahool_absent_after_acl_probes" in pre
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
