#!/usr/bin/env python3
"""Bounded manual acceptance for the Railway NATS broker. One stage per invocation.

    --stage preflight   BEFORE any stream exists: TLS, version, auth (9 ok + negatives), ACL matrix,
                        broker startup evidence. Refuses to run once stream ``sahool`` exists.
    --stage write       Stream plan/apply (notification identity, create-only), the two legacy
                        durables the source allowlists, two synthetic messages (+ dedup repeat), receipt.
                        FAIL-CLOSED: every failed check stops the stage before any later write. There is
                        NO resume: an existing write intent without a write receipt is refused (reconcile
                        with --stage read).
    --stage read        After a broker redeploy: no publish/create/update/delete/purge. Delivers and
                        VERIFIES both messages first (zero acks on any failure), persists an exclusive
                        read-verified receipt, and only then ACK_SYNCs the two messages (declared writes).

Environment (names only here; values come from Railway variable references, never printed):
  NATS_ACCEPT_FQDN (<broker>.railway.internal) · NATS_ACCEPT_RUN_ID · NATS_ACCEPT_RECEIPT_DIR
  NATS_*_PASSWORD (the nine) · NATS_BROKER_STARTUP_JSON (preflight) · SSL_CERT_DIR (set by
  nats_ca_materialize.py). Optional: NATS_ACCEPT_PORT, NATS_ACCEPT_READ_TIMEOUT, NATS_ACCEPT_DEADLINE.

Output: ONE sanitized JSON object on stdout; exit 0 only when every check passed.
Network: connects only to the broker FQDN. No other calls.
"""

from __future__ import annotations

import argparse
import asyncio
import base64  # noqa: F401  (kept for receipts of binary payloads)
import hashlib
import json
import os
import re
import secrets
import ssl
import stat
import sys
import time
from datetime import UTC, datetime
from typing import Any

from nats_acl_matrix import IDENTITIES, MATRIX, PASSWORD_ENV

STREAM = "sahool"
EXPECT_PROJECT_ID = "bc906195-22f7-4d49-85f5-3e9e61acafec"
EXPECT_ENVIRONMENT_ID = "52d69fd0-3e83-4256-acea-274904d5babc"
PINNED_IMAGE = (
    "nats:2-alpine@sha256:ad7a43eb7e3337c3c38ce5d784d1461791f95f730f252d2b25eee699752a0ca3"
)
NOTIFICATION = "sahool-notification-agent"
PLATFORM = "sahool-platform"
VEGETATION = "sahool-vegetation-analysis"
#: Only these two legacy durables are bootstrapped: they are the ones the two synthetic subjects
#: fall under. Names, filters and options are the notification agent's (shared/notification_consumers
#: SUBSCRIPTIONS; ack_wait=120, max_deliver=-1, manual ack). Filters never depend on RUN_ID.
DURABLES = (
    ("sahool.events.>", "notif_domain_events"),
    ("sahool.tenant.*.satellite.*.computed", "notif_satellite"),
)
ACK_WAIT = 120
DEDUP_WINDOW = 120
CONNECT_TIMEOUT = 5
#: never swallowed by a broad `except BaseException`: the stage deadline (wait_for) cancels via CancelledError.
PASSTHROUGH = (KeyboardInterrupt, SystemExit, asyncio.CancelledError)
RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{7,39}$")


class Check(Exception):
    """A failed acceptance condition with a stable code."""


class Report:
    def __init__(self, stage: str, run_id: str):
        self.stage, self.run_id = stage, run_id
        self.checks: list[dict[str, Any]] = []
        self.facts: dict[str, Any] = {}

    def check(self, name: str, ok: bool, detail: Any = None) -> bool:
        self.checks.append(
            {"name": name, "ok": bool(ok), **({"detail": detail} if detail is not None else {})}
        )
        return bool(ok)

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(c["ok"] for c in self.checks)

    def render(self) -> str:
        body = {
            "stage": self.stage,
            "run_id": self.run_id,
            "ok": self.ok,
            "facts": self.facts,
            "checks": self.checks,
        }
        return redact(json.dumps(body, sort_keys=True, ensure_ascii=False))


def now() -> str:
    return datetime.now(UTC).isoformat()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _secret_variants() -> list[str]:
    from urllib.parse import quote, quote_plus

    out: set[str] = set()
    for key in PASSWORD_ENV.values():
        value = os.environ.get(key)
        if value:
            out.update({value, quote(value, safe=""), quote_plus(value)})
    return sorted(out, key=len, reverse=True)


def redact(text: str) -> str:
    """Replace every configured password (plain and URI-encoded) in the FULL string."""
    for secret in _secret_variants():
        text = text.replace(secret, "[redacted]")
    return text


def clean(exc: BaseException) -> str:
    """Type + a short credential-free reason. Redaction runs on the whole string BEFORE truncation, so a
    password that straddles the cut can never leave a prefix behind."""
    text = " ".join(redact(str(exc)).split())[:160]
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def chain(exc: BaseException):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


# ── configuration ──────────────────────────────────────────────────────────


def config() -> dict[str, Any]:
    host = os.environ.get("NATS_ACCEPT_FQDN", "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.railway\.internal", host) or ".." in host:
        raise Check(
            "config:NATS_ACCEPT_FQDN must be <service>.railway.internal (the actual private FQDN)"
        )
    run_id = os.environ.get("NATS_ACCEPT_RUN_ID", "")
    if not RUN_ID_RE.fullmatch(run_id):
        raise Check("config:NATS_ACCEPT_RUN_ID must match [a-z0-9][a-z0-9-]{7,39}")
    missing = [v for v in PASSWORD_ENV.values() if not os.environ.get(v)]
    if missing:
        raise Check("config:missing password variables: " + ",".join(missing))
    port = int(os.environ.get("NATS_ACCEPT_PORT", "4222"))
    return {
        "host": host,
        "port": port,
        "context": receipt_context(host, port),
        "run_id": run_id,
        "receipts": os.environ.get("NATS_ACCEPT_RECEIPT_DIR", ""),
        "read_timeout": float(os.environ.get("NATS_ACCEPT_READ_TIMEOUT", "25")),
        "require_redeploy": os.environ.get("NATS_ACCEPT_REQUIRE_REDEPLOY", "1") == "1",
    }


def receipt_context(host: str, port: int) -> dict[str, Any]:
    """What a receipt is bound to: this broker address, this CA, this Railway project and environment.

    The ids come from the platform-provided RAILWAY_PROJECT_ID / RAILWAY_ENVIRONMENT_ID and must equal the
    integration environment. NATS_ACCEPT_TEST_FIXTURE=1 is the only override, for local fixtures; it never
    changes what is stored, so a fixture receipt can never be mistaken for a live one by its context alone."""
    fixture = os.environ.get("NATS_ACCEPT_TEST_FIXTURE") == "1"
    project = os.environ.get("RAILWAY_PROJECT_ID", "")
    environment = os.environ.get("RAILWAY_ENVIRONMENT_ID", "")
    if not fixture and (project, environment) != (EXPECT_PROJECT_ID, EXPECT_ENVIRONMENT_ID):
        raise Check(
            "config:RAILWAY_PROJECT_ID / RAILWAY_ENVIRONMENT_ID are not the integration project and environment "
            "this job is bound to"
        )
    if fixture and not (project and environment):
        raise Check(
            "config:test fixture mode still needs RAILWAY_PROJECT_ID and RAILWAY_ENVIRONMENT_ID"
        )
    ca = os.environ.get("NATS_CA_SHA256", "").replace(":", "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", ca):
        raise Check("config:NATS_CA_SHA256 must be the 64-hex SHA-256 of the CA certificate")
    return {
        "host": host,
        "port": port,
        "ca_sha256": ca,
        "project_id": project,
        "environment_id": environment,
    }


def password(identity: str) -> str:
    return os.environ[PASSWORD_ENV[identity]]


# ── connections ────────────────────────────────────────────────────────────


class Conn:
    def __init__(self, nc, errors):
        self.nc, self.errors = nc, errors


async def connect(
    cfg, identity=None, *, pw=None, tls=None, tls_hostname=None, scheme="tls", inbox=True
) -> Conn:
    import nats

    errors: list[str] = []

    async def error_cb(exc):
        errors.append(" ".join(str(exc).split()))

    kwargs: dict[str, Any] = dict(
        servers=[f"{scheme}://{cfg['host']}:{cfg['port']}"],
        connect_timeout=CONNECT_TIMEOUT,
        max_reconnect_attempts=0,
        allow_reconnect=False,
        error_cb=error_cb,
        name="railway-nats-acceptance",
    )
    if identity is not None:
        kwargs["user"] = identity
        kwargs["password"] = pw if pw is not None else password(identity)
        if inbox and identity != NOTIFICATION:
            kwargs["inbox_prefix"] = f"_INBOX_{identity}"
    if tls is not None:
        kwargs["tls"] = tls
    if tls_hostname:
        kwargs["tls_hostname"] = tls_hostname
    nc = await asyncio.wait_for(nats.connect(**kwargs), CONNECT_TIMEOUT + 3)
    return Conn(nc, errors)


async def expect_connect_failure(cfg, label, predicate, rep: Report, **kw):
    """The connect must fail with an error the predicate recognises — any other outcome is a FAIL."""
    try:
        conn = await connect(cfg, **kw)
    except BaseException as exc:  # noqa: BLE001
        if isinstance(exc, PASSTHROUGH):
            raise
        matched = any(predicate(e) for e in chain(exc))
        rep.check(label, matched, clean(exc) if not matched else {"error": clean(exc)})
        return
    await conn.nc.close()
    rep.check(label, False, "connection unexpectedly succeeded")


def classify_plaintext_exchange(info_line: bytes, data: bytes, closed: bool) -> tuple[bool, str]:
    """Judge a raw plaintext exchange with the broker. PASS only if the server advertised TLS and then
    explicitly refused the non-TLS CONNECT (or closed the connection without any protocol success).
    An authorization error, +OK or PONG means the server evaluated the (fake) credentials over plaintext
    — that is a FAIL, never a pass."""
    if not info_line.startswith(b"INFO "):
        return False, "server did not send INFO first"
    try:
        info = json.loads(info_line[5:].decode("utf-8", "replace"))
    except ValueError:
        return False, "INFO is not JSON"
    if not info.get("tls_required"):
        return False, "server INFO does not require TLS"
    low = data.lower()
    if b"authorization violation" in low or b"authentication" in low:
        return False, "server evaluated credentials over plaintext"
    if b"+ok" in low or b"pong" in low:
        return False, "server accepted a plaintext session"
    if b"tls required" in low or b"secure connection" in low:
        return True, "explicit TLS-required rejection"
    if closed and not data:
        return True, "server closed the plaintext connection with no protocol response"
    return False, "unrecognised plaintext response"


async def plaintext_probe(cfg) -> tuple[bool, str]:
    """Bounded raw TCP probe (no TLS, no nats-py auto-upgrade): read INFO, send a fake CONNECT + PING."""
    fake_user, fake_pass = "FAKE-" + secrets.token_hex(6), "FAKE-" + secrets.token_hex(12)
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(cfg["host"], cfg["port"]), CONNECT_TIMEOUT
    )
    try:
        info_line = await asyncio.wait_for(reader.readline(), CONNECT_TIMEOUT)
        connect_line = json.dumps(
            {
                "verbose": False,
                "pedantic": False,
                "tls_required": False,
                "user": fake_user,
                "pass": fake_pass,
                "lang": "probe",
                "version": "0",
                "protocol": 1,
            }
        )
        writer.write(f"CONNECT {connect_line}\r\nPING\r\n".encode())
        await writer.drain()
        data, closed = b"", False
        end = time.monotonic() + 3.0
        while time.monotonic() < end and len(data) < 4096:
            try:
                chunk = await asyncio.wait_for(reader.read(1024), max(0.05, end - time.monotonic()))
            except TimeoutError:
                break
            if not chunk:
                closed = True
                break
            data += chunk
        ok, reason = classify_plaintext_exchange(info_line.strip(), data, closed)
        return ok, reason
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:  # noqa: BLE001, S110
            pass


def is_auth_error(e: BaseException) -> bool:
    import nats.errors

    return (
        isinstance(e, nats.errors.AuthorizationError) or "authorization violation" in str(e).lower()
    )


def is_cert_error(e: BaseException) -> bool:
    return isinstance(e, ssl.SSLCertVerificationError)


def untrusted_context() -> ssl.SSLContext:
    """Verifying client that trusts ONLY the system roots (not the broker CA) — must be refused."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(capath="/etc/ssl/certs")
    return ctx


# ── receipts ───────────────────────────────────────────────────────────────


def _canonical(body: dict) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def receipt_path(cfg, kind: str) -> str:
    return os.path.join(cfg["receipts"], f"{cfg['run_id']}.{kind}.json")


def _fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save_receipt(cfg, kind: str, body: dict) -> str:
    """Durable, atomic, exclusive publication. The JSON is fully written and fsynced to a private temp file in
    the same directory, then hard-linked to the final name (link never overwrites), then the directory is
    fsynced. A crash can leave an orphan temp file, never a partial or replaced final receipt."""
    if not cfg["receipts"] or not os.path.isdir(cfg["receipts"]):
        raise Check("receipts:NATS_ACCEPT_RECEIPT_DIR must be a mounted writable directory")
    doc = {**body, "receipt_kind": kind, "receipt_version": 2, "context": cfg["context"]}
    doc["digest_sha256"] = sha256_hex(_canonical(doc))
    path = receipt_path(cfg, kind)
    tmp = f"{path}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    created = False
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
        created = True
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(doc, indent=2, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(
                tmp, path
            )  # atomic, fails if the final name exists in ANY form (never overwrites)
        except FileExistsError:
            raise Check(f"receipts:{kind} receipt already exists — never overwritten") from None
        _fsync_dir(cfg["receipts"])
    except OSError as exc:
        raise Check(
            f"receipts:{kind} receipt could not be published ({type(exc).__name__})"
        ) from None
    finally:
        if created:
            try:
                os.unlink(tmp)  # only our own temp
            except OSError:
                pass
    return path


def load_receipt(cfg, kind: str) -> dict | None:
    path = receipt_path(cfg, kind)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):  # symlink, directory, fifo ...
        raise Check(f"receipts:{kind} receipt is not a regular file — refusing to trust it")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        raise Check(f"receipts:{kind} receipt is unreadable or not valid JSON") from None
    if not isinstance(doc, dict):
        raise Check(f"receipts:{kind} receipt is not a JSON object")
    claimed = doc.pop("digest_sha256", None)
    if claimed != sha256_hex(_canonical(doc)) or doc.get("run_id") != cfg["run_id"]:
        raise Check(f"receipts:{kind} receipt digest or run_id invalid — refusing to trust it")
    if doc.get("context") != cfg["context"]:
        raise Check(
            f"receipts:{kind} receipt was made for a different broker address, CA, project or environment"
        )
    # A final receipt may exist from a publication whose directory fsync failed. It is trusted evidence only
    # once the directory entry is durable, so make it so here; failure stops every downstream write and ACK.
    try:
        _fsync_dir(cfg["receipts"])
    except OSError:
        raise Check(
            f"receipts:{kind} receipt exists but its directory entry could not be made durable — not trusted"
        ) from None
    doc["digest_sha256"] = claimed
    return doc


# ── synthetic payloads (deterministic from run id + intent time) ────────────


def synthetic_messages(run_id: str, created_at: str) -> list[dict[str, Any]]:
    def body(identity: str, index: int, subject: str) -> bytes:
        return _canonical(
            {
                "event_type": "synthetic.nats_acceptance",
                "tenant_id": "synthetic-recovery-acceptance",
                "synthetic": True,
                "no_actuation": True,
                "no_real_data": True,
                "run_id": run_id,
                "index": index,
                "published_as": identity,
                "subject": subject,
                "created_at": created_at,
                "note": "Railway NATS recovery acceptance probe; ignore. Not a domain event.",
            }
        )

    plat_subject = f"sahool.events.synthetic.nats_acceptance.{run_id}"
    veg_subject = f"sahool.tenant.synthetic-recovery.satellite.{run_id}.computed"
    out = []
    for identity, index, subject, durable in (
        (PLATFORM, 1, plat_subject, "notif_domain_events"),
        (VEGETATION, 2, veg_subject, "notif_satellite"),
    ):
        data = body(identity, index, subject)
        out.append(
            {
                "identity": identity,
                "subject": subject,
                "msg_id": f"synthetic-{run_id}-{index}",
                "durable": durable,
                "data": data,
                "sha256": sha256_hex(data),
                "size": len(data),
            }
        )
    return out


def public_view(msgs):
    return [{k: v for k, v in m.items() if k != "data"} for m in msgs]


# ── stage: preflight ───────────────────────────────────────────────────────


async def probe_identity_acl(cfg, identity: str, rep: Report):
    spec = MATRIX[identity]
    run = cfg["run_id"]
    conn = await connect(cfg, identity)
    nc, errors = conn.nc, conn.errors
    results = {"pub_allowed": 0, "pub_denied": 0, "sub_allowed": 0, "sub_denied": 0}
    try:
        for action in ("pub_allowed", "pub_denied", "sub_allowed", "sub_denied"):
            for template in spec[action]:
                subject = template.replace("{R}", run)
                before = len(errors)
                if action.startswith("pub"):
                    await nc.publish(subject, b"acl-probe")
                    await nc.flush(CONNECT_TIMEOUT)
                else:
                    sub = await nc.subscribe(subject)
                    await nc.flush(CONNECT_TIMEOUT)
                await asyncio.sleep(0.15)  # the -ERR precedes the PONG; let the error callback run
                await nc.flush(CONNECT_TIMEOUT)
                await asyncio.sleep(0.05)
                new = errors[before:]
                kind = "publish" if action.startswith("pub") else "subscription"
                violation = [
                    e
                    for e in new
                    if "permissions violation" in e.lower()
                    and f'"{subject.lower()}"' in e.lower()
                    and kind in e.lower()
                ]
                other = [e for e in new if e not in violation]
                if not action.startswith("pub"):
                    await sub.unsubscribe()
                allowed = action.endswith("allowed")
                ok = (not violation and not other) if allowed else bool(violation)
                if ok:
                    results[action] += 1
                else:
                    rep.check(
                        f"acl:{identity}:{action}:{subject}",
                        False,
                        {"violation_events": violation, "unexpected_errors": other}
                        if (violation or other)
                        else "no PermissionsViolation event for a probe that must be denied (a timeout is not a denial)",
                    )
        total_ok = sum(results.values()) == sum(len(spec[a]) for a in results)
        rep.check(f"acl:{identity}", total_ok, results)
    finally:
        await nc.close()


async def stream_absent(nc) -> bool:
    resp = await nc.request("$JS.API.STREAM.NAMES", b"{}", timeout=CONNECT_TIMEOUT)
    data = json.loads(resp.data)
    if "error" in data:
        raise Check(f"jetstream:STREAM.NAMES error {data['error'].get('description', '')}")
    return STREAM not in (data.get("streams") or [])


async def stream_inventory_empty(nc) -> bool:
    """True only for a brand-new broker: no stream at all (ACL probe publishes could land in any stream)."""
    resp = await nc.request("$JS.API.STREAM.NAMES", b"{}", timeout=CONNECT_TIMEOUT)
    data = json.loads(resp.data)
    if "error" in data:
        raise Check(f"jetstream:STREAM.NAMES error {data['error'].get('description', '')}")
    return (data.get("streams") or []) == [] and data.get("total") == 0


def check_startup_evidence(rep: Report, cfg, version: str):
    raw = os.environ.get("NATS_BROKER_STARTUP_JSON", "")
    if not raw:
        rep.check(
            "broker_startup_evidence",
            False,
            "NATS_BROKER_STARTUP_JSON (the nats-broker-start log line) missing",
        )
        return
    try:
        ev = json.loads(raw)
    except ValueError:
        rep.check("broker_startup_evidence", False, "not valid JSON")
        return
    expected = {
        "event": "nats-broker-start",
        "uid": 10001,
        "gid": 10001,
        "image_pin": PINNED_IMAGE,
        "server_version": "v" + version.lstrip("v"),
        "private_fqdn": cfg["host"],
        "volume_owner": "10001:10001",
        "tls_key_mode": "600",
    }
    bad = {k: {"got": ev.get(k), "want": v} for k, v in expected.items() if ev.get(k) != v}
    rep.check(
        "broker_startup_evidence",
        not bad,
        bad or "uid/gid/image pin/version/FQDN/volume owner as expected",
    )


async def stage_preflight(cfg, rep: Report):
    import nats.errors  # noqa: F401

    # 1 — verified TLS on the real private FQDN, PONG, server facts
    notif = await connect(cfg, NOTIFICATION)
    nc = notif.nc
    try:
        rtt = await nc.rtt()
        info = nc._server_info  # noqa: SLF001 — public INFO fields only
        version = str(info.get("version"))
        rep.facts.update(
            server_version=version,
            server_id=info.get("server_id"),
            tls_required=info.get("tls_required"),
            auth_required=info.get("auth_required"),
            jetstream=info.get("jetstream"),
        )
        rep.check("tls_verified_connect_and_pong", rtt >= 0, {"rtt_s": round(rtt, 4)})
        rep.check(
            "server_requires_tls_and_auth",
            bool(info.get("tls_required") and info.get("auth_required")),
        )
        rep.check("jetstream_enabled", bool(info.get("jetstream")))
        rep.check("server_version_is_2_14_x_of_pinned_image", version.startswith("2.14."), version)
        empty = await stream_inventory_empty(nc)
        rep.check("stream_inventory_empty_before_acl_probes", empty)
        if not empty:
            raise Check(
                "preflight:the broker already has a stream — the ACL matrix must run on an empty JetStream, "
                "because a probe publish could be stored by any stream"
            )
    finally:
        await nc.close()
    check_startup_evidence(rep, cfg, version)

    # 2 — certificate failures
    await expect_connect_failure(
        cfg,
        "tls_untrusted_ca_refused",
        is_cert_error,
        rep,
        identity=NOTIFICATION,
        tls=untrusted_context(),
    )
    await expect_connect_failure(
        cfg,
        "tls_wrong_hostname_refused",
        is_cert_error,
        rep,
        identity=NOTIFICATION,
        tls=ssl.create_default_context(),
        tls_hostname="not-this-broker.railway.internal",
    )
    try:
        pt_ok, pt_reason = await plaintext_probe(cfg)
    except BaseException as exc:  # noqa: BLE001
        if isinstance(exc, PASSTHROUGH):
            raise
        pt_ok, pt_reason = False, clean(exc)
    rep.check("plaintext_refused_fake_credentials", pt_ok, pt_reason)

    # 3 — authentication
    for identity in IDENTITIES:
        try:
            c = await connect(cfg, identity)
            await c.nc.flush(CONNECT_TIMEOUT)
            await c.nc.close()
            rep.check(f"auth_ok:{identity}", True)
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, PASSTHROUGH):
                raise
            rep.check(f"auth_ok:{identity}", False, clean(exc))
    await expect_connect_failure(cfg, "auth_anonymous_refused", is_auth_error, rep)
    await expect_connect_failure(
        cfg,
        "auth_bad_password_refused",
        is_auth_error,
        rep,
        identity=VEGETATION,
        pw="FAKE-" + secrets.token_hex(12),
    )
    await expect_connect_failure(
        cfg,
        "auth_other_identity_password_refused",
        is_auth_error,
        rep,
        identity=PLATFORM,
        pw=password(VEGETATION),
    )

    # BARRIER: the ACL matrix publishes (probe PUBs). Any earlier failed TLS / hostname / plaintext / auth /
    # startup-evidence / inventory check stops the stage before the first probe.
    if not rep.ok:
        failed = [c["name"] for c in rep.checks if not c["ok"]]
        raise Check(
            f"preflight:earlier checks failed ({', '.join(failed)[:200]}) — ACL probes not run"
        )

    # 4 — ACL matrix (explicit PermissionsViolation per denied probe)
    for identity in IDENTITIES:
        try:
            await probe_identity_acl(cfg, identity, rep)
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, PASSTHROUGH):
                raise
            rep.check(f"acl:{identity}", False, clean(exc))

    # 5 — still no stream after the probes
    chk = await connect(cfg, NOTIFICATION)
    try:
        rep.check("stream_inventory_empty_after_acl_probes", await stream_inventory_empty(chk.nc))
    finally:
        await chk.nc.close()

    if rep.ok and cfg["receipts"]:
        path = save_receipt(
            cfg,
            "preflight",
            {
                "run_id": cfg["run_id"],
                "ok": True,
                "at": now(),
                "server_version": version,
                "server_id": rep.facts["server_id"],
                "checks": len(rep.checks),
            },
        )
        rep.facts["receipt"] = path


# ── stage: write ───────────────────────────────────────────────────────────


def require(rep: Report, name: str, ok: bool, detail: Any = None) -> None:
    """Record a check and FAIL CLOSED: a false result stops the stage before any later write."""
    if not rep.check(name, ok, detail):
        raise Check(f"write:{name} failed — stopped before any later write")


async def stage_write(cfg, rep: Report):
    from shared.nats_stream_contract import STREAM_SPEC, ensure_stream

    if load_receipt(cfg, "write"):
        raise Check(
            "write:a complete write receipt exists for this run — use --stage read, never republish"
        )
    if load_receipt(cfg, "write-intent"):
        # No resume, ever: a later network pass could outlive the 120 s dedup window and publish twice.
        raise Check(
            "write:a write intent exists without a write receipt — an earlier write stage was interrupted. "
            "There is no resume: reconcile read-only with --stage read, never republish"
        )
    pre = load_receipt(cfg, "preflight")
    if not pre or not pre.get("ok"):
        raise Check(
            "write:no passing preflight receipt for this run (the ACL matrix must precede any stream)"
        )

    notif = await connect(cfg, NOTIFICATION)
    nc, js = notif.nc, notif.nc.jetstream()
    try:
        version = nc.connected_server_version
        rep.facts["server_id"] = nc._server_info.get("server_id")  # noqa: SLF001
        rep.facts["server_version"] = str(nc._server_info.get("version"))  # noqa: SLF001
        require(
            rep,
            "server_version_is_2_14_x_of_pinned_image",
            (version.major, version.minor) == (2, 14),
            rep.facts["server_version"],
        )
        require(
            rep,
            "server_is_the_preflighted_broker",
            bool(pre.get("server_id")) and pre["server_id"] == rep.facts["server_id"],
            {"preflight": pre.get("server_id"), "now": rep.facts["server_id"]},
        )
        require(rep, "stream_sahool_absent_before_write", await stream_absent(nc))
        plan = await ensure_stream(js, apply=False)  # read-only plan
        exists_before = plan.get("exists")
        require(rep, "stream_plan_would_create", plan.get("action") == "would_create", plan)

        # Every prerequisite passed. The intent is on disk BEFORE the first write.
        created_at = now()
        save_receipt(
            cfg,
            "write-intent",
            {
                "run_id": cfg["run_id"],
                "created_at": created_at,
                "messages": public_view(synthetic_messages(cfg["run_id"], created_at)),
            },
        )
        msgs = synthetic_messages(cfg["run_id"], created_at)

        applied = await ensure_stream(js, apply=True)  # create-only canonical contract
        require(
            rep,
            "stream_apply_created",
            applied.get("action") == "created" and not applied.get("drift"),
            applied,
        )
        again = await ensure_stream(js, apply=True)
        require(
            rep,
            "stream_second_apply_none_no_drift",
            again.get("action") == "none" and again.get("drift") == [],
            again,
        )
        info = await js.stream_info(STREAM)
        require(
            rep,
            "stream_matches_contract",
            list(info.config.subjects) == STREAM_SPEC["subjects"] and info.config.num_replicas == 1,
            {"subjects": list(info.config.subjects)},
        )
        stream_created = info.created.isoformat()

        # legacy durables, exactly as the notification agent creates them; unsubscribe leaves them in place
        from nats.js.api import ConsumerConfig

        durable_info = []
        for subject, durable in DURABLES:
            sub = await js.subscribe(
                subject,
                durable=durable,
                manual_ack=True,
                config=ConsumerConfig(ack_wait=ACK_WAIT, max_deliver=-1),
            )
            await sub.unsubscribe()
            ci = await js.consumer_info(STREAM, durable)
            cfgc = ci.config
            facts = durable_facts(ci)
            good = durable_contract_ok(facts, subject, durable)
            require(rep, f"durable_matches_source:{durable}", good, {"filter": cfgc.filter_subject})
            durable_info.append(facts)
    finally:
        await nc.close()

    # Publish only after every check above passed. PubAck mandatory; an immediate same-id repeat must
    # dedupe. Each publish has a bounded timeout and the whole stage a deadline far below the 120 s window
    # is NOT relied on: nothing is ever retried or resumed, so a late second publish cannot happen.
    published = []
    for m in msgs:
        conn = await connect(cfg, m["identity"])
        try:
            pjs = conn.nc.jetstream()
            ack = await pjs.publish(
                m["subject"],
                m["data"],
                headers={"Nats-Msg-Id": m["msg_id"]},
                timeout=CONNECT_TIMEOUT,
            )
            require(
                rep,
                f"puback:{m['identity']}",
                ack.stream == STREAM and ack.seq > 0 and not ack.duplicate,
                {"seq": ack.seq, "duplicate": bool(ack.duplicate)},
            )
            dup = await pjs.publish(
                m["subject"],
                m["data"],
                headers={"Nats-Msg-Id": m["msg_id"]},
                timeout=CONNECT_TIMEOUT,
            )
            require(
                rep,
                f"dedup_within_window:{m['identity']}",
                bool(dup.duplicate) and dup.seq == ack.seq,
                {"seq": dup.seq, "duplicate": bool(dup.duplicate)},
            )
            published.append(
                {
                    **{k: v for k, v in m.items() if k != "data"},
                    "stream_seq": ack.seq,
                    "first_ack_duplicate": bool(ack.duplicate),
                }
            )
        finally:
            await conn.nc.close()

    if rep.ok:
        receipt = {
            "run_id": cfg["run_id"],
            "at": now(),
            "intent_created_at": created_at,
            "server_version": rep.facts["server_version"],
            "server_id": rep.facts["server_id"],
            "stream": STREAM,
            "stream_created": stream_created,
            "stream_existed_before_write_stage": bool(exists_before),
            "durables": durable_info,
            "messages": published,
            "declared_writes": "stream create (create-only), durables notif_domain_events+notif_satellite, 2 synthetic messages",
        }
        rep.facts["receipt"] = save_receipt(cfg, "write", receipt)


# ── stage: read ────────────────────────────────────────────────────────────
# Topology is never written (no publish/create/update/delete/purge). The ONLY writes are the two ACK_SYNCs,
# declared as such, and they happen strictly after both messages are verified AND the exclusive
# "read-verified" receipt is on disk.


def _enum(value) -> str:
    return str(getattr(value, "value", value))


def durable_facts(ci) -> dict[str, Any]:
    """Identity and ACK contract of a consumer, as recorded in the write receipt and re-read before binding."""
    cfgc = ci.config
    return {
        "name": cfgc.durable_name,
        "filter": cfgc.filter_subject,
        "created": ci.created.isoformat(),
        "deliver_subject": cfgc.deliver_subject,
        "ack_policy": _enum(cfgc.ack_policy),
        "ack_wait": int(cfgc.ack_wait),
        "max_deliver": cfgc.max_deliver,
        "deliver_policy": _enum(cfgc.deliver_policy),
    }


def durable_contract_ok(facts: dict[str, Any], subject: str, durable: str) -> bool:
    """The full source contract (notification agent: explicit ack, ack_wait 120, max_deliver -1, deliver all)."""
    ds = facts.get("deliver_subject")
    return (
        facts.get("name") == durable
        and facts.get("filter") == subject
        and facts.get("ack_policy") == "explicit"
        and facts.get("ack_wait") == ACK_WAIT
        and facts.get("max_deliver") == -1
        and facts.get("deliver_policy") == "all"
        and isinstance(ds, str)
        and ds.startswith("_INBOX.")
    )


def durable_identity_ok(
    facts: dict[str, Any], durable: str, expected: dict[str, Any] | None
) -> tuple[bool, dict]:
    """Source contract always; and, when a trusted receipt recorded the original consumer, the SAME consumer
    (name, creation time, filter, deliver subject and ACK contract), so a recreated or altered durable fails."""
    subject = dict((d, s) for s, d in DURABLES).get(durable)
    ok = subject is not None and durable_contract_ok(facts, subject, durable)
    detail: dict[str, Any] = {"contract": ok}
    if expected is not None:
        same = {k: facts.get(k) == expected.get(k) for k in _IDENTITY_KEYS}
        detail["same_as_write_receipt"] = same
        ok = ok and all(same.values())
    return ok, detail


_IDENTITY_KEYS = (
    "name",
    "filter",
    "created",
    "deliver_subject",
    "ack_policy",
    "ack_wait",
    "max_deliver",
    "deliver_policy",
)


def message_matches(want: dict, data: bytes, subject: str, seq: int) -> bool:
    return (
        sha256_hex(data) == want["sha256"]
        and subject == want["subject"]
        and len(data) == want["size"]
        and (want.get("stream_seq") is None or seq == want["stream_seq"])
    )


def receipt_durables(expected: dict[str, dict] | None) -> list[dict]:
    return [expected[name] for name in sorted(expected or {})]


async def stage_read(cfg, rep: Report):
    import nats.errors
    from nats.js.errors import NotFoundError

    if load_receipt(cfg, "read"):
        raise Check(
            "read:a final read receipt already exists for this run (both messages are acked)"
        )
    verified_receipt = load_receipt(cfg, "read-verified")
    recovery = verified_receipt is not None  # verified earlier; an ACK step did not finish
    reconciled = False
    expected_durables: dict[str, dict] | None = None  # trusted original consumer identity, by name
    write_digest: str | None = None
    if recovery:
        # The verified receipt must be bound to the write receipt that recorded the original consumers.
        written = load_receipt(cfg, "write")
        if (
            written is None
            or verified_receipt.get("write_receipt_sha256") != written["digest_sha256"]
            or verified_receipt.get("durables")
            != receipt_durables({d["name"]: d for d in written.get("durables") or []})
        ):
            raise Check(
                "read:the read-verified receipt is not bound to this run's write receipt (digest or consumer "
                "identity differs) — refusing to acknowledge or accept anything"
            )
        write_digest = written["digest_sha256"]
        expected_durables = {d["name"]: d for d in written["durables"]}
        receipt = {
            "messages": verified_receipt["messages"],
            "stream_created": verified_receipt.get("stream_created"),
            "server_id": None,
        }
    else:
        receipt = load_receipt(cfg, "write")
        if receipt is not None:
            write_digest = receipt["digest_sha256"]
            expected_durables = {d["name"]: d for d in receipt.get("durables") or []}
        if receipt is None:
            intent = load_receipt(cfg, "write-intent")
            if not intent:
                raise Check("read:neither a write receipt nor a write intent exists for this run")
            # Interrupted write: reconcile READ-ONLY. Sequences are learned from the stream, never republished.
            reconciled = True
            receipt = {
                "messages": [{**m, "stream_seq": None} for m in intent["messages"]],
                "stream_created": None,
                "server_id": None,
            }
    wanted = {m["msg_id"]: m for m in receipt["messages"]}
    verified: dict[str, dict] = {}  # mid -> {"msg": message or None, "seq", "evidence"}
    subs = []
    notif = await connect(cfg, NOTIFICATION)
    nc, js = notif.nc, notif.nc.jetstream()
    try:
        rep.facts["server_id"] = nc._server_info.get("server_id")  # noqa: SLF001
        rep.facts["server_version"] = str(nc._server_info.get("version"))  # noqa: SLF001
        if cfg["require_redeploy"] and not recovery and receipt.get("server_id"):
            rep.check(
                "broker_was_redeployed_since_write",
                receipt["server_id"] != rep.facts["server_id"],
                {"before": receipt["server_id"], "now": rep.facts["server_id"]},
            )
        try:
            info = await js.stream_info(STREAM)
        except NotFoundError:
            rep.check("stream_survived", False, "stream sahool is gone")
            return
        stream_created = info.created.isoformat()
        if receipt.get("stream_created"):
            rep.check(
                "stream_created_timestamp_unchanged",
                stream_created == receipt["stream_created"],
            )
        else:
            rep.check("stream_present", True)

        by_consumer: dict[str, list[dict]] = {}
        for m in wanted.values():
            by_consumer.setdefault(m["durable"], []).append(m)
        # PHASE A — deliver and verify; nothing is acknowledged here.
        for durable, items in by_consumer.items():
            deadline = (
                time.monotonic() + cfg["read_timeout"]
            )  # per consumer: one slow durable cannot starve the next
            try:
                ci = await js.consumer_info(STREAM, durable)  # read-only; never creates
            except NotFoundError:
                rep.check(
                    f"durable_exists:{durable}",
                    False,
                    "missing — the read stage never creates topology",
                )
                continue
            rep.check(
                f"durable_exists:{durable}",
                True,
                {"ack_pending": ci.num_ack_pending, "ack_floor": ci.ack_floor.stream_seq},
            )
            # Identity gate BEFORE any bind and before ack_floor is trusted for already-acked evidence.
            try:
                facts = durable_facts(ci)
            except (AttributeError, TypeError, ValueError):
                facts = {}
            id_ok, id_detail = durable_identity_ok(
                facts,
                durable,
                None if expected_durables is None else expected_durables.get(durable, {}),
            )
            rep.check(f"durable_identity_matches_write_receipt:{durable}", id_ok, id_detail)
            if not id_ok:
                continue  # never bound, never acked; the missing messages fail the stage
            sub = await js.subscribe_bind(
                stream=STREAM, consumer=durable, config=ci.config, manual_ack=True
            )
            subs.append(sub)
            need = {m["msg_id"] for m in items}
            while need and time.monotonic() < deadline:
                try:
                    msg = await sub.next_msg(
                        timeout=min(3.0, max(0.2, deadline - time.monotonic()))
                    )
                except nats.errors.TimeoutError:
                    continue
                mid = (msg.headers or {}).get("Nats-Msg-Id")
                if mid not in need:
                    continue  # not ours: never acked
                seq = msg.metadata.sequence.stream
                ok = message_matches(wanted[mid], msg.data, msg.subject, seq)
                rep.check(
                    f"stored_message_matches:{mid}",
                    ok,
                    {"seq": seq, "sha256": sha256_hex(msg.data)[:16]},
                )
                if ok:
                    verified[mid] = {"msg": msg, "seq": seq, "evidence": "delivered_and_verified"}
                need.discard(mid)
            for mid in sorted(need):
                ci2 = await js.consumer_info(STREAM, durable)
                # The consumer may have changed during the wait: its ack_floor counts only if THIS snapshot
                # is still the original consumer with the full source ACK contract.
                try:
                    facts2 = durable_facts(ci2)
                except (AttributeError, TypeError, ValueError):
                    facts2 = {}
                id2_ok, id2_detail = durable_identity_ok(
                    facts2,
                    durable,
                    None if expected_durables is None else expected_durables.get(durable, {}),
                )
                if not id2_ok:
                    rep.check(
                        f"durable_identity_matches_write_receipt_after_wait:{mid}",
                        False,
                        id2_detail,
                    )
                    continue  # ack_floor of a different consumer is never evidence
                want = wanted[mid]
                already = (
                    recovery
                    and want.get("stream_seq") is not None
                    and ci2.ack_floor.stream_seq >= want["stream_seq"]
                    and ci2.num_ack_pending == 0
                )
                if already:
                    verified[mid] = {
                        "msg": None,
                        "seq": want["stream_seq"],
                        "evidence": f"already acknowledged by an earlier attempt (ack_floor={ci2.ack_floor.stream_seq}, ack_pending=0)",
                    }
                    rep.check(f"stored_message_already_acked:{mid}", True)
                    continue
                rep.check(
                    f"stored_message_received:{mid}",
                    False,
                    f"not delivered within {cfg['read_timeout']}s (ack_pending={ci2.num_ack_pending}, ack_floor={ci2.ack_floor.stream_seq}); "
                    f"an unacked message is redelivered after ack_wait={ACK_WAIT}s — rerun then. A timeout is not a pass.",
                )

        if reconciled:
            # An interrupted write has NO trusted baseline recorded before the writes (no server id, stream
            # creation time or sequences), so the persistence/redeploy claim can never be accepted from it.
            # Report what was observed, acknowledge nothing, write no verified/final receipt, and FAIL.
            rep.facts["reconciliation"] = {
                "status": "partial-write-not-accepted",
                "messages_found_matching_intent": sorted(verified),
                "messages_expected": sorted(wanted),
                "acknowledged": 0,
                "stream_created_observed": stream_created,
                "baseline": "none recorded before the writes (nothing invented)",
            }
            rep.check(
                "accepting_proof_baseline_missing",
                False,
                "write was interrupted before its receipt: this read only reconciles and is NEVER an acceptance. "
                "Acceptance needs a complete write receipt, a broker redeploy, then a normal read; use a new run id "
                "after root has reviewed the stream state",
            )
            return
        all_verified = rep.ok and set(verified) == set(wanted)
        if not all_verified:
            if rep.ok:
                rep.check("all_messages_verified", False, f"{len(verified)}/{len(wanted)}")
            return  # ZERO acknowledgements on any failure

        # PHASE B — durable verification proof BEFORE any acknowledgement.
        if not recovery:
            rep.facts["verified_receipt"] = save_receipt(
                cfg,
                "read-verified",
                {
                    "run_id": cfg["run_id"],
                    "at": now(),
                    "reconciled_from_intent": reconciled,
                    "server_id": rep.facts["server_id"],
                    "server_version": rep.facts["server_version"],
                    "stream_created": stream_created,
                    "write_receipt_sha256": write_digest,
                    "durables": (receipt_durables(expected_durables)),
                    "acks_performed": False,
                    "messages": [
                        {
                            **{
                                k: v
                                for k, v in wanted[mid].items()
                                if k not in ("data", "stream_seq")
                            },
                            "stream_seq": v["seq"],
                        }
                        for mid, v in sorted(verified.items())
                    ],
                },
            )

        # PHASE C — the two declared ACK writes, each independent; a failure never erases the proof above.
        acked: dict[str, dict] = {}
        for mid, v in sorted(verified.items()):
            if v["msg"] is None:
                acked[mid] = {"stream_seq": v["seq"], "ack": v["evidence"]}
                continue
            try:
                await v["msg"].ack_sync(timeout=CONNECT_TIMEOUT)
                rep.check(f"ack_sync:{mid}", True)
                acked[mid] = {"stream_seq": v["seq"], "ack": "ack_sync"}
            except BaseException as exc:  # noqa: BLE001
                if isinstance(exc, PASSTHROUGH):
                    raise
                rep.check(
                    f"ack_sync:{mid}",
                    False,
                    f"{clean(exc)} — the read-verified receipt stands; rerun --stage read (never republish) after ack_wait={ACK_WAIT}s",
                )
    finally:
        for sub in subs:
            try:
                await sub.unsubscribe()
            except Exception:  # noqa: BLE001, S110
                pass
        await nc.close()
    if rep.ok and len(acked) == len(wanted):
        rep.facts["receipt"] = save_receipt(
            cfg,
            "read",
            {
                "run_id": cfg["run_id"],
                "at": now(),
                "reconciled_from_intent": reconciled,
                "recovered_after_partial_ack": recovery,
                "server_id": rep.facts["server_id"],
                "server_version": rep.facts["server_version"],
                "messages": {
                    mid: {
                        "stream_seq": a["stream_seq"],
                        "sha256": wanted[mid]["sha256"],
                        "subject": wanted[mid]["subject"],
                        "ack": a["ack"],
                    }
                    for mid, a in sorted(acked.items())
                },
            },
        )


STAGES = {"preflight": stage_preflight, "write": stage_write, "read": stage_read}


async def run(stage: str) -> Report:
    try:
        cfg = config()
    except Check as exc:
        rep = Report(stage, os.environ.get("NATS_ACCEPT_RUN_ID", ""))
        rep.check("config", False, str(exc))
        return rep
    rep = Report(stage, cfg["run_id"])
    deadline = float(os.environ.get("NATS_ACCEPT_DEADLINE", "180"))
    try:
        await asyncio.wait_for(STAGES[stage](cfg, rep), deadline)
    except Check as exc:
        rep.check("stage_precondition", False, str(exc))
    except TimeoutError:
        rep.check("stage_deadline", False, f"exceeded {deadline}s")
    except BaseException as exc:  # noqa: BLE001
        if isinstance(exc, PASSTHROUGH):
            raise
        rep.check("stage_error", False, clean(exc))
    return rep


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--stage", choices=sorted(STAGES), required=True)
    args = parser.parse_args(argv)
    rep = asyncio.run(run(args.stage))
    sys.stdout.write(rep.render() + "\n")
    return 0 if rep.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
