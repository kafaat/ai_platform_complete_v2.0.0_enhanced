#!/usr/bin/env python3
"""Client-side NATS CA materialization — standalone, stdlib + ``cryptography``.

Receives PUBLIC metadata only and runs a command with the broker CA added to OpenSSL's trust
search path (existing roots preserved):

    NATS_CA_PEM            the single public CA certificate (PEM)
    NATS_CA_SHA256         expected SHA-256 fingerprint of that certificate (hex, ':' optional)
    NATS_CA_SUBJECT_HASH   expected OpenSSL subject hash (8 hex; the ``<hash>.0`` trust-dir name)
    NATS_CA_SUBJECT        optional expected RFC 4514 subject
    NATS_CA_DIR            optional output dir (default: fresh mkdtemp 0700 under $TMPDIR or /tmp)

    python3 nats_ca_materialize.py -- <command> [args...]

Writes ``ca.pem`` + ``<hash>.0`` into the service-owned directory, sets
``SSL_CERT_DIR=<dir>:/etc/ssl/certs`` and ``exec``s the command. It refuses private keys, more than
one certificate, a non-CA certificate, an expired one, and any fingerprint/hash/subject mismatch.
It never relaxes verification (no bypass of any kind) and touches nothing about JWT or other TLS.

Bootstrap without changing a service image (the Vegetation Dockerfile does not copy this file):
``--emit-bootstrap-b64`` prints the base64 of this file (store it in a variable);
``--emit-start-prefix`` prints the start-command prefix that decodes it with STRICT base64, enforces a size
cap and compares its SHA-256 with a value HARD-CODED in the command itself (never read from the
environment) BEFORE any of it is executed. The prefix must be regenerated whenever this file changes; the
committed deploy/railway/nats/nats_ca_materialize.b64 and the runbook are checked against this file by tests.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import os
import re
import stat
import sys
import tempfile

ROOT_BUNDLE_DIR = "/etc/ssl/certs"
_DER_UTF8 = 0x0C


class CaRejected(Exception):
    """Raised with a stable code; messages never include certificate or key bytes."""


def _der_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(body)) + body


def openssl_subject_hash(name) -> str:
    """OpenSSL ``X509_NAME_hash`` (``openssl x509 -hash``): SHA-1 over the canonical name, LE 32 bits.

    Canonical form: each attribute value as UTF8String, ASCII upper-case folded to lower, runs of
    whitespace collapsed to one space and trimmed; one SET{SEQUENCE{OID, value}} per RDN, concatenated
    without an outer SEQUENCE. (Verified against the openssl CLI in the test-suite.)
    """
    out = b""
    for rdn in name.rdns:
        items = b""
        for attr in sorted(rdn, key=lambda a: a.oid.dotted_string):
            value = " ".join(str(attr.value).split())
            value = "".join(c.lower() if "A" <= c <= "Z" else c for c in value)
            oid = _der_oid(attr.oid.dotted_string)
            items += _tlv(0x30, oid + _tlv(_DER_UTF8, value.encode("utf-8")))
        out += _tlv(0x31, items)
    digest = hashlib.sha1(out).digest()  # noqa: S324 — OpenSSL trust-dir naming, not security
    return f"{int.from_bytes(digest[:4], 'little'):08x}"


def _der_oid(dotted: str) -> bytes:
    parts = [int(p) for p in dotted.split(".")]
    body = bytes([parts[0] * 40 + parts[1]])
    for p in parts[2:]:
        chunk = [p & 0x7F]
        p >>= 7
        while p:
            chunk.append(0x80 | (p & 0x7F))
            p >>= 7
        body += bytes(reversed(chunk))
    return _tlv(0x06, body)


def validate_ca(
    pem: str, expect_sha256: str, expect_hash: str, expect_subject: str | None = None
) -> dict[str, str]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization

    if "PRIVATE KEY" in pem:
        raise CaRejected("CA_PEM_CONTAINS_PRIVATE_KEY")
    if pem.count("-----BEGIN CERTIFICATE-----") != 1:
        raise CaRejected("CA_PEM_NOT_EXACTLY_ONE_CERTIFICATE")
    if re.search(r"-----BEGIN (?!CERTIFICATE-----)", pem):
        raise CaRejected("CA_PEM_UNEXPECTED_PEM_BLOCK")
    try:
        cert = x509.load_pem_x509_certificate(pem.encode("ascii"))
    except Exception as exc:  # noqa: BLE001
        raise CaRejected("CA_PEM_UNREADABLE") from exc
    try:
        bc = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    except x509.ExtensionNotFound as exc:
        raise CaRejected("CA_NOT_A_CA") from exc
    if not bc.ca:
        raise CaRejected("CA_NOT_A_CA")
    now = dt.datetime.now(dt.UTC)
    if not cert.not_valid_before_utc <= now <= cert.not_valid_after_utc:
        raise CaRejected("CA_OUTSIDE_VALIDITY")
    fp = cert.fingerprint(hashes.SHA256()).hex()
    want_fp = re.sub(r"[^0-9a-fA-F]", "", expect_sha256 or "").lower()
    if len(want_fp) != 64:
        raise CaRejected("CA_FINGERPRINT_EXPECTATION_INVALID")
    if fp != want_fp:
        raise CaRejected("CA_FINGERPRINT_MISMATCH")
    sh = openssl_subject_hash(cert.subject)
    if not re.fullmatch(r"[0-9a-f]{8}", (expect_hash or "").lower()) or sh != expect_hash.lower():
        raise CaRejected("CA_SUBJECT_HASH_MISMATCH")
    subject = cert.subject.rfc4514_string()
    if expect_subject and subject != expect_subject:
        raise CaRejected("CA_SUBJECT_MISMATCH")
    # normalised single-certificate PEM
    out_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    return {"sha256": fp, "subject_hash": sh, "subject": subject, "pem": out_pem}


def materialize(env: dict[str, str]) -> tuple[str, dict[str, str]]:
    pem = env.get("NATS_CA_PEM", "")
    if not pem:
        raise CaRejected("CA_PEM_MISSING")
    info = validate_ca(
        pem,
        env.get("NATS_CA_SHA256", ""),
        env.get("NATS_CA_SUBJECT_HASH", ""),
        env.get("NATS_CA_SUBJECT") or None,
    )
    target = env.get("NATS_CA_DIR") or ""
    if target:
        os.makedirs(target, mode=0o700, exist_ok=True)
        st = os.lstat(target)
        if stat.S_ISLNK(st.st_mode) or st.st_uid != os.geteuid():
            raise CaRejected("CA_DIR_NOT_OWNED_OR_SYMLINK")
        if os.listdir(target):
            raise CaRejected("CA_DIR_NOT_EMPTY")
    else:
        target = tempfile.mkdtemp(prefix="sahool-nats-ca-")
    os.chmod(target, 0o700)
    for name in ("ca.pem", f"{info['subject_hash']}.0"):
        fd = os.open(os.path.join(target, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "w") as fh:
            fh.write(info["pem"])
    os.chmod(target, 0o755)  # public material only
    return target, info


BOOTSTRAP_MAX_B64 = 12000


def start_prefix(code: bytes) -> str:
    """Start-command prefix: strict base64 + size cap + hard-coded SHA-256 checked before exec."""
    digest = hashlib.sha256(code).hexdigest()
    py = (
        "import base64,hashlib,os,re,sys;"
        "b=os.environ.get('SAHOOL_NATS_CA_BOOTSTRAP','');"
        f"(0<len(b)<={BOOTSTRAP_MAX_B64} and len(b)%4==0 and re.fullmatch('[A-Za-z0-9+/]+={{0,2}}',b))"
        " or sys.exit('FATAL[nats-ca-bootstrap] size-or-format');"
        "d=base64.b64decode(b,validate=True);"
        f"hashlib.sha256(d).hexdigest()=='{digest}' or sys.exit('FATAL[nats-ca-bootstrap] sha256');"
        "exec(compile(d,'nats_ca_materialize.py','exec'))"
    )
    return f'python3 -c "{py}" --'


def main(argv: list[str]) -> int:
    if argv[:1] == ["--emit-bootstrap-b64"]:
        with open(__file__, "rb") as fh:
            sys.stdout.write(base64.b64encode(fh.read()).decode("ascii") + "\n")
        return 0
    if argv[:1] == ["--emit-start-prefix"]:
        with open(__file__, "rb") as fh:
            sys.stdout.write(start_prefix(fh.read()) + "\n")
        return 0
    if "--" not in argv or argv.index("--") == len(argv) - 1:
        sys.stderr.write("usage: nats_ca_materialize.py -- <command> [args...]\n")
        return 2
    command = argv[argv.index("--") + 1 :]
    try:
        target, info = materialize(dict(os.environ))
    except CaRejected as exc:
        sys.stderr.write(f"FATAL[nats-ca] {exc}\n")
        return 1
    os.environ["SSL_CERT_DIR"] = f"{target}:{ROOT_BUNDLE_DIR}"
    sys.stderr.write(
        f'{{"event":"nats-ca-materialized","sha256":"{info["sha256"]}","subject_hash":"{info["subject_hash"]}"}}\n'
    )
    os.execvp(command[0], command)  # noqa: S606
    return 127  # pragma: no cover


if __name__ == "__main__":
    # When run through the exec(base64) bootstrap, __file__ is absent: argv carries the args.
    raise SystemExit(main(sys.argv[1:]))
