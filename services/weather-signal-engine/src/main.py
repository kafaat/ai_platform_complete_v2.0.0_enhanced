"""weather-signal-engine — يولّد إشارات الطقس آليّاً من تراكبات الحقول على جدول (P1).

بدل البذر اليدويّ لـweather_signals: حلقة مجدولة تمرّ كلّ WEATHER_SIGNAL_INTERVAL_SEC،
تجلب **أحدث تراكب** لكلّ (tenant_id, field_id) من field_weather_overlay خلال الساعة
الأخيرة، تبني سجلّات الإشارات عبر **النواة النقيّة المُختبَرة** (build_signal_records)،
ثمّ تكتبها في weather_signals. تحتفظ الإشارة بمعرّفها ووقت انتهاء صلاحيتها عند
إعادة معالجة إصدار التوقع نفسه. يتولى قفل المعاملة تسلسل الكتابة لكل حقل.

يفصل إعداد الإنتاج في Compose بين حساب القراءة وحساب الكتابة المقيّد بالمستأجر.
يستخدم الإعداد القديم JOBS_DATABASE_URL للعمليتين عند غياب حساب الكتابة.

تكتب أداة weather-service التراكبات عند توفّر تنبؤ شبكي كامل. تتحقق الدورة من
حداثة التراكب ومقامات التقييم. تبقى صفوف ما قبل v339 غير قابلة للتقييم.
لذلك تُعيد الدورةُ **حالةً مُسمّاة** (CycleReport) لا عدداً: لا بيانات · بيانات بائتة ·
تراكب بلا أساس تقييم · عُولِج — وتُعلَن غيرُ «عُولِج» بتحذيرٍ يُسمّي سببها.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple
from uuid import NAMESPACE_URL, uuid4, uuid5

import asyncpg
from core.weather_overlay_pipeline import build_signal_records

from shared.startup_retry import retry_startup_connect

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("weather-signal-engine")

JOBS_DSN = os.getenv("JOBS_DATABASE_URL") or os.getenv("DATABASE_URL", "")
INTERVAL_SEC = int(os.getenv("WEATHER_SIGNAL_INTERVAL_SEC", "300"))
# صلاحيّة الإشارة المُولَّدة (ساعات): افتراضيّاً أفق التنبّؤ القصير.
SIGNAL_TTL_HOURS = int(os.getenv("WEATHER_SIGNAL_TTL_HOURS", "24"))

READY_FILE = Path(os.getenv("WORKER_READY_FILE", "/tmp/sahool-worker-ready"))
HEARTBEAT_FILE = Path(os.getenv("WORKER_HEARTBEAT_FILE", "/tmp/sahool-worker-heartbeat"))


def _touch_worker_file(path: Path) -> None:
    path.write_text(str(int(time.time())))


# أحدث تراكب لكلّ (tenant_id, field_id) خلال الساعة الأخيرة فقط (DISTINCT ON).
_RECENT_OVERLAYS_SQL = (
    "SELECT DISTINCT ON (tenant_id, field_id) "
    "tenant_id, field_id, spray_suitability_score, disease_risk_score, "
    "trafficability_score, heat_stress_hours, frost_risk_hours, "
    "hours_evaluated, frost_evaluable_hours, heat_evaluable_hours, time, forecast_source, "
    "field_geometry_version, time <= NOW() - INTERVAL '1 hour' AS cleanup_only "
    "FROM field_weather_overlay "
    "WHERE time <= NOW() AND time > NOW() - "
    f"make_interval(hours => {max(1, SIGNAL_TTL_HOURS)}) "
    "ORDER BY tenant_id, field_id, time DESC"
)
# يُستعلَم فقط حين لا تراكب طازجاً: يُفرِّق «لا صفّ قطّ» (لا منتِج) عن «منتِجٌ توقّف».
_NEWEST_OVERLAY_SQL = "SELECT max(time) FROM field_weather_overlay"
# Check again after taking the per-field lock. A newer issue may have arrived
# while this batch waited, including one that produces no signal at all.
_LATEST_ISSUE_SQL = (
    "SELECT o.time, o.field_geometry_version, o.forecast_source, "
    "o.field_geometry_version = f.geometry_version AS same_boundary "
    "FROM field_weather_overlay o LEFT JOIN fields f "
    "ON f.tenant_id=o.tenant_id AND f.field_id=o.field_id "
    "WHERE o.tenant_id = $1 AND o.field_id = $2 "
    "AND o.time <= statement_timestamp() AND o.time > statement_timestamp() - INTERVAL '1 hour' "
    "ORDER BY o.time DESC LIMIT 1"
)
# A dated overlay is a complete snapshot, including absent types. Only retire
# this engine's own active rows. Undated legacy calls replace their own types.
# Late boundary cleanup passes an issue cutoff so it cannot erase a newer forecast.
_DELETE_CURRENT_SQL = (
    "DELETE FROM weather_signals WHERE tenant_id = $1 AND field_id = $2 "
    "AND payload->>'producer' = 'weather-signal-engine' "
    "AND valid_until > statement_timestamp() AND id <> ALL($4::uuid[]) "
    "AND NOT (signal_type = ANY($7::text[]) AND "
    "(payload->>'field_geometry_version') IS NOT DISTINCT FROM $8::text) "
    "AND ($5::boolean OR (payload->>'forecast_issued_at' IS NULL "
    "AND signal_type = ANY($3::text[]))) "
    "AND ($6::timestamptz IS NULL OR (payload->>'forecast_issued_at')::timestamptz <= $6)"
)
_INSERT_SIGNAL_SQL = (
    "INSERT INTO weather_signals (tenant_id, field_id, signal_type, confidence_score, "
    "time, valid_until, payload, id) VALUES ($1,$2,$3,$4,NOW(), "
    "COALESCE($7::timestamptz, NOW()) + ($5 || ' hours')::interval, CAST($6 AS jsonb), $8) "
    "ON CONFLICT (id) DO NOTHING"
)


GAP_ID = "FIELD-WEATHER-OVERLAY-HAS-A-READER-AND-NO-WRITER-01"

# حالاتُ الدورة — كلٌّ منها جوابٌ مختلف عن «لماذا لا إشارات؟»، فلا تُدمَج في عددٍ صفريّ.
STATE_NO_OVERLAY_DATA = "no_overlay_data"  # الجدول بلا أيّ صفّ: لا منتِج يكتبه
STATE_STALE_OVERLAY_DATA = "stale_overlay_data"  # صفوفٌ قديمة، لا شيء خلال الساعة
STATE_OVERLAY_NOT_EVALUABLE = "overlay_not_evaluable"  # صفوفٌ طازجة بلا ساعاتٍ مُقيَّمة
STATE_PROCESSED = "processed"


class CycleReport(NamedTuple):
    """نتيجةُ دورةٍ واحدة بحالتها المُسمّاة، لا عددُ إشاراتٍ وحده.

    «0 إشارة» وحدها لا تُفرِّق بين «رُصِد طقسٌ لا يستدعي إشارة» و«لا شيء رُصِد» —
    والثاني هو الواقع اليوم. الحالةُ تقول أيّهما."""

    state: str
    overlays: int = 0
    signals: int = 0
    failed: int = 0
    unevaluable: int = 0
    newest_overlay_at: datetime | None = None


def is_evaluable(overlay) -> bool:
    """صفٌّ بلا ساعاتٍ مُقيَّمة لا يُولِّد إشارةً أبداً (generate_signals يُرجِع [] عند 0).

    لا نفترض مقامًا للسجلات القديمة."""
    try:
        return (overlay.get("hours_evaluated") or 0) > 0
    except AttributeError:
        return False


def classify_cycle(
    *,
    overlays: int,
    signals: int,
    failed: int = 0,
    unevaluable: int = 0,
    newest_overlay_at: datetime | None = None,
) -> CycleReport:
    """يُسمّي حالةَ الدورة من مقاييسها (نقيّ)."""
    if overlays == 0:
        state = STATE_NO_OVERLAY_DATA if newest_overlay_at is None else STATE_STALE_OVERLAY_DATA
    elif signals == 0 and unevaluable == overlays:
        state = STATE_OVERLAY_NOT_EVALUABLE
    else:
        state = STATE_PROCESSED
    return CycleReport(
        state=state,
        overlays=overlays,
        signals=signals,
        failed=failed,
        unevaluable=unevaluable,
        newest_overlay_at=newest_overlay_at,
    )


def describe_cycle(report: CycleReport, previous_state: str | None = None) -> tuple[int, str]:
    """(مستوى السجلّ، الرسالة). غيرُ «عُولِج» تحذيرٌ عند الانتقال إليه، ثمّ INFO ما دام قائماً
    — يُرى أوّلَ مرّة ولا يُغرِق السجلّ كلَّ خمس دقائق. والرسالةُ تُسمّي الحالة دائماً."""
    if report.state == STATE_PROCESSED:
        return logging.INFO, (
            f"دورة الإشارات [{report.state}]: عُولجت {report.signals} إشارة "
            f"من {report.overlays} تراكب"
        )
    if report.state == STATE_NO_OVERLAY_DATA:
        msg = (
            f"دورة الإشارات [{report.state}]: field_weather_overlay بلا أيّ صفّ — افحص المنتج "
            f"({GAP_ID}). لا إشارات طقس من هذا المصدر، وغيابُها ليس «لا خطر»."
        )
    elif report.state == STATE_STALE_OVERLAY_DATA:
        msg = (
            f"دورة الإشارات [{report.state}]: أحدثُ تراكب {report.newest_overlay_at} أقدمُ من "
            f"ساعة — لا إشارات؛ المنتِجُ متوقّف ({GAP_ID})."
        )
    else:
        msg = (
            f"دورة الإشارات [{report.state}]: تعذّر تقييم {report.unevaluable} تراكباً "
            f"لغياب ساعات التقييم أو تغير الإصدار أو حدود الحقل ({GAP_ID})."
        )
    level = logging.WARNING if report.state != previous_state else logging.INFO
    return level, msg


async def process_overlay(conn, overlay: dict, *, reader=None) -> int | None:
    """Count evaluated signals. None marks an invalidated or superseded overlay."""
    field_id = overlay["field_id"]
    tenant_id = str(overlay["tenant_id"])
    if not is_evaluable(overlay):
        return 0
    signals = build_signal_records(field_id, tenant_id, dict(overlay))
    types = [s["signal_type"] for s in signals]
    # An issue is immutable for one field boundary. A new boundary is a new
    # event but cannot extend the original forecast horizon.
    issued = overlay.get("time")
    if issued is not None:
        if issued.tzinfo is None:
            raise ValueError("weather issue time must have a time zone")
        issue_key = [
            tenant_id,
            field_id,
            issued.astimezone(UTC).isoformat(),
            overlay.get("forecast_source"),
        ]
        if overlay.get("field_geometry_version") is not None:
            issue_key.append(overlay["field_geometry_version"])
        ids = [
            uuid5(
                NAMESPACE_URL,
                "urn:sahool:weather:" + json.dumps([*issue_key, kind], separators=(",", ":")),
            )
            for kind in types
        ]
    else:
        # Older callers without issue metadata retain replacement semantics.
        ids = [uuid4() for _ in types]
    async with conn.transaction():
        # A concurrent DELETE cannot see an uncommitted first INSERT. Acquire
        # the lock in a separate statement so READ COMMITTED refreshes the snapshot.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
            json.dumps(["weather_signals", tenant_id, field_id]),
        )
        if issued is not None:
            if reader is not None:
                # Fields retain their normal tenant policy. This is a separate
                # restricted reader in split mode, a savepoint in legacy mode.
                async with reader.transaction():
                    await reader.execute(
                        "SELECT set_config('app.current_tenant', $1, true)", tenant_id
                    )
                    latest = await reader.fetchrow(_LATEST_ISSUE_SQL, tenant_id, field_id)
                if not latest or latest["time"] != issued:
                    return None
                if latest["same_boundary"] is not True:
                    # Do not keep live signals for an old or deleted boundary.
                    await conn.execute(
                        _DELETE_CURRENT_SQL, tenant_id, field_id, [], [], True, None, [], None
                    )
                    return None
                # A projection can be replaced while this batch waits for the
                # lock. Never let the old snapshot retire the new signals.
                if latest["field_geometry_version"] != overlay.get(
                    "field_geometry_version"
                ) or latest["forecast_source"] != overlay.get("forecast_source"):
                    return None
            elif not await conn.fetchval(
                "SELECT $1::timestamptz <= statement_timestamp() AND "
                "$1 > statement_timestamp() - INTERVAL '1 hour'",
                issued,
            ):
                return 0
        # No measurements for one hazard are not evidence that it ended.
        # Keep the original expiry and never carry a warning across boundaries.
        version = overlay.get("field_geometry_version")
        unknown = [
            kind
            for kind, metric in (
                ("frost_imminent", "frost_evaluable_hours"),
                ("heat_stress", "heat_evaluable_hours"),
            )
            if issued is not None and (overlay.get(metric) or 0) <= 0
        ]
        await conn.execute(
            _DELETE_CURRENT_SQL,
            tenant_id,
            field_id,
            types,
            ids,
            issued is not None,
            None,
            unknown,
            str(version) if version is not None else None,
        )
        for s, signal_id in zip(signals, ids, strict=True):
            payload = {**s["payload"], "producer": "weather-signal-engine"}
            if issued is not None:
                payload["forecast_issued_at"] = issued.astimezone(UTC).isoformat()
                payload["forecast_source"] = overlay.get("forecast_source")
                payload["field_geometry_version"] = overlay.get("field_geometry_version")
            await conn.execute(
                _INSERT_SIGNAL_SQL,
                s["tenant_id"],
                s["field_id"],
                s["signal_type"],
                s["confidence_score"],
                str(SIGNAL_TTL_HOURS),
                json.dumps(payload),
                issued,
                signal_id,
            )
    return len(signals)


async def _write_scoped(writer_pool, overlay, *, reader=None):
    """Use a separate transaction per field. A writer failure must never retry as jobs."""
    async with writer_pool.acquire() as writer, writer.transaction():
        await writer.execute(
            "SELECT set_config('app.current_tenant', $1, true)", str(overlay["tenant_id"])
        )
        return await process_overlay(writer, overlay, reader=reader)


async def _retire_old_boundary(reader, writer_pool, row):
    """No new forecast. Retire only this field's obsolete signals, never produce any."""
    tenant, field = str(row["tenant_id"]), row["field_id"]
    async with reader.transaction():
        await reader.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
        version = await reader.fetchval(
            "SELECT geometry_version FROM fields WHERE tenant_id=$1 AND field_id=$2", tenant, field
        )
    if version is not None and version == row["field_geometry_version"]:
        return

    async def retire(conn):
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                json.dumps(["weather_signals", tenant, field]),
            )
            await conn.execute(
                _DELETE_CURRENT_SQL, tenant, field, [], [], True, row["time"], [], None
            )

    if writer_pool is None:
        await retire(reader)
    else:
        async with writer_pool.acquire() as writer:
            await retire(writer)


async def run_cycle(pool, writer_pool=None) -> CycleReport:
    """دورة واحدة: يجلب أحدث التراكبات الطازجة ويولّد إشاراتها. يُرجِع حالتها المُسمّاة.

    **لا تراكب طازجاً ≠ لا خطر.** حين يعود الاستعلامُ فارغاً يُسأل الجدولُ عن أحدث صفٍّ
    فيه، فتُفرَّق «لا بيانات قطّ» عن «بيانات بائتة» — ولا تخرج الدورةُ عدداً صفريّاً صامتاً.

    **الحراسةُ لكلّ صفٍّ لا للدورة:** حقلٌ واحدٌ ببياناتٍ فاسدة كان يرفع استثناءً
    يخرج من الحلقة كلِّها، فتبقى **بقيّةُ الحقول بلا إشارات** حتّى الدورة التالية —
    وعقوبةُ صفٍّ واحدٍ تقع على كلّ مستأجرٍ في الدفعة. والسجلُّ كان يقول «تعذّرت
    دورة توليد الإشارات» بلا اسم الحقل الجاني، فيتكرّر العطلُ كلَّ دورةٍ بلا مَقود.

    ولا يُبتلَع الفشل: كلُّ إخفاقٍ يُسجَّل باسم مستأجره وحقله، والعددُ يُرفَع في
    نهاية الدورة — فصمتُ السجلّ يعني نجاحاً لا ابتلاعاً.
    """
    total = 0
    failed = 0
    unevaluable = 0
    newest = None
    async with pool.acquire() as conn:
        rows = await conn.fetch(_RECENT_OVERLAYS_SQL)
        overlays = []
        for row in rows:
            if not row.get("cleanup_only"):
                overlays.append(row)
                continue
            if row["field_geometry_version"] is not None:
                try:
                    await _retire_old_boundary(conn, writer_pool, row)
                except Exception as exc:
                    failed += 1
                    log.warning("Boundary cleanup failed: %s", type(exc).__name__)
        if not overlays:
            newest = await conn.fetchval(_NEWEST_OVERLAY_SQL)
        for ov in overlays:
            if not is_evaluable(ov):
                unevaluable += 1
                continue
            try:
                if writer_pool is None:
                    count = await process_overlay(conn, ov, reader=conn)
                else:
                    count = await _write_scoped(writer_pool, ov, reader=conn)
                if count is None:
                    unevaluable += 1
                else:
                    total += count
            except Exception as exc:  # noqa: BLE001 — صفٌّ واحدٌ لا يُسقِط الدفعة
                failed += 1
                log.warning(
                    "تعذّرت إشاراتُ الحقل tenant=%s field=%s: %s",
                    ov["tenant_id"],
                    ov["field_id"],
                    exc,
                )
    if failed:
        log.warning("دورة الإشارات: %s حقلاً أخفق من %s", failed, len(overlays))
    return classify_cycle(
        overlays=len(overlays),
        signals=total,
        failed=failed,
        unevaluable=unevaluable,
        newest_overlay_at=newest,
    )


async def run() -> None:
    if not JOBS_DSN:
        log.error("JOBS_DATABASE_URL/DATABASE_URL غير مضبوط — المحرّك معطّل")
        return
    # RESTART-POLICY-BYPASSES-DEPENDS-ON-HEALTH-01: إعادة restart لا تنتظر Postgres.
    # A DSN parameter must not weaken the TLS mode set by Compose.
    tls = "verify-full" if os.getenv("PGSSLMODE") == "verify-full" else None
    pool = await retry_startup_connect(
        asyncpg.create_pool, JOBS_DSN, statement_cache_size=0, min_size=1, max_size=4, ssl=tls
    )
    async with AsyncExitStack() as stack:
        stack.push_async_callback(pool.close)
        writer_pool = None
        writer_dsn = os.getenv("WEATHER_SIGNAL_WRITER_DATABASE_URL")
        if writer_dsn is not None:
            if not writer_dsn.strip() or writer_dsn == JOBS_DSN:
                raise ValueError("A distinct weather signal writer is required")
            writer_pool = await retry_startup_connect(
                asyncpg.create_pool,
                writer_dsn,
                statement_cache_size=0,
                min_size=1,
                max_size=2,
                ssl=tls,
            )
            stack.push_async_callback(writer_pool.close)
            await verify_role_split(pool, writer_pool)
        else:
            log.warning("Legacy jobs writer active for weather_signals")
        await _serve(pool, writer_pool)


async def verify_role_split(reader, writer):
    """Check effective permissions before publishing readiness in split mode.

    The reader's own privileges are not the whole story: a reader that is a MEMBER of the
    writer role (even NOINHERIT) can ``SET ROLE`` to it and write weather_signals. So each
    side also reports every role it is a member of (``pg_has_role(..., 'MEMBER')`` covers
    direct, indirect, INHERIT and SET-only memberships), and the reader must not be one of
    the writer's members. The same holds for any role the reader belongs to: a NOINHERIT
    member of a privilege group (or of the table owner) can ``SET ROLE`` to it, so
    ``can_mutate`` and ``bypass`` are measured over every role the principal is a member of,
    itself included."""
    query = """
        SELECT current_user AS principal,
               ARRAY(SELECT m.rolname::text FROM pg_roles m
                     WHERE m.rolname <> current_user
                       AND pg_has_role(current_user, m.oid, 'MEMBER')) AS memberships,
               ROW(current_database(), inet_server_addr(), inet_server_port(),
                   'weather_signals'::regclass::oid) AS destination,
               EXISTS(SELECT 1 FROM pg_roles g
                      WHERE pg_has_role(current_user, g.oid, 'MEMBER')
                        AND (has_any_column_privilege(g.oid, 'weather_signals', 'INSERT')
                             OR has_any_column_privilege(g.oid, 'weather_signals', 'UPDATE')
                             OR has_table_privilege(g.oid, 'weather_signals', 'DELETE,TRUNCATE')
                             -- Ownership is not a grant: an owner that revoked its own
                             -- privileges is invisible to has_*_privilege yet can re-grant
                             -- them, so membership in the owner counts as a write path.
                             OR g.oid = (SELECT c.relowner FROM pg_class c
                                         WHERE c.oid = 'weather_signals'::regclass)))
                 AS can_mutate,
               has_table_privilege('weather_signals','INSERT')
                 AND has_table_privilege('weather_signals','DELETE')
                 AND has_table_privilege('weather_signals','SELECT') AS can_replace,
               EXISTS(SELECT 1 FROM pg_roles g
                      WHERE pg_has_role(current_user, g.oid, 'MEMBER')
                        AND (g.rolsuper OR g.rolbypassrls)) AS bypass
        FROM pg_roles WHERE rolname=current_user
    """
    source, target = await reader.fetchrow(query), await writer.fetchrow(query)
    if (
        source["principal"] == target["principal"]
        or target["principal"] in source["memberships"]
        or source["destination"] != target["destination"]
        or source["can_mutate"]
        or source["bypass"]
        or not target["can_replace"]
        or target["bypass"]
    ):
        raise RuntimeError("Weather signal reader/writer separation failed")


async def _serve(pool, writer_pool) -> None:
    _touch_worker_file(READY_FILE)
    _touch_worker_file(HEARTBEAT_FILE)
    log.info("✓ weather-signal-engine بدأ — دورة كلّ %ss", INTERVAL_SEC)
    previous_state: str | None = None
    while True:
        try:
            report = await run_cycle(pool, writer_pool)
            # النبضةُ تشهد لحياة العامل لا لوجود بيانات؛ الحالةُ في السجلّ تقول الثاني.
            _touch_worker_file(HEARTBEAT_FILE)
            level, msg = describe_cycle(report, previous_state)
            log.log(level, msg)
            previous_state = report.state
        except Exception as e:  # noqa: BLE001 — فشل دورة واحدة لا يُسقِط الحلقة
            log.warning("تعذّرت دورة توليد الإشارات: %s", e)
        await asyncio.sleep(INTERVAL_SEC)


if __name__ == "__main__":
    asyncio.run(run())
