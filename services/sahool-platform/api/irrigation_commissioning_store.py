"""Persistence for IRR-X1.1 commissioning certificates (table from migration v186).

The routes in `api/routers/irrigation_engineering.py` own the HTTP contract and the tenant
connection; this module holds the SQL they run on it, so the router stays under its size ratchet.
"""

from __future__ import annotations

import json

from api.irrigation_commissioning_runtime import CommissioningCertificate

# The newest version per system, and only if it is operational and unexpired: an older pass is
# never a fallback for a newer fail, revocation or expiry.
CURRENT_CERTIFICATE_SQL = """SELECT snapshot
   FROM (
       SELECT snapshot, status, valid_until
       FROM irrigation_commissioning_certificates_v2
       WHERE tenant_id = $1::uuid AND system_id = $2
       ORDER BY commissioning_version DESC, created_at DESC
       LIMIT 1
   ) AS latest
   WHERE status IN ('pass','degraded') AND valid_until > NOW()"""

_RETIRE_OLDER_OPERATIONAL_SQL = """UPDATE irrigation_commissioning_certificates_v2
      SET status = 'superseded'
    WHERE tenant_id = $1::uuid AND system_id = $2
      AND status IN ('pass','degraded')
      AND commissioning_version < $3"""

_INSERT_SQL = """INSERT INTO irrigation_commissioning_certificates_v2 (
       certificate_id, tenant_id, field_id, season_id, system_id,
       machine_id, pump_id, controller_id, specification_version,
       specification_digest, capability_graph_digest, commissioning_version,
       status, tested_at, valid_until, flow_curve_digest,
       pressure_curve_digest, power_curve_digest, safety_interlocks,
       execution_limits, permitted_execution_modes, blocking_failures,
       warnings, snapshot, certificate_digest, issued_by, reviewed_by,
       supersedes_certificate_id
   ) VALUES (
       $1, $2::uuid, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
       $13, $14, $15, $16, $17, $18, $19::jsonb, $20::jsonb,
       $21::jsonb, $22::jsonb, $23::jsonb, $24::jsonb, $25,
       $26::uuid, $27::uuid, $28
   )"""


async def persist_commissioning_certificate(
    conn, tenant_id: str, certificate: CommissioningCertificate, specification_version: str
) -> None:
    """Write one certificate on the caller's tenant connection and transaction."""
    if certificate.status.value in ("pass", "degraded"):
        # uq_irrigation_commissioning_one_current (v186) holds one pass/degraded row per system.
        # The current read takes the newest version only, so an older operational row is history:
        # retire it in this transaction, or a repaired system (pass, then fail, then pass) can
        # never be certified again (409). Older versions only, so an out-of-order older pass
        # still conflicts with a newer one.
        await conn.execute(
            _RETIRE_OLDER_OPERATIONAL_SQL,
            tenant_id,
            certificate.system_id,
            certificate.commissioning_version,
        )
    await conn.execute(
        _INSERT_SQL,
        certificate.certificate_id,
        tenant_id,
        certificate.field_id,
        certificate.season_id,
        certificate.system_id,
        certificate.machine_id,
        certificate.pump_id,
        certificate.controller_id,
        specification_version,
        certificate.specification_digest,
        certificate.capability_graph_digest,
        certificate.commissioning_version,
        certificate.status.value,
        certificate.tested_at,
        certificate.valid_until,
        certificate.flow_curve_digest,
        certificate.pressure_curve_digest,
        certificate.power_curve_digest,
        json.dumps(certificate.safety_interlocks),
        json.dumps(certificate.execution_limits),
        json.dumps(certificate.permitted_execution_modes),
        json.dumps(certificate.blocking_failures),
        json.dumps(certificate.warnings),
        certificate.model_dump_json(),
        certificate.certificate_digest,
        certificate.issued_by,
        certificate.reviewed_by,
        certificate.supersedes_certificate_id,
    )
