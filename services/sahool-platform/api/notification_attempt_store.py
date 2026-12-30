"""Claim and report SQL is private to the platform delivery owner (ADR-0043)."""

from shared.notification_delivery_state import transition_guard_sql

# DW-01 (v313): the platform's claim and report statements, here so that every reader of the
# claim protocol (the platform route and the broker rollout test) runs the same SQL.
CLAIM_SQL = """UPDATE notification_delivery
    SET claim_token = gen_random_uuid(),
        claimed_until = now() + make_interval(secs => $4)
  WHERE tenant_id = $1::uuid AND alert_key = $2 AND channel = $3
    AND status NOT IN ('sent', 'delivered')
    AND (claimed_until IS NULL OR claimed_until < now())
  RETURNING status, claim_token"""

REPORT_SQL = f"""UPDATE notification_delivery
    SET status = $5, error = $6, updated_at = now(), claim_token = NULL, claimed_until = NULL
  WHERE tenant_id = $1::uuid AND alert_key = $2 AND channel = $3 AND claim_token = $4::uuid
    AND {transition_guard_sql("status", "$5", "error", "$6")}
  RETURNING delivery_id, status, updated_at"""

ENSURE_ROW_SQL = (
    "INSERT INTO notification_delivery (tenant_id, alert_key, channel, status, error) "
    "VALUES ($1::uuid, $2, $3, 'queued', $4) "
    "ON CONFLICT (tenant_id, alert_key, channel) DO NOTHING"
)
