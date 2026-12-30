"""
sahool_core.identity
=====================
Dual-ID Strategy — UUID داخلي + readable خارجي.

الفجوة المسدودة: المراجعة الاستراتيجية أكّدت أن رفضي المطلق لـUUID
خاطئ. الحلّ الأنضج: **استخدام النوعين معاً، لأغراض مختلفة**.

السبب التشغيلي:
  • Internal UUID للسلامة الهندسية:
    - Offline-first sync (لا تضارب عند المزامنة)
    - Event sourcing + audit chains
    - Async ingestion من مصادر متعدّدة
    - Public API exposure (لا يكشف عدد السجلات)
    - Merge safety بين tenants/regions

  • External Readable للتجربة البشرية:
    - دعم تلفوني (يستطيع المزارع قراءة "fld_yem_203")
    - تشخيص في السجلات (rec_irr_2026_05_31 أوضح من UUID)
    - عرض في الواجهة بدون "wall of UUIDs"
    - تتبّع بصري سريع

النمط: كل كيان يحمل الـid، مفهرس بكلاهما، يُعرَض حسب السياق.

المبادئ المحفوظة:
  • التوافق الخلفي: الـTEXT id الحالي يصبح readable_id (لا breaking change)
  • التأجيل ≠ الإغلاق: UUID مُضاف، الترقية الفعلية في PostgreSQL migration
  • Deterministic: مولّد الـreadable يستخدم سياقاً ثابتاً (region+type+date+counter)
  • Reverse-mappable: من أيّ معرّف يصل للآخر بسهولة

التكامل:
  ← canonical_schemas تستخدم IdentityPair الآن
  ← PostgreSQL migration plan يستخدم UUID كـPK، readable كـUNIQUE
  ← API endpoints تقبل أيّ معرّف، تعمل بالـUUID داخلياً
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING
from uuid import UUID

from shared.owner_calls import owner_db

if TYPE_CHECKING:
    from asyncpg import Connection, Record


class EntityKind(str, Enum):
    """نوع الكيان — يحدّد بادئة الـreadable id."""

    TENANT = "tnt"
    USER = "usr"
    FARM = "frm"
    FIELD = "fld"
    SEASON = "ssn"
    OBSERVATION = "obs"
    RECOMMENDATION = "rec"
    ACTIVITY = "act"
    CALIBRATION = "cal"


# نمط readable id الصالح:
#   <kind>_<region>?_<type>?_<year>?_<counter>
#   مثال: fld_<region>_203، rec_irr_2026_05_31، cal_<district>_2025_v2
_READABLE_PATTERN = re.compile(
    r"^[a-z]{3}_[a-z0-9_]{1,80}$",
    re.IGNORECASE,
)


@dataclass
class IdentityPair:
    """زوج معرّفات لكيان واحد. يُحفظ كحقول في DB، يُستخدم حسب الحاجة.

    قواعد:
      • uuid: دائم، لا يتغيّر أبداً، يُولَّد عند الإنشاء
      • readable: قابل للتغيير (نادراً) إذا تطلّب العمل (مثل إعادة هيكلة region)
      • الـUUID هو "هويّة الكيان"، readable هو "اسم العرض"
    """

    uuid: str
    readable: str
    kind: EntityKind
    created_at: str = ""

    def __post_init__(self):
        # تحقّق صحّة UUID
        try:
            uuid.UUID(self.uuid)
        except ValueError as e:
            raise ValueError(f"UUID غير صالح: '{self.uuid}'") from e
        # تحقّق نمط readable
        if not _READABLE_PATTERN.match(self.readable):
            raise ValueError(
                f"readable id '{self.readable}' لا يطابق النمط "
                f"(<kind>_<context>، حروف صغيرة وأرقام و_)"
            )
        # تطابق البادئة مع النوع
        prefix = self.readable.split("_")[0]
        if prefix != self.kind.value:
            raise ValueError(f"بادئة '{prefix}' لا تطابق النوع '{self.kind.value}'")


def generate_uuid() -> str:
    """يولّد UUID v4 (random). الاختيار الأنضج لـsync ذي 100+ مستأجر."""
    return str(uuid.uuid4())


def generate_readable(
    kind: EntityKind,
    *,
    context: str | None = None,
    counter: int | None = None,
) -> str:
    """يولّد readable id قابل للقراءة.

    أمثلة:
      generate_readable(EntityKind.FIELD, context='r1_d2', counter=203)
        → 'fld_r1_d2_203'
      generate_readable(EntityKind.RECOMMENDATION, context='irr_2026_05')
        → 'rec_irr_2026_05'

    المبدأ: محتوى dependent على المعنى — لا hash عشوائي.
    لو ضاع counter، يجب أن يكون من السهل تخمين/مراجعة الـid."""
    parts = [kind.value]
    if context:
        # تنظيف: حروف صغيرة، _ بدلاً من الفواصل
        clean = re.sub(r"[^a-z0-9_]", "_", context.lower().strip())
        clean = re.sub(r"_+", "_", clean).strip("_")
        if clean:
            parts.append(clean)
    if counter is not None:
        parts.append(str(counter))
    if len(parts) == 1:
        # context فارغ → نضيف timestamp قصير لتجنّب التضارب
        parts.append(datetime.now().strftime("%y%m%d%H%M%S"))
    return "_".join(parts)


def new_identity(
    kind: EntityKind,
    *,
    context: str | None = None,
    counter: int | None = None,
) -> IdentityPair:
    """يولّد زوجاً جديداً. الاستخدام الموصى به لكل إنشاء جديد."""
    return IdentityPair(
        uuid=generate_uuid(),
        readable=generate_readable(kind, context=context, counter=counter),
        kind=kind,
        created_at=datetime.now().isoformat(),
    )


# ─── Identity Mapping Layer (لتسهيل البحث) ───────────────────────


@dataclass
class IdentityIndex:
    """فهرس داخلي للتحويل بين UUID و readable.

    في production: هذا جدول DB بـindexes على كلا العمودين.
    في النواة الحالية: in-memory للاختبار + التصميم."""

    by_uuid: dict[str, IdentityPair] = field(default_factory=dict)
    by_readable: dict[str, IdentityPair] = field(default_factory=dict)

    def register(self, pair: IdentityPair) -> None:
        """يسجّل زوجاً — يرفض التضارب صراحةً."""
        if pair.uuid in self.by_uuid:
            raise ValueError(
                f"UUID '{pair.uuid}' مُسجَّل بالفعل لـ'{self.by_uuid[pair.uuid].readable}'"
            )
        if pair.readable in self.by_readable:
            raise ValueError(
                f"readable '{pair.readable}' مُسجَّل بالفعل لـUUID "
                f"'{self.by_readable[pair.readable].uuid}'"
            )
        self.by_uuid[pair.uuid] = pair
        self.by_readable[pair.readable] = pair

    def resolve(self, any_id: str) -> IdentityPair | None:
        """يقبل أيّ معرّف (UUID أو readable) ويُرجع الزوج كاملاً.

        هذا الـAPI الموصى به: لا تفترض نوع المعرّف، استخدم resolve()."""
        # حاول UUID أولاً (أسرع للتمييز)
        try:
            uuid.UUID(any_id)
            return self.by_uuid.get(any_id)
        except (ValueError, AttributeError):
            # ليس UUID — تدفّق مقصود: نُكمل لمحاولة أنواع معرّفات أخرى أدناه
            pass  # noqa: S110 (fallthrough مقصود لا silent failure)
        # readable
        return self.by_readable.get(any_id)

    def to_uuid(self, any_id: str) -> str | None:
        """يحوّل أيّ معرّف إلى UUID. None إن لم يوجد."""
        pair = self.resolve(any_id)
        return pair.uuid if pair else None

    def to_readable(self, any_id: str) -> str | None:
        """يحوّل أيّ معرّف إلى readable."""
        pair = self.resolve(any_id)
        return pair.readable if pair else None

    def __len__(self) -> int:
        return len(self.by_uuid)


# ─── Migration Helper: ترقية canonical_schemas القديمة ───────────


def upgrade_legacy_id(legacy_id: str, kind: EntityKind) -> IdentityPair:
    """يُرقّي معرّف قديم (TEXT فقط) إلى IdentityPair.

    يحرس على readable id الموجود (لا breaking change)، يضيف UUID.
    يُستخدم عند migration من النواة الحالية إلى dual-ID."""
    # تحقّق أن legacy_id يطابق نمط readable
    if not _READABLE_PATTERN.match(legacy_id):
        # legacy بصيغة مختلفة → نُولّد readable جديد مع حفظ القديم في context
        clean_legacy = re.sub(r"[^a-z0-9_]", "_", legacy_id.lower())
        return new_identity(kind, context=f"legacy_{clean_legacy}")

    prefix = legacy_id.split("_")[0]
    if prefix == kind.value:
        # legacy_id صالح بالفعل — نحفظه ونضيف UUID
        return IdentityPair(
            uuid=generate_uuid(),
            readable=legacy_id,
            kind=kind,
            created_at=datetime.now().isoformat(),
        )
    else:
        # البادئة لا تطابق — نُولّد جديداً
        return new_identity(kind, context=legacy_id)


def identity_summary(index: IdentityIndex) -> dict:
    """ملخّص الفهرس للتشخيص."""
    by_kind: dict[str, int] = {}
    for pair in index.by_uuid.values():
        by_kind[pair.kind.value] = by_kind.get(pair.kind.value, 0) + 1
    return {
        "total_entities": len(index),
        "by_kind": by_kind,
        "summary_ar": (f"{len(index)} كيان مُسجَّل، موزّعة على {len(by_kind)} نوع"),
    }


# ────────────────────────────────────────────────────────────────────────────
# Identity commands for the auth service. Accept hashes, never plaintext passwords.
#
# The caller authorizes each request and owns the transaction. The platform
# retains the row guards, invitation lifecycle and atomic compare-and-set operations.
# ────────────────────────────────────────────────────────────────────────────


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
