"""Exercise the commissioning owner read and authorization hand-off.

SQLite is only a query-semantics double; PostgreSQL/RLS and ASGI acceptance
must be measured separately.
"""

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from api.routers import irrigation_engineering as engineering


@pytest.fixture
def owner_store(monkeypatch):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute(
        """CREATE TABLE irrigation_commissioning_certificates_v2 (
           tenant_id TEXT, system_id TEXT, commissioning_version INTEGER,
           status TEXT, valid_until TEXT, created_at TEXT, snapshot TEXT)"""
    )
    calls = []

    class Connection:
        async def fetchrow(self, sql, *args):
            calls.append(args)
            query = sql.replace("$1::uuid", "?").replace("$2", "?")
            query = query.replace("NOW()", "CURRENT_TIMESTAMP")
            return db.execute(query, args).fetchone()

    @asynccontextmanager
    async def tenant_connection(user):
        yield Connection()

    def insert(version, status="pass", expiry="2999-01-01", tenant="tenant-a"):
        cert = SimpleNamespace(
            tenant_id=tenant,
            system_id="system-a",
            certificate_id=f"certificate-{version}",
            certificate_digest=f"digest-{version}",
            commissioning_version=version,
            status=status,
        )
        db.execute(
            "INSERT INTO irrigation_commissioning_certificates_v2 VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                tenant,
                cert.system_id,
                version,
                status,
                expiry,
                "2026-01-01",
                json.dumps(vars(cert)),
            ),
        )
        return cert

    monkeypatch.setattr(engineering, "tenant_connection", tenant_connection)
    monkeypatch.setattr(
        engineering,
        "CommissioningCertificate",
        SimpleNamespace(model_validate=lambda x: SimpleNamespace(**x)),
    )
    # The kernel has its own tests. Here observe the exact certificate handed to it.
    monkeypatch.setattr(engineering, "authorize_execution", lambda **kw: kw["certificate"])
    yield SimpleNamespace(insert=insert, calls=calls)
    db.close()


def current():
    return asyncio.run(
        engineering.get_current_commissioning_certificate(
            "system-a", SimpleNamespace(tenant_id="tenant-a")
        )
    )


def authorize(cert, mode="automated"):
    req = SimpleNamespace(
        requested_mode=mode,
        certificate=cert,
        decision_approved=True,
        telemetry_fresh=True,
        blocking_alarm=False,
        execution_window_valid=True,
        adapter_capable=True,
    )
    return asyncio.run(
        engineering.evaluate_execution_authorization(req, SimpleNamespace(tenant_id="tenant-a"))
    )


@pytest.mark.parametrize(
    "status,expiry",
    [("fail", "2999-01-01"), ("revoked", "2999-01-01"), ("pass", "2000-01-01")],
)
def test_current_does_not_fall_back_to_old_pass(owner_store, status, expiry):
    owner_store.insert(1)
    owner_store.insert(2, status, expiry)
    with pytest.raises(HTTPException) as exc:
        current()
    assert exc.value.status_code == 404


def test_current_ignores_other_tenant(owner_store):
    cert = owner_store.insert(1)
    owner_store.insert(2, "fail", tenant="tenant-b")
    assert current() == cert


def test_automation_uses_only_current_owner_snapshot(owner_store):
    cert = owner_store.insert(1)
    assert authorize(cert) == cert
    assert owner_store.calls == [("tenant-a", "system-a")]


def test_unpersisted_certificate_is_not_authorized(owner_store):
    forged = SimpleNamespace(
        tenant_id="tenant-a", system_id="system-a", certificate_id="forged"
    )
    assert authorize(forged) is None


def test_tampered_snapshot_is_not_authorized(owner_store):
    cert = owner_store.insert(1)
    cert.status = "degraded"
    assert authorize(cert) is None


def test_old_snapshot_is_not_authorized_after_failure(owner_store):
    cert = owner_store.insert(1)
    owner_store.insert(2, "fail")
    assert authorize(cert, "supervised") is None


def test_foreign_tenant_is_rejected_before_owner_read(owner_store):
    cert = owner_store.insert(1, tenant="tenant-b")
    with pytest.raises(HTTPException) as exc:
        authorize(cert)
    assert exc.value.status_code == 403
    assert owner_store.calls == []


def test_manual_without_certificate_needs_no_owner_read(owner_store):
    assert authorize(None, "manual_measured") is None
    assert owner_store.calls == []
