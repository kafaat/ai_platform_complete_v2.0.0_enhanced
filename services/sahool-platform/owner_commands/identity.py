"""Identity commands for the auth service. Accept hashes, never plaintext passwords.

The caller authorizes each request and owns the transaction. The platform
retains the row guards, invitation lifecycle and atomic compare-and-set operations."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from shared.owner_calls import owner_db

if TYPE_CHECKING:
    from asyncpg import Connection, Record


async def ensure_admin(conn: Connection, password_hash: str) -> str:
    return await owner_db(conn).execute(
        """
        INSERT INTO users (email, password_hash, full_name, role, tenant_id)
        VALUES ('admin@sahool.ye', $1, 'مدير النظام', 'admin', gen_random_uuid())
        ON CONFLICT (email) DO NOTHING
        """,
        password_hash,
    )


async def append_audit(
    conn: Connection,
    user_id: int | None,
    actor_id: int | None,
    tenant_id: UUID | str | None,
    event: str,
    outcome: str | None,
    ip_hash: str | None,
    request_id: str | None,
) -> str:
    return await owner_db(conn).execute(
        """
        INSERT INTO mfa_audit_events (user_id, actor_user_id, tenant_id, event, outcome, ip_hash, request_id)
          VALUES ($1,$2,$3,$4,$5,$6,$7)
        """,
        user_id,
        actor_id,
        tenant_id,
        event,
        outcome,
        ip_hash,
        request_id,
    )


async def remove_recovery_codes(conn: Connection, user_id: int) -> str:
    return await owner_db(conn).execute(
        """
        DELETE FROM mfa_recovery_codes WHERE user_id=$1
        """,
        user_id,
    )


async def rotate_codes(
    conn: Connection, user_id: int, tenant_id: UUID | str | None, hashes: list[str]
) -> None:
    """Replace only a complete generation, within the user's row-locked transaction."""
    if not hashes or len(set(hashes)) != len(hashes):
        raise ValueError("invalid_recovery_generation")
    await remove_recovery_codes(conn, user_id)
    for code_hash in hashes:
        await owner_db(conn).execute(
            """
            INSERT INTO mfa_recovery_codes (user_id, tenant_id, code_hash)
            VALUES ($1,$2,$3)
            """,
            user_id,
            tenant_id,
            code_hash,
        )


async def consume_recovery_code(conn: Connection, user_id: int, code_hash: str) -> int | None:
    return await owner_db(conn).fetchval(
        """
        UPDATE mfa_recovery_codes SET used_at=NOW()
          WHERE user_id=$1 AND code_hash=$2 AND used_at IS NULL
          RETURNING id
        """,
        user_id,
        code_hash,
    )


async def increment_failure(
    conn: Connection, user_id: int, threshold: int, minutes: int
) -> bool | None:
    return await owner_db(conn).fetchval(
        """
        UPDATE users SET mfa_failed_attempts = mfa_failed_attempts + 1,
          mfa_locked_until = CASE     WHEN mfa_failed_attempts + 1 >= $2     THEN NOW() + make_interval(mins => $3) ELSE mfa_locked_until END
          WHERE id = $1
          RETURNING (mfa_failed_attempts >= $2 AND mfa_locked_until IS NOT NULL)
        """,
        user_id,
        threshold,
        minutes,
    )


async def verified_and_migrated(conn: Connection, encrypted: str, user_id: int) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE users SET mfa_failed_attempts=0,
          mfa_locked_until=NULL, mfa_last_verified_at=NOW(),
          encrypted_mfa_secret=$1, mfa_secret=NULL
          WHERE id=$2
        """,
        encrypted,
        user_id,
    )


async def verified(conn: Connection, user_id: int) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE users SET mfa_failed_attempts=0, mfa_locked_until=NULL, mfa_last_verified_at=NOW() WHERE id=$1
        """,
        user_id,
    )


async def consume_step(conn: Connection, step: int, user_id: int) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE users SET mfa_last_totp_step=$1
          WHERE id=$2
          AND (mfa_last_totp_step IS NULL OR mfa_last_totp_step < $1)
        """,
        step,
        user_id,
    )


async def verify_email(conn: Connection, user_id: int) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE users SET verified_email=TRUE, updated_at=NOW() WHERE id=$1
        """,
        user_id,
    )


async def invite(
    conn: Connection,
    token_hash: str,
    email: str,
    tenant_id: UUID | str,
    role: str,
    inviter_id: int,
    expires_at: datetime,
) -> Record | None:
    return await owner_db(conn).fetchrow(
        """
        INSERT INTO invitations
            (token, email, tenant_id, role, invited_by, status, expires_at)
        VALUES ($1, $2, $3, $4, $5, 'pending', $6)
        RETURNING id, email, role, tenant_id, expires_at, created_at
        """,
        token_hash,
        email,
        tenant_id,
        role,
        inviter_id,
        expires_at,
    )


async def create_invited_user(
    conn: Connection,
    email: str,
    password_hash: str,
    full_name: str,
    role: str,
    tenant_id: UUID | str,
) -> Record | None:
    return await owner_db(conn).fetchrow(
        """
        INSERT INTO users (email, password_hash, full_name, role, tenant_id)
        VALUES ($1, $2, $3, $4, $5)
        RETURNING id, email, role, full_name, tenant_id
        """,
        email,
        password_hash,
        full_name,
        role,
        tenant_id,
    )


async def accept_invitation(conn: Connection, now: datetime, invitation_id: int) -> int | None:
    return await owner_db(conn).fetchval(
        """
        UPDATE invitations SET status='accepted', accepted_at=$1 WHERE id=$2 AND status='pending' RETURNING id
        """,
        now,
        invitation_id,
    )


async def revoke_invitation(
    conn: Connection, invitation_id: int, tenant_id: UUID | str
) -> Record | None:
    return await owner_db(conn).fetchrow(
        """
        UPDATE invitations SET status='revoked'
        WHERE id=$1 AND tenant_id=$2 AND status='pending'
        RETURNING id
        """,
        invitation_id,
        tenant_id,
    )


async def begin_enrollment(
    conn: Connection,
    encrypted: str,
    user_id: int,
    require_proof: bool,
    proof_hash: str | None,
    proof_role: str | None,
    proof_tenant: UUID | str | None,
) -> Record | None:
    return await owner_db(conn).fetchrow(
        """
        UPDATE users SET encrypted_mfa_secret=$1, mfa_secret=NULL, mfa_enabled=FALSE, updated_at=NOW()
          WHERE id=$2 AND active=TRUE AND mfa_enabled=FALSE
          AND (NOT $3::boolean OR (password_hash IS NOT DISTINCT FROM $4
          AND role IS NOT DISTINCT FROM $5 AND tenant_id IS NOT DISTINCT FROM $6))
          RETURNING id, password_hash, role, tenant_id, active, mfa_enabled, encrypted_mfa_secret
        """,
        encrypted,
        user_id,
        require_proof,
        proof_hash,
        proof_role,
        proof_tenant,
    )


async def activate_legacy(
    conn: Connection,
    encrypted: str,
    user_id: int,
    secret: str,
    require_proof: bool,
    proof_hash: str | None,
    proof_role: str | None,
    proof_tenant: UUID | str | None,
) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE users SET mfa_enabled=TRUE,
          mfa_enabled_at=NOW(), mfa_failed_attempts=0,
          mfa_locked_until=NULL,
          encrypted_mfa_secret=$1, mfa_secret=NULL, updated_at=NOW()
          WHERE id=$2 AND active=TRUE AND mfa_enabled=FALSE
          AND mfa_secret IS NOT DISTINCT FROM $3
          AND (NOT $4::boolean OR (password_hash IS NOT DISTINCT FROM $5
          AND role IS NOT DISTINCT FROM $6 AND tenant_id IS NOT DISTINCT FROM $7))
        """,
        encrypted,
        user_id,
        secret,
        require_proof,
        proof_hash,
        proof_role,
        proof_tenant,
    )


async def activate(
    conn: Connection,
    user_id: int,
    encrypted: str,
    require_proof: bool,
    proof_hash: str | None,
    proof_role: str | None,
    proof_tenant: UUID | str | None,
) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE users SET mfa_enabled=TRUE,
          mfa_enabled_at=NOW(), mfa_failed_attempts=0,
          mfa_locked_until=NULL, updated_at=NOW()
          WHERE id=$1 AND active=TRUE AND mfa_enabled=FALSE
          AND encrypted_mfa_secret IS NOT DISTINCT FROM $2
          AND (NOT $3::boolean OR (password_hash IS NOT DISTINCT FROM $4
          AND role IS NOT DISTINCT FROM $5 AND tenant_id IS NOT DISTINCT FROM $6))
        """,
        user_id,
        encrypted,
        require_proof,
        proof_hash,
        proof_role,
        proof_tenant,
    )


async def disable_mfa(
    conn: Connection, user_id: int, expected_encrypted: str | None, expected_legacy: str | None
) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE users SET mfa_enabled=FALSE, mfa_secret=NULL,
          encrypted_mfa_secret=NULL, mfa_failed_attempts=0,
          mfa_locked_until=NULL, updated_at=NOW()
        WHERE id=$1 AND active=TRUE AND mfa_enabled=TRUE
          AND encrypted_mfa_secret IS NOT DISTINCT FROM $2
          AND mfa_secret IS NOT DISTINCT FROM $3
        """,
        user_id,
        expected_encrypted,
        expected_legacy,
    )


async def set_password(conn: Connection, password_hash: str, user_id: int) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE users SET password_hash=$1, updated_at=NOW() WHERE id=$2
        """,
        password_hash,
        user_id,
    )


async def register_founder(
    conn: Connection, email: str, password_hash: str, full_name: str
) -> Record | None:
    return await owner_db(conn).fetchrow(
        """
        INSERT INTO users (email, password_hash, full_name, role)
        VALUES ($1, $2, $3, 'owner')
        RETURNING id, email, role, full_name, tenant_id
        """,
        email,
        password_hash,
        full_name,
    )


async def change_role(
    conn: Connection, role: str, user_id: int, tenant_id: UUID | str
) -> Record | None:
    return await owner_db(conn).fetchrow(
        """
        UPDATE users SET role=$1
          WHERE id=$2 AND tenant_id=$3::uuid
          AND role NOT IN ('owner','admin')
          RETURNING id, email, role
        """,
        role,
        user_id,
        tenant_id,
    )


async def deactivate(conn: Connection, user_id: int, tenant_id: UUID | str) -> str:
    return await owner_db(conn).execute(
        """
        UPDATE users SET active=FALSE
          WHERE id=$1 AND tenant_id=$2::uuid
          AND role NOT IN ('owner','admin') AND active=TRUE
        """,
        user_id,
        tenant_id,
    )
