#!/usr/bin/env python3
"""Bounded manual acceptance for the Railway NATS broker. One stage per invocation.

    --stage preflight   BEFORE any stream exists: TLS, version, auth (9 ok + negatives), ACL matrix,
                        broker startup evidence. Refuses to run once stream ``sahool`` exists.
    --stage write       Stream plan/apply (notification identity, create-only), the two legacy
                        durables the source allowlists, two synthetic messages (+ dedup repeat), receipt.
    --stage read        After a broker redeploy: read-only. Binds the existing durables, verifies the
                        stored bytes/hash/sequence against the receipt, ACK_SYNCs only those two.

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
import sys
import time
from datetime import UTC, datetime
from typing import Any

from nats_acl_matrix import IDENTITIES, MATRIX, PASSWORD_ENV

STREAM = "sahool"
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
RESUME_MAX_AGE = 90  # an unfinished write may be resumed (same ids) only inside the dedup window
CONNECT_TIMEOUT = 5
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
        text = json.dumps(body, sort_keys=True, ensure_ascii=False)
        for key in PASSWORD_ENV.values():
            value = os.environ.get(key)
            if value:
                text = text.replace(value, "[redacted]")
        return text


def now() -> str:
    return datetime.now(UTC).isoformat()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def clean(exc: BaseException) -> str:
    """Type + a short, credential-free reason."""
    text = " ".join(str(exc).split())[:160]
    for key in PASSWORD_ENV.values():
        value = os.environ.get(key)
        if value:
            text = text.replace(value, "[redacted]")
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
    return {
        "host": host,
        "port": int(os.environ.get("NATS_ACCEPT_PORT", "4222")),
        "run_id": run_id,
        "receipts": os.environ.get("NATS_ACCEPT_RECEIPT_DIR", ""),
        "read_timeout": float(os.environ.get("NATS_ACCEPT_READ_TIMEOUT", "25")),
        "require_redeploy": os.environ.get("NATS_ACCEPT_REQUIRE_REDEPLOY", "1") == "1",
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
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        matched = any(predicate(e) for e in chain(exc))
        rep.check(label, matched, clean(exc) if not matched else {"error": clean(exc)})
        return
    await conn.nc.close()
    rep.check(label, False, "connection unexpectedly succeeded")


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


def save_receipt(cfg, kind: str, body: dict) -> str:
    if not cfg["receipts"] or not os.path.isdir(cfg["receipts"]):
        raise Check("receipts:NATS_ACCEPT_RECEIPT_DIR must be a mounted writable directory")
    doc = {**body, "receipt_kind": kind, "receipt_version": 1}
    doc["digest_sha256"] = sha256_hex(_canonical(doc))
    path = receipt_path(cfg, kind)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)  # never overwrite a receipt
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(doc, indent=2, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return path


def load_receipt(cfg, kind: str) -> dict | None:
    path = receipt_path(cfg, kind)
    if not os.path.exists(path):
        return None
    with open(path) as fh:
        doc = json.load(fh)
    claimed = doc.pop("digest_sha256", None)
    if claimed != sha256_hex(_canonical(doc)) or doc.get("run_id") != cfg["run_id"]:
        raise Check(f"receipts:{kind} receipt digest or run_id invalid — refusing to trust it")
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
        absent = await stream_absent(nc)
        rep.check("stream_sahool_absent_before_acl_probes", absent)
        if not absent:
            raise Check(
                "preflight:stream 'sahool' already exists — the ACL matrix must run before any stream"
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
    fake = "FAKE-" + secrets.token_hex(12)
    await expect_connect_failure(
        cfg,
        "plaintext_refused_fake_credentials",
        lambda e: (
            is_auth_error(e)
            or "secure connection required" in str(e).lower()
            or "tls" in str(e).lower()
        ),
        rep,
        identity=NOTIFICATION,
        pw=fake,
        scheme="nats",
    )

    # 3 — authentication
    for identity in IDENTITIES:
        try:
            c = await connect(cfg, identity)
            await c.nc.flush(CONNECT_TIMEOUT)
            await c.nc.close()
            rep.check(f"auth_ok:{identity}", True)
        except BaseException as exc:  # noqa: BLE001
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

    # 4 — ACL matrix (explicit PermissionsViolation per denied probe)
    for identity in IDENTITIES:
        try:
            await probe_identity_acl(cfg, identity, rep)
        except BaseException as exc:  # noqa: BLE001
            rep.check(f"acl:{identity}", False, clean(exc))

    # 5 — still no stream after the probes
    chk = await connect(cfg, NOTIFICATION)
    try:
        rep.check("stream_sahool_absent_after_acl_probes", await stream_absent(chk.nc))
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


def _age_seconds(iso: str) -> float:
    return (datetime.now(UTC) - datetime.fromisoformat(iso)).total_seconds()


async def stage_write(cfg, rep: Report):
    from shared.nats_stream_contract import STREAM_SPEC, ensure_stream

    if load_receipt(cfg, "write"):
        raise Check(
            "write:a complete write receipt exists for this run — use --stage read, never republish"
        )
    pre = load_receipt(cfg, "preflight")
    if not pre or not pre.get("ok"):
        raise Check(
            "write:no passing preflight receipt for this run (the ACL matrix must precede any stream)"
        )
    intent = load_receipt(cfg, "write-intent")
    if intent:
        age = _age_seconds(intent["created_at"])
        if age > RESUME_MAX_AGE:
            raise Check(
                f"write:an unfinished write intent is {int(age)}s old (> {RESUME_MAX_AGE}s, inside the {DEDUP_WINDOW}s "
                "dedup window only a fresh resume is safe). Reconcile read-only with --stage read; never republish"
            )
        created_at = intent["created_at"]
        rep.facts["resumed_intent_age_s"] = int(age)
    else:
        created_at = now()
        # The intent exists on disk BEFORE the first publish.
        probe = synthetic_messages(cfg["run_id"], created_at)
        save_receipt(
            cfg,
            "write-intent",
            {"run_id": cfg["run_id"], "created_at": created_at, "messages": public_view(probe)},
        )
    msgs = synthetic_messages(cfg["run_id"], created_at)

    notif = await connect(cfg, NOTIFICATION)
    nc, js = notif.nc, notif.nc.jetstream()
    try:
        version = nc.connected_server_version
        rep.facts["server_id"] = nc._server_info.get("server_id")  # noqa: SLF001
        rep.facts["server_version"] = str(nc._server_info.get("version"))  # noqa: SLF001
        rep.check(
            "server_version_is_2_14_x_of_pinned_image",
            (version.major, version.minor) == (2, 14),
            rep.facts["server_version"],
        )

        plan = await ensure_stream(js, apply=False)
        exists_before = plan.get("exists")
        if intent is None:
            rep.check("stream_plan_would_create", plan.get("action") == "would_create", plan)
        applied = await ensure_stream(js, apply=True)
        rep.check(
            "stream_apply_created_or_resumed",
            applied.get("action") in ("created", "none") and not applied.get("drift"),
            applied,
        )
        again = await ensure_stream(js, apply=True)
        rep.check(
            "stream_second_apply_none_no_drift",
            again.get("action") == "none" and again.get("drift") == [],
            again,
        )
        info = await js.stream_info(STREAM)
        rep.check(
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
            good = (
                cfgc.durable_name == durable
                and cfgc.filter_subject == subject
                and str(getattr(cfgc.ack_policy, "value", cfgc.ack_policy)) == "explicit"
                and int(cfgc.ack_wait) == ACK_WAIT
                and cfgc.max_deliver == -1
                and str(getattr(cfgc.deliver_policy, "value", cfgc.deliver_policy)) == "all"
                and bool(cfgc.deliver_subject)
                and cfgc.deliver_subject.startswith("_INBOX.")
            )
            rep.check(f"durable_matches_source:{durable}", good, {"filter": cfgc.filter_subject})
            durable_info.append(
                {
                    "name": durable,
                    "filter": subject,
                    "created": ci.created.isoformat(),
                    "deliver_subject": cfgc.deliver_subject,
                }
            )
    finally:
        await nc.close()

    # publish: PubAck mandatory; the same Nats-Msg-Id again inside the dedup window must dedupe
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
            rep.check(
                f"puback:{m['identity']}",
                ack.stream == STREAM and ack.seq > 0,
                {"seq": ack.seq, "duplicate": bool(ack.duplicate)},
            )
            dup = await pjs.publish(
                m["subject"],
                m["data"],
                headers={"Nats-Msg-Id": m["msg_id"]},
                timeout=CONNECT_TIMEOUT,
            )
            rep.check(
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


# ── stage: read (read-only on topology; ACK_SYNC of the two synthetic messages only) ──


async def stage_read(cfg, rep: Report):
    import nats.errors
    from nats.js.errors import NotFoundError

    if load_receipt(cfg, "read"):
        raise Check("read:a read receipt already exists for this run (the two messages are acked)")
    receipt = load_receipt(cfg, "write")
    reconciled = False
    if receipt is None:
        intent = load_receipt(cfg, "write-intent")
        if not intent:
            raise Check("read:neither a write receipt nor a write intent exists for this run")
        # Partial write: reconcile READ-ONLY. Sequences are learned from the stream, never republished.
        reconciled = True
        receipt = {
            "messages": [{**m, "stream_seq": None} for m in intent["messages"]],
            "stream_created": None,
            "server_id": None,
        }
    wanted = {m["msg_id"]: m for m in receipt["messages"]}
    notif = await connect(cfg, NOTIFICATION)
    nc, js = notif.nc, notif.nc.jetstream()
    try:
        rep.facts["server_id"] = nc._server_info.get("server_id")  # noqa: SLF001
        rep.facts["server_version"] = str(nc._server_info.get("version"))  # noqa: SLF001
        if cfg["require_redeploy"] and receipt.get("server_id"):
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
        if receipt["stream_created"]:
            rep.check(
                "stream_created_timestamp_unchanged",
                info.created.isoformat() == receipt["stream_created"],
            )
        else:
            rep.check("stream_present", True)
        by_consumer: dict[str, list[dict]] = {}
        for m in wanted.values():
            by_consumer.setdefault(m["durable"], []).append(m)
        found: dict[str, dict] = {}
        deadline = time.monotonic() + cfg["read_timeout"]
        for durable, items in by_consumer.items():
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
            sub = await js.subscribe_bind(
                stream=STREAM, consumer=durable, config=ci.config, manual_ack=True
            )
            try:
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
                    want = wanted[mid]
                    seq = msg.metadata.sequence.stream
                    ok = (
                        sha256_hex(msg.data) == want["sha256"]
                        and msg.subject == want["subject"]
                        and len(msg.data) == want["size"]
                        and (want["stream_seq"] is None or seq == want["stream_seq"])
                    )
                    rep.check(
                        f"stored_message_matches:{mid}",
                        ok,
                        {"seq": seq, "sha256": sha256_hex(msg.data)[:16]},
                    )
                    if ok:
                        await msg.ack_sync(timeout=CONNECT_TIMEOUT)
                        found[mid] = {
                            "stream_seq": seq,
                            "sha256": want["sha256"],
                            "subject": want["subject"],
                            "acked": True,
                        }
                    need.discard(mid)
                for mid in need:
                    ci2 = await js.consumer_info(STREAM, durable)
                    rep.check(
                        f"stored_message_received:{mid}",
                        False,
                        f"not delivered within {cfg['read_timeout']}s (ack_pending={ci2.num_ack_pending}, ack_floor={ci2.ack_floor.stream_seq}); "
                        f"if a prior read left it unacked it is redelivered after ack_wait={ACK_WAIT}s — rerun then. A timeout is not a pass.",
                    )
            finally:
                await sub.unsubscribe()
    finally:
        await nc.close()
    if rep.ok and len(found) == len(wanted):
        path = save_receipt(
            cfg,
            "read",
            {
                "run_id": cfg["run_id"],
                "at": now(),
                "reconciled_from_intent": reconciled,
                "server_id": rep.facts["server_id"],
                "server_version": rep.facts["server_version"],
                "messages": found,
            },
        )
        rep.facts["receipt"] = path
    elif rep.ok:
        rep.check("all_messages_verified", False, f"{len(found)}/{len(wanted)}")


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
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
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
