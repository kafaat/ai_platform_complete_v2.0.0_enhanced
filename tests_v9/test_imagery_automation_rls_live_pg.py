"""سياسةُ RLS على `imagery_automation_fields` — على القاعدة الحقيقيّة بعد الهجرات.

**الفجوةُ التي يسدّها:** `test_rls_tenant_isolation_live_pg.py` يُعلن حدَّه صراحةً —
يُنشئ جدولَه وسياستَه بنفسه، فيُثبِت أنّ **المحرّك يعزل** لا أنّ **سياساتِ الهجرات
صحيحة**. وأربعةُ جداول لها شاهدُها الحيّ، و`imagery_automation_fields` لم يكن لها
شاهد — رغم أنّها الجدولُ الذي وُلد منه عطلٌ صامت مقيس (#1009): المُجدوِل كان يقرؤها
بمسبح التطبيق بلا سياق، والسياسةُ فاشلةٌ-مغلقة، فتُرجِع **صفر صفوف بلا استثناء**
فيُقرأ «لا حقول مُتابَعة» صدقاً.

هنا تُقاس السياسةُ المُهاجَرة نفسُها، لا نسخةٌ منها:

1. **الدورُ مقيَّدٌ فعلاً** (`rolsuper=f` و`rolbypassrls=f`) — تُقاس الأداةُ أوّلاً.
2. **موجب:** بسياق المستأجر A يرى صفَّه.
3. **سالب:** بسياق A لا يرى صفَّ B.
4. **بلا سياق ⇒ صفر** — العطلُ الصامت مُثبَتاً لا موصوفاً: هذا هو سببُ ربط المُجدوِل
   بمسبح المهامّ.
5. **إبطالُ الفراغ:** الصفوفُ موجودةٌ فعلاً (يراها المُدير) — فالصفرُ في ٤ يقيس
   السياسةَ لا جدولاً فارغاً.

الحدُّ المُعلَن: يُقاس جدولٌ واحد. ولا يدّعي أنّ كلّ جداول الهجرة معزولةٌ صحيحاً.

التشغيل: ``TEST_DATABASE_ADMIN_URL=… TEST_DATABASE_URL=… pytest -m integration``
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.security]

_CERTIFICATION_REQUIRED = os.getenv("IMAGERY_RLS_CERTIFICATION_REQUIRED") == "1"

# مراجعة #1014: `importorskip` قبل قراءة العَلَم كان يجعل غيابَ `asyncpg` على مُشغِّل الشهادة
# تخطّياً أخضرَ للوحدة كلّها — فالبوّابةُ تُعلِن شهادةً ولم تقِس شيئاً. النمطُ نفسُه في
# `test_irr_f01_reservation_live_pg.py`: تحت العَلَم يُرفَع خطأُ الاستيراد لا يُتخطّى.
try:
    import asyncpg
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg", reason="asyncpg غير مثبّت")

_ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL") or ""
_APP_DSN = os.getenv("TEST_DATABASE_URL") or ""

_TABLE = "public.imagery_automation_fields"
_TENANT_A = "aaaaaaaa-0000-4000-8000-00000000000a"
_TENANT_B = "bbbbbbbb-0000-4000-8000-00000000000b"

if not (_ADMIN_DSN and _APP_DSN) and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        "IMAGERY_RLS_CERTIFICATION_REQUIRED=1 بلا TEST_DATABASE_ADMIN_URL وTEST_DATABASE_URL — "
        "الوظيفةُ تُعلِن شهادةً ولا قاعدةَ تشهد عليها."
    )

pytestmark.append(
    pytest.mark.skipif(
        not (_ADMIN_DSN and _APP_DSN),
        reason="يحتاج TEST_DATABASE_ADMIN_URL وTEST_DATABASE_URL — قاعدةً حيّة ودوراً مقيَّداً",
    )
)


def _field_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


async def _seed(admin, field_a: str, field_b: str) -> None:
    await admin.execute(
        f"INSERT INTO {_TABLE} (field_id, tenant_id, bbox_west, bbox_south, bbox_east, bbox_north)"
        " VALUES ($1,$2::uuid,44,15,45,16), ($3,$4::uuid,44,15,45,16)"
        " ON CONFLICT (field_id) DO NOTHING",
        field_a,
        _TENANT_A,
        field_b,
        _TENANT_B,
    )


async def _visible(conn, field_id: str) -> bool:
    return bool(
        await conn.fetchval(f"SELECT EXISTS(SELECT 1 FROM {_TABLE} WHERE field_id=$1)", field_id)
    )


@pytest.mark.asyncio
async def test_migrated_policy_isolates_and_returns_zero_without_context():
    admin = await asyncpg.connect(_ADMIN_DSN)
    app = await asyncpg.connect(_APP_DSN)
    field_a, field_b = _field_id("rls-a"), _field_id("rls-b")
    try:
        # (١) تُقاس الأداةُ قبل أن يُقاس بها: دورٌ خارق يتجاوز RLS بحكم المحرّك،
        # فلو مُرِّر DSN خارق لبدا كلُّ ما بعده بلا معنًى.
        role = await app.fetchval("SELECT current_user")
        privileges = await admin.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=$1", role
        )
        assert privileges is not None, f"الدور {role} غير موجود في pg_roles"
        assert not privileges["rolsuper"], f"الدور {role} خارق ⇒ يتجاوز RLS فلا يقيس شيئاً"
        assert not privileges["rolbypassrls"], f"الدور {role} يحمل BYPASSRLS"

        enabled = await admin.fetchrow(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid=$1::regclass",
            _TABLE,
        )
        assert enabled["relrowsecurity"], "RLS غير مُفعَّلة على الجدول بعد الهجرات"
        assert enabled["relforcerowsecurity"], "FORCE غائبة ⇒ المالكُ يتجاوز السياسة"

        await _seed(admin, field_a, field_b)
        # (٥) إبطالُ الفراغ: الصفّان موجودان فعلاً كما يراهما المُدير.
        assert await _visible(admin, field_a) and await _visible(admin, field_b)

        # (٢) و(٣): بسياق A يرى صفَّه ولا يرى صفَّ B.
        await app.execute("SELECT set_config('app.current_tenant', $1, false)", _TENANT_A)
        assert await _visible(app, field_a), "المستأجر لا يرى صفَّه ⇒ عمًى تامّ لا عزل"
        assert not await _visible(app, field_b), "تسريبٌ عبر المستأجرين"

        # (٤) بلا سياق ⇒ صفر صفوف **بلا استثناء**: العطلُ الصامت الذي أُغلق في #1009.
        #
        # **على اتّصالٍ جديد لا بـ`set_config('', …)` ولا بـ`RESET`** (مراجعة #1014
        # المكتومة). الفرقُ مقيسٌ على PostgreSQL 16 لا مُستنتَج:
        #
        #   غيرُ مضبوط  · `current_setting(name, true)`  ⇒ NULL
        #   غيرُ مضبوط  · `current_setting(name, false)` ⇒ **يرفع** unrecognized parameter
        #   مضبوطٌ فارغ · كلتا الصيغتين                  ⇒ سلسلةٌ فارغة بلا خطأ
        #
        # فضبطُه فارغاً يُنشئ حالةً **مختلفة** عن حالة المُجدوِل الحقيقيّة، وانحدارُ
        # السياسة من الصيغة المتساهلة إلى الصارمة كان يمرّ على هذا الشاهد بينما
        # القراءةُ الحيّة **تفشل بخطأ** لا تُرجِع صفراً. و`RESET` لا يكفي أيضاً:
        # قِيس أنّه يترك المُعامل مُعرَّفاً فارغاً. الاتّصالُ الجديد وحده يُعيد الغياب.
        fresh = await asyncpg.connect(_APP_DSN)
        try:
            with pytest.raises(asyncpg.exceptions.UndefinedObjectError):
                await fresh.fetchval("SELECT current_setting('app.current_tenant', false)")
            assert (
                await fresh.fetchval("SELECT current_setting('app.current_tenant', true)") is None
            )
            assert not await _visible(fresh, field_a)
            assert not await _visible(fresh, field_b)
            assert await fresh.fetchval(f"SELECT count(*) FROM {_TABLE}") == 0, (
                "قراءةٌ عابرةٌ للمستأجرين بلا سياق تُرجِع صفراً صامتاً — ولذلك يلزم دورٌ خدميّ"
            )
        finally:
            await fresh.close()
    finally:
        await app.close()
        try:
            await admin.execute(
                f"DELETE FROM {_TABLE} WHERE field_id = ANY($1::text[])", [field_a, field_b]
            )
        finally:
            await admin.close()


@pytest.mark.asyncio
async def test_snapshot_conflicts_preserve_new_geometry_and_newer_worker_state(monkeypatch):
    """Only the guarded owner function can advance state for this restricted role."""
    role = f"imagery_revision_{uuid.uuid4().hex[:12]}"
    field_id = _field_id("imagery-snapshot")
    admin = await asyncpg.connect(_ADMIN_DSN)
    worker_a = await asyncpg.connect(_ADMIN_DSN)
    worker_b = await asyncpg.connect(_ADMIN_DSN)
    pool = None
    func = (
        "public.write_imagery_tracking_snapshot("
        "$1::varchar,$2::text::uuid,$3::bigint,$4::bigint,$5::float8[],"
        "$6::varchar,$7::date,$8::varchar,$9::int4,$10::int4)"
    )

    def geometry(west):
        import json

        return json.dumps(
            {
                "type": "Polygon",
                "coordinates": [
                    [
                        [west, 15],
                        [west + 0.001, 15],
                        [west + 0.001, 15.001],
                        [west, 15.001],
                        [west, 15],
                    ]
                ],
            }
        )

    async def save(conn, version, revision, west, scene, captured, job, count):
        return await conn.fetchval(
            f"SELECT {func}",
            field_id,
            _TENANT_A,
            version,
            revision,
            [west, 15, west + 0.001, 15.001],
            scene,
            captured,
            job,
            count,
            0,
        )

    try:
        await admin.execute(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOBYPASSRLS")
        await admin.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
        await admin.execute(
            f"GRANT SELECT ON fields, field_geometry_history, imagery_automation_fields TO {role}"
        )
        # As the platform's own role has it: the projection is read FOR SHARE of the field.
        await admin.execute(f"GRANT UPDATE ON fields TO {role}")
        await admin.execute(
            "GRANT EXECUTE ON FUNCTION public.write_imagery_tracking_snapshot("
            "varchar, uuid, bigint, bigint, double precision[], varchar, date, varchar, integer, integer)"
            f" TO {role}"
        )
        await admin.execute(f"GRANT sahool_r27_call_platform TO {role}")
        version = await admin.fetchval(
            "INSERT INTO fields (field_id, name, tenant_id, geometry) "
            "VALUES ($1,$1,$2::uuid,$3) RETURNING geometry_version",
            field_id,
            _TENANT_A,
            geometry(44),
        )
        for worker in (worker_a, worker_b):
            await worker.execute(f"SET ROLE {role}")
            await worker.execute("SELECT set_config('app.current_tenant', $1, false)", _TENANT_A)
            assert not await worker.fetchval(
                "SELECT has_table_privilege(current_user, $1, 'UPDATE')", _TABLE
            )

        initial = await save(worker_a, version, None, 44, None, None, None, 0)
        assert initial is not None
        updated = await admin.fetchval(
            "UPDATE fields SET geometry=$2 WHERE field_id=$1 RETURNING geometry_version",
            field_id,
            geometry(45),
        )
        assert updated > version
        seen = await save(worker_b, updated, initial, 45, None, None, None, 0)
        assert seen is not None and seen != initial

        from datetime import date

        assert (
            await save(worker_a, version, initial, 44, "old-geometry", date(2026, 12, 1), None, 1)
            is None
        )
        assert (
            await save(worker_b, updated, seen, 45, "scene-b", date(2026, 12, 7), "manual-new", 2)
            is not None
        )
        assert (
            await save(worker_a, updated, seen, 45, "scene-a", date(2026, 12, 1), None, 1) is None
        )
        stored = await admin.fetchrow(
            f"SELECT bbox_west, last_image_id, last_image_date, last_indicator_job, new_images_found "
            f"FROM {_TABLE} WHERE field_id=$1",
            field_id,
        )
        assert tuple(stored) == (45.0, "scene-b", date(2026, 12, 7), "manual-new", 2)

        import asyncio
        import json

        from api import imagery_automation as imagery
        from api.gis_geometry_guard import guard_field_geometry

        async def set_worker_scope(conn):
            await conn.execute(f"SET ROLE {role}")
            await conn.execute("SELECT set_config('app.current_tenant', $1, false)", _TENANT_A)

        pool = await asyncpg.create_pool(_ADMIN_DSN, setup=set_worker_scope, min_size=0)
        a, b = imagery.ImageryAutomation(), imagery.ImageryAutomation()
        a.set_pool(pool)
        b.set_pool(pool)
        started, release = asyncio.Event(), asyncio.Event()

        async def provider(_field_id, *, tenant_id, payload):
            west = payload["bbox"][0]
            if west == 45:
                started.set()
                await release.wait()
            return {"available": True, "queued": True, "job_id": f"job-{int(west)}"}

        async def launch(worker, west):
            guarded = guard_field_geometry(json.loads(geometry(west)))
            return await worker.trigger_field_imagery_processing(
                field_id=field_id, tenant_id=_TENANT_A, bbox=guarded.bbox, geometry=guarded.geometry
            )

        monkeypatch.setattr(imagery, "process_field_cdse", provider)
        old = asyncio.create_task(launch(a, 45))
        try:
            await asyncio.wait_for(started.wait(), timeout=4)
            await admin.execute(
                "UPDATE fields SET geometry=$2 WHERE field_id=$1", field_id, geometry(46)
            )
            assert (await launch(b, 46))["queued"]
        finally:
            release.set()
            old_result = await old
        assert old_result["error"] == "imagery_tracking_conflict" and not old_result["queued"]
        assert (
            await admin.fetchval(
                f"SELECT last_indicator_job FROM {_TABLE} WHERE field_id=$1", field_id
            )
            == "job-46"
        )

        await admin.execute(
            "UPDATE fields SET geometry=$2 WHERE field_id=$1", field_id, geometry(47)
        )
        real_persist = b._persist_field
        calls = []
        searched = []

        async def temporary_outage(snapshot):
            calls.append(snapshot.bbox[0])
            if len(calls) == 1:
                return False
            return await real_persist(snapshot)

        async def search(**kwargs):
            searched.append(kwargs["bbox"][0])
            return {"items": []}

        monkeypatch.setattr(b, "_persist_field", temporary_outage)
        monkeypatch.setattr(imagery, "search_imagery_scenes", search)
        assert (await b.scan_all())["failed"] == 1
        assert searched == []
        assert (await b.scan_all())["failed"] == 0
        assert searched == [47.0]
        assert (
            await admin.fetchval(f"SELECT bbox_west FROM {_TABLE} WHERE field_id=$1", field_id)
            == 47.0
        )

        monkeypatch.setattr(b, "_persist_field", real_persist)
        started.clear()
        release.clear()
        launches = []
        selected = {
            47.0: ("scene-old", "2026-12-08"),
            48.0: ("scene-new", "2026-12-09"),
        }

        async def search_with_raster(**kwargs):
            scene_id, captured = selected[kwargs["bbox"][0]]
            return {
                "items": [
                    {
                        "id": scene_id,
                        "datetime": captured,
                        "raster_url": "https://example.invalid/synthetic.tif",
                    }
                ]
            }

        async def raster_batch(*, tenant_id, payload):
            scene = payload["scene_id"]
            launches.append(scene)
            if scene == "scene-old":
                started.set()
                await release.wait()
            return {"status": "completed", "job_id": scene}

        async def raster_result(job_id, *, tenant_id):
            value = 0.2 if job_id.startswith("scene-old_") else 0.8
            if job_id.startswith("scene-retry_"):
                value = 0.6
            return {"stats": {"mean": value, "valid_pixels": 10}, "evidence": {"sufficient": True}}

        async def stored_measurements():
            return await admin.fetchrow(
                f"SELECT last_image_id, new_images_found, last_ndvi_mean, last_ndmi_mean, "
                f"last_msi_mean FROM {_TABLE} WHERE field_id=$1",
                field_id,
            )

        monkeypatch.setattr(imagery, "search_imagery_scenes", search_with_raster)
        monkeypatch.setattr(imagery, "process_indicator_batch", raster_batch)
        monkeypatch.setattr(imagery, "get_job_result", raster_result)
        delayed = asyncio.create_task(a.scan_all())
        try:
            await asyncio.wait_for(started.wait(), timeout=4)
            await admin.execute(
                "UPDATE fields SET geometry=$2 WHERE field_id=$1", field_id, geometry(48)
            )
            assert (await b.scan_all())["new_images"] == 1
        finally:
            release.set()
            delayed_result = await delayed

        assert delayed_result["new_images"] == 0 and delayed_result["failed"] == 1
        before = await stored_measurements()
        assert before["last_image_id"] == "scene-new"
        assert tuple(
            before[key] for key in ("last_ndvi_mean", "last_ndmi_mean", "last_msi_mean")
        ) == pytest.approx((0.8, 0.8, 0.8))

        selected[48.0] = ("scene-retry", "2026-12-10")
        write_indicators = b._write_indicators

        async def fail_after_metric_writes(conn, snapshot):
            await write_indicators(conn, snapshot)
            raise RuntimeError("synthetic failure before commit")

        monkeypatch.setattr(b, "_write_indicators", fail_after_metric_writes)
        assert (await b.scan_all())["new_images"] == 0
        assert await stored_measurements() == before
        monkeypatch.setattr(b, "_write_indicators", write_indicators)
        assert (await b.scan_all())["new_images"] == 1
        after = await stored_measurements()
        assert after["last_image_id"] == "scene-retry"
        assert after["new_images_found"] == before["new_images_found"] + 1
        assert after["last_ndvi_mean"] == pytest.approx(0.6)
        assert launches == ["scene-old", "scene-new", "scene-retry"]

        await admin.execute(
            "UPDATE fields SET geometry=$2 WHERE field_id=$1", field_id, geometry(49)
        )
        monkeypatch.setattr(imagery, "search_imagery_scenes", search)
        assert (await b.scan_all())["failed"] == 0
        reset = await stored_measurements()
        assert tuple(
            reset[key]
            for key in ("last_image_id", "last_ndvi_mean", "last_ndmi_mean", "last_msi_mean")
        ) == (None, None, None, None)
    finally:
        if pool is not None:
            await pool.close()
        await worker_a.close()
        await worker_b.close()
        try:
            await admin.execute(f"DELETE FROM {_TABLE} WHERE field_id=$1", field_id)
            await admin.execute("DELETE FROM fields WHERE field_id=$1", field_id)
            await admin.execute(f"DROP OWNED BY {role}")
            await admin.execute(f"DROP ROLE {role}")
        finally:
            await admin.close()


@pytest.mark.asyncio
async def test_the_daily_scan_stores_the_newest_approved_values_of_raster(monkeypatch):
    """The catalogue search only discovers scenes, so nothing stored a field's NDVI, NDMI or MSI.

    The restricted role is the platform's own: it reads the row and writes through the owner
    functions alone.
    """
    from datetime import date, timedelta

    from api import imagery_automation as imagery
    from api import raster_service_client as client
    from fastapi import HTTPException

    role = f"imagery_means_{uuid.uuid4().hex[:12]}"
    field_id = _field_id("imagery-means")
    admin = await asyncpg.connect(_ADMIN_DSN)
    pool = None
    square = "[[[44,15],[44.001,15],[44.001,15.001],[44,15.001],[44,15]]]"
    #: Raster's NDVI images by day (``None``: read and not approved), or what it answers instead.
    ndvi: dict[date, dict | None] = {}
    shown: dict[str, object] = {}
    asked_days: list[tuple] = []
    #: Days whose image is being published again, or could not be: no absence is proven there.
    unpublished: set[date] = set()

    def ago(days):
        return date.today() - timedelta(days=days)

    def point(mean, *, revision=1):
        return {"mean": mean, "quality_gate_passed": True, "geometry_revision": revision}

    def image(mean, day, *, revision=1, passed=True, index="ndmi", of=field_id):
        return {
            "real_data": True,
            "field_id": of,
            "index": index,
            "grid": [[mean, mean], [mean, mean]],
            "stats": {"mean": mean},
            "grid_identity": {"geometry_revision": revision},
            "indicator_product": {
                "quality_gate_passed": passed,
                "estimated": False,
                "provenance": {"acquisition_datetime": f"{day}T08:00:00Z"},
            },
        }

    async def raster(path, *, tenant_id, params, timeout_s):
        assert tenant_id == _TENANT_A
        answer = shown.get(params["index"])
        if "before" not in params:
            answer = answer or shown.get("window")
        if path == f"/v1/fields/{field_id}/timeseries" and answer is None:
            assert (params["validated_ndvi"], params["latest"]) == ("true", 1)
            since, before = params["since"], params.get("before") or "9999"
            asked_days.append((since, before))
            days = [d for d in sorted(ndvi) if since <= d.isoformat() < before and ndvi[d]]
            points = [{"datetime": d.isoformat(), **ndvi[d]} for d in days[-1:]]
            waits = any(since <= d.isoformat() < before for d in unpublished)
            return {
                "field_id": field_id,
                "index": "ndvi",
                "points": points,
                **(
                    {}
                    if points
                    else {
                        "absence_confirmed": not waits,
                        "query_window": {"since": since, "before": params.get("before", "")},
                    }
                ),
            }
        assert path.endswith("/timeseries" if params["index"] == "ndvi" else "/indicator-grid")
        answer = answer or HTTPException(status_code=424)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def nothing_found(**_kwargs):
        return {"items": []}

    async def scan():
        return (await worker.scan_all())["values_saved"]

    async def stored():
        return tuple(
            await admin.fetchrow(
                "SELECT last_ndvi_mean, last_ndvi_date, last_ndmi_mean, last_ndmi_date,"
                f" last_msi_mean, last_msi_date FROM {_TABLE} WHERE field_id=$1",
                field_id,
            )
        )

    monkeypatch.setattr(client, "raster_get_json", raster)
    monkeypatch.setattr(imagery, "search_imagery_scenes", nothing_found)
    try:
        await admin.execute(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOBYPASSRLS")
        await admin.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
        await admin.execute(f"GRANT SELECT, UPDATE ON fields TO {role}")
        await admin.execute(f"GRANT SELECT ON field_geometry_history, {_TABLE} TO {role}")
        await admin.execute(f"GRANT sahool_r27_call_platform TO {role}")
        await admin.execute(
            "GRANT EXECUTE ON FUNCTION public.write_imagery_tracking_snapshot(varchar, uuid,"
            " bigint, bigint, double precision[], varchar, date, varchar, integer, integer)"
            f" TO {role}"
        )
        await admin.execute(
            "INSERT INTO fields (field_id, name, tenant_id, geometry) VALUES ($1,$1,$2::uuid,$3)",
            field_id,
            _TENANT_A,
            f'{{"type":"Polygon","coordinates":{square}}}',
        )
        history = (
            "INSERT INTO field_geometry_history (tenant_id, field_id, revision, geometry)"
            " VALUES ($1::uuid,$2,$3,$4)"
        )
        polygon = f'{{"type":"Polygon","coordinates":{square}}}'
        await admin.execute(history, _TENANT_A, field_id, 1, polygon)
        await admin.execute(
            f"INSERT INTO {_TABLE} (field_id, tenant_id, geometry_version, bbox_west, bbox_south,"
            " bbox_east, bbox_north, last_image_date)"
            " SELECT field_id, tenant_id, geometry_version, 44, 15, 44.001, 15.001, current_date"
            " FROM fields WHERE field_id=$1",
            field_id,
        )

        async def as_worker(conn):
            await conn.execute(f"SET ROLE {role}")
            await conn.execute("SELECT set_config('app.current_tenant', $1, false)", _TENANT_A)

        pool = await asyncpg.create_pool(_ADMIN_DSN, setup=as_worker, min_size=0)
        worker = imagery.ImageryAutomation()
        worker.set_pool(pool)

        # Nothing processed yet: an unknown value, not a failure.
        assert await scan() == 0
        assert await stored() == (None,) * 6

        # Each index keeps the day of its own image; one that cannot be read leaves the others.
        ndvi[ago(9)] = point(0.6)
        shown["ndmi"] = image(0.2, ago(11))
        shown["msi"] = HTTPException(status_code=502)
        assert await scan() == 1
        first = (0.6, ago(9), 0.2, ago(11), None, None)
        assert await stored() == first
        assert await scan() == 0, "an unchanged value was written again"

        # No answer that leaves the question open takes the value away.
        said = {"field_id": field_id, "index": "ndvi"}
        # A real absence for the adjacent day, including an empty archive, must
        # never clear this row. A matching echo cannot excuse foreign dates.
        stored_day = {"since": ago(9).isoformat(), "before": ago(8).isoformat()}
        other_day = {"since": ago(8).isoformat(), "before": ago(7).isoformat()}
        absent = {**said, "points": [], "absence_confirmed": True}
        for unproven in (
            absent,
            {**absent, "query_window": other_day, "requested_dates": []},
            {**absent, "query_window": stored_day, "requested_dates": [ago(8).isoformat()]},
            {**absent, "query_window": stored_day, "window": {"from": ago(10).isoformat()}},
            HTTPException(503, "raster_lookup_failed"),
            HTTPException(503, "raster_image_unreadable"),
            HTTPException(424),
            {**said, "points": []},  # an older raster cannot tell a fault from an absence
            {**said, "points": [], "absence_confirmed": False},
            {**said, "points": [], "absence_confirmed": True, "field_id": "another"},
            {**said, "points": [], "absence_confirmed": True, "index": "ndre"},
            {**said, "points": None, "absence_confirmed": True},
            {**said, "points": [{**point(0.1), "datetime": ago(1).isoformat()}] * 2},
            {**said, "points": [{"mean": 0.1, "datetime": ago(1).isoformat()}]},
            {**said, "points": [{**point(None), "datetime": ago(1).isoformat()}]},
            {**said, "points": [{**point(0.1), "datetime": ago(40).isoformat()}]},
            {**said, "points": [{**point(0.1), "datetime": ago(-30).isoformat()}]},
            {**said, "points": [{**point(0.1, revision=2), "datetime": ago(1).isoformat()}]},
            {**said, "points": [{**point(0.1, revision=None), "datetime": ago(1).isoformat()}]},
        ):
            shown["ndvi"] = unproven
            assert await scan() == 0, unproven
            assert await stored() == first, unproven
        del shown["ndvi"]
        for refused in (
            image(0.1, ago(12)),  # an older image
            image(0.1, ago(8), passed=False),  # shown, not approved
            image(0.1, ago(8), revision=2),  # cut on another boundary
            image(0.1, ago(8), revision=None),
            image(0.1, ago(8), of="another-field"),
            image(0.1, ago(8), index="ndre"),
            image(0.1, ago(-30)),  # dated ahead: it would keep every real one out until then
            {**image(0.1, ago(8)), "real_data": False},
        ):
            shown["ndmi"] = refused
            assert await scan() == 0, refused
            assert await stored() == first, refused

        # The same image processed again, then a newer one, beside the index that is back.
        ndvi[ago(9)] = point(0.61)
        shown["msi"] = image(0.7, ago(9), index="msi")
        assert await scan() == 1
        moisture = (0.2, ago(11), 0.7, ago(9))
        assert await stored() == (0.61, ago(9), *moisture)
        ndvi[ago(4)] = point(0.65)
        assert await scan() == 1
        assert await stored() == (0.65, ago(4), *moisture)

        # The stored image is processed again: until it is published neither the older one nor
        # "none" takes its place.
        again = ndvi.pop(ago(4))
        unpublished.add(ago(4))
        assert await scan() == 0
        older = ndvi.pop(ago(9))
        assert await scan() == 0
        assert await stored() == (0.65, ago(4), *moisture)
        ndvi |= {ago(4): again, ago(9): older}
        # A value with a newer approved image of this boundary costs one question.
        asked_days.clear()
        assert await scan() == 0
        assert asked_days == [(ago(14).isoformat(), "9999")]
        # An image of another day that waits, or failed, keeps no refused value.
        unpublished = {ago(1), ago(6)}

        # Raster no longer approves the stored image, nor a newer one: the newest it does approve
        # takes its place, older as it is.
        ndvi |= {ago(4): None, ago(2): None}
        assert await scan() == 1
        assert await stored() == (0.61, ago(9), *moisture)

        # A value stored while raster was asked is not the one it refused.
        ndvi[ago(9)] = None

        async def replaced_meanwhile(path, **query):
            answer = await raster(path, **query)
            if path.endswith("/timeseries"):
                await admin.execute(
                    f"UPDATE {_TABLE} SET last_ndvi_mean=0.55, last_ndvi_date=$2 WHERE field_id=$1",
                    field_id,
                    ago(20),
                )
            return answer

        with monkeypatch.context() as busy:
            busy.setattr(client, "raster_get_json", replaced_meanwhile)
            assert await scan() == 0
        assert (await stored())[:2] == (0.55, ago(20))

        # A value past the age limit is asked about on its own day, and stays while approved.
        ndvi[ago(20)] = point(0.55)
        asked_days.clear()
        assert await scan() == 0
        assert asked_days == [
            (ago(14).isoformat(), "9999"),
            (ago(20).isoformat(), ago(19).isoformat()),
        ]
        # With no approved image left NDVI is unknown again.
        ndvi[ago(20)] = None
        assert await scan() == 1
        assert await stored() == (None, None, *moisture)
        assert await scan() == 0
        ndvi[ago(3)] = point(0.6)
        assert await scan() == 1
        # Nor does one that raster cannot read, or that was cut on another boundary.
        value = "UPDATE imagery_automation_fields SET last_ndvi_mean=0.6, last_ndvi_date=$2"
        value += " WHERE field_id=$1"
        shown["window"] = HTTPException(503, "raster_image_unreadable")
        assert await scan() == 0, "the stored day is still approved"
        assert (await stored())[:2] == (0.6, ago(3))
        ndvi[ago(3)] = None
        assert await scan() == 1
        assert await stored() == (None, None, *moisture)
        del shown["window"]
        for revision in (None, 2):
            await admin.execute(value, field_id, ago(3))
            ndvi[ago(1)] = point(0.9, revision=revision)
            assert await scan() == 1, revision
            assert await stored() == (None, None, *moisture), revision
        ndvi[ago(1)] = None
        # A value without a day goes only when nothing in the window is on its way.
        await admin.execute(value, field_id, None)
        assert await scan() == 0
        assert (await stored())[:2] == (0.6, None)
        unpublished.clear()
        assert await scan() == 1
        assert await stored() == (None, None, *moisture)

        # Two workers: the one that comes later finds what the other stored.
        ndvi[ago(3)] = point(0.7)
        async with admin.transaction():
            await admin.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                f"imagery-means:{_TENANT_A}:{field_id}",
            )
            waiting = asyncio.create_task(scan())
            for _ in range(200):
                if await admin.fetchval(
                    "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND NOT granted"
                ):
                    break
                await asyncio.sleep(0.01)
            else:
                raise AssertionError("the second worker did not wait")
            await admin.execute(
                f"UPDATE {_TABLE} SET last_ndvi_mean=0.8, last_ndvi_date=$2 WHERE field_id=$1",
                field_id,
                ago(1),
            )
        assert await waiting == 0
        assert (await stored())[:2] == (0.8, ago(1))
        ndvi[ago(1)] = point(0.8)

        # Same-day recomputations that completed while a worker was asking raster must win.
        # The answer's acquisition day cannot order two revisions of the same day's value.
        ndvi[ago(1)] = point(0.7)
        shown["ndmi"] = image(0.1, ago(11))
        shown["msi"] = image(0.5, ago(9), index="msi")
        async with admin.transaction():
            await admin.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                f"imagery-means:{_TENANT_A}:{field_id}",
            )
            waiting = asyncio.create_task(scan())
            for _ in range(200):
                if await admin.fetchval(
                    "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND NOT granted"
                ):
                    break
                await asyncio.sleep(0.01)
            else:
                raise AssertionError("the second worker did not wait")
            await admin.execute(
                f"UPDATE {_TABLE} SET last_ndvi_mean=0.82, last_ndmi_mean=0.22,"
                " last_msi_mean=0.72 WHERE field_id=$1",
                field_id,
            )
        assert await waiting == 0
        assert await stored() == (0.82, ago(1), 0.22, ago(11), 0.72, ago(9))
        # Restore the currently approved answer before exercising the boundary race.
        ndvi[ago(1)] = point(0.82)
        shown["ndmi"] = image(0.22, ago(11))
        shown["msi"] = image(0.72, ago(9), index="msi")

        # A figure that is no number is replaced like any other.
        await admin.execute(f"UPDATE {_TABLE} SET last_ndvi_mean='NaN' WHERE field_id=$1", field_id)
        assert await scan() == 1
        assert (await stored())[:2] == (0.82, ago(1))

        # A new scene's own values, computed while another worker stored or withdrew the field's:
        # with raster away afterwards, nothing would correct them.
        scenes = iter(range(9))
        approved = await stored()
        during, redraw, computed = None, False, (0.3, 0.31, 0.32)

        async def one_scene(**_kwargs):
            # Midnight: a later hour is still to come early in the day, and a field whose last
            # capture is ahead of the clock is not due for another scan.
            return {"items": [{"id": f"S2-{next(scenes)}", "datetime": f"{ago(0)}T00:00:00Z"}]}

        async def batch(tracked, _image):
            for index, value in zip(("ndvi", "ndmi", "msi"), computed, strict=True):
                setattr(tracked, f"last_{index}_mean", value)
                setattr(tracked, f"last_{index}_date", ago(0).isoformat())
            if during:
                await admin.execute(f"UPDATE {_TABLE} SET {during} WHERE field_id=$1", field_id)
            if redraw:
                await admin.execute(history, _TENANT_A, field_id, 3, polygon)
            return True

        monkeypatch.setattr(imagery, "search_imagery_scenes", one_scene)
        monkeypatch.setattr(worker, "_trigger_indicators", batch)
        kept_ndvi, kept_shown = dict(ndvi), dict(shown)
        shown |= dict.fromkeys(("ndvi", "ndmi", "msi"), HTTPException(status_code=502))
        during = "last_ndvi_mean=NULL, last_ndvi_date=NULL, last_ndmi_mean=0.9"
        await worker.scan_all(min_hours_since_last_capture=0)
        withdrawn = (None, None, 0.9, approved[3], 0.32, ago(0))
        assert await stored() == withdrawn, "a withdrawn or newer value was written over"
        # A scene older than the stored image gives no value, and the same figure stored
        # meanwhile for another day is a newer one too.
        await admin.execute(
            f"UPDATE {_TABLE} SET last_msi_date=$2, last_msi_mean=0.5 WHERE field_id=$1",
            field_id,
            ago(-1),
        )
        during = f"last_ndmi_date='{ago(1)}'"
        await worker.scan_all(min_hours_since_last_capture=0)
        assert (await stored())[2:] == (0.9, ago(1), 0.5, ago(-1))
        during = None
        await admin.execute(
            f"UPDATE {_TABLE} SET last_msi_date=$2, last_msi_mean=0.4 WHERE field_id=$1",
            field_id,
            ago(1),
        )
        # Nothing changed meanwhile: the scene's values are the field's.
        await worker.scan_all(min_hours_since_last_capture=0)
        assert await stored() == (0.3, ago(0), 0.31, ago(0), 0.32, ago(0))
        monkeypatch.setattr(imagery, "search_imagery_scenes", nothing_found)
        shown.clear()
        shown |= kept_shown
        ndvi.clear()
        ndvi |= kept_ndvi
        await admin.execute(
            f"UPDATE {_TABLE} SET last_ndvi_mean=$2, last_ndvi_date=$3, last_ndmi_mean=$4,"
            " last_ndmi_date=$5, last_msi_mean=$6, last_msi_date=$7 WHERE field_id=$1",
            field_id,
            *approved,
        )

        # A newer boundary: raster's value of the earlier one is not of this field any more.
        await admin.execute(history, _TENANT_A, field_id, 2, polygon)
        ndvi[ago(0)] = point(0.9)
        assert await scan() == 0
        assert (await stored())[:2] == (0.82, ago(1))
        # Nor are a scene's own, when the boundary is redrawn while they are computed.
        kept, redraw = await stored(), True
        shown |= dict.fromkeys(("ndvi", "ndmi", "msi"), HTTPException(status_code=502))
        monkeypatch.setattr(imagery, "search_imagery_scenes", one_scene)
        await worker.scan_all(min_hours_since_last_capture=0)
        assert next(scenes) == 4 and await stored() == kept

        # N22: the scene path must lock before rereading, just like the daily scan.
        # A newer commit between the scene's computation and its write must win.
        async with pool.acquire() as scene, scene.transaction():
            snapshot = imagery.TrackedField(
                field_id=field_id,
                tenant_id=_TENANT_A,
                bbox=[44, 15, 44.001, 15.001],
                means_before=await imagery.read_ndvi_projection_state(scene, _TENANT_A, field_id),
                last_ndvi_mean=0.31,
                last_ndvi_date=ago(1).isoformat(),
            )
            assert snapshot.means_before["last_ndvi_date"] == ago(1)
            async with admin.transaction():
                await imagery._lock_means(admin, snapshot)
                pending = asyncio.create_task(worker._still_current_means(scene, snapshot))
                try:
                    for _ in range(200):
                        if pending.done() or await admin.fetchval(
                            "SELECT pg_backend_pid() = ANY(pg_blocking_pids($1))",
                            scene.get_server_pid(),
                        ):
                            break
                        await asyncio.sleep(0.01)
                    else:
                        pytest.fail("scene neither completed nor waited on the competing writer")
                    await admin.execute(
                        f"UPDATE {_TABLE} SET last_ndvi_mean=0.91, last_ndvi_date=$2"
                        " WHERE field_id=$1",
                        field_id,
                        ago(0),
                    )
                except BaseException:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                    raise
            filtered = await asyncio.wait_for(pending, 5)
            await worker._write_indicators(scene, filtered)
        assert (await stored())[:2] == (0.91, ago(0)), "scene overwrote a newer NDVI"
        assert filtered.last_ndvi_mean is None

        # The whole save is one transaction: the lock is still held when the values are written,
        # and values that cannot be written take the snapshot back with them.
        tracked = worker._tracking_from_row(await worker._read_tracking(field_id, _TENANT_A))
        async with pool.acquire() as scene, scene.transaction():
            await scene.execute("SELECT set_config('app.current_tenant', $1, true)", _TENANT_A)
            tracked.means_before = await imagery.read_ndvi_projection_state(
                scene, _TENANT_A, field_id
            )
        assert tracked.means_before is not None
        tracked.last_ndvi_mean, tracked.last_ndvi_date = 0.44, ago(0).isoformat()
        write, free, broken = worker._write_indicators, [], True

        async def watched(conn, means):
            free.append(
                await admin.fetchval(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))",
                    f"imagery-means:{_TENANT_A}:{field_id}",
                )
            )
            await write(conn, means)
            if broken:
                raise RuntimeError("the write failed")

        monkeypatch.setattr(worker, "_write_indicators", watched)
        saved = f"SELECT to_jsonb(t) - 'updated_at' FROM {_TABLE} t WHERE field_id=$1"
        kept = await admin.fetchval(saved, field_id)
        assert await worker._persist_field(tracked) is False
        assert await admin.fetchval(saved, field_id) == kept, "half of the save stayed"
        broken = False
        assert await worker._persist_field(tracked) is True
        assert free == [False, False], "another worker could write between the check and the save"
        assert (await stored())[:2] == (0.44, ago(0))
    finally:
        if pool is not None:
            await pool.close()
        try:
            await admin.execute(f"DELETE FROM {_TABLE} WHERE field_id=$1", field_id)
            await admin.execute("DELETE FROM fields WHERE field_id=$1", field_id)
            await admin.execute(f"DROP OWNED BY {role}")
            await admin.execute(f"DROP ROLE {role}")
        finally:
            await admin.close()


#: ``gone``: withdrawn. ``late``: raster does not answer. ``aged``: 14 days old, still current.
#: ``old``: past its age. ``stray``: a field the worker does not track.
_RECHECKED = ("held", "gone", "late", "aged", "old", "stray")


@pytest.mark.asyncio
async def test_a_withdrawn_image_leaves_the_stored_mean_and_state_before_the_next_scan(
    monkeypatch, caplog
):
    """A drone record is withdrawn after its mean was stored: alerts, field state, completeness
    and the ETc page read the stored mean, and the kept state was computed from it."""
    from datetime import date, timedelta

    from api import field_state_projection, platform_runtime
    from api import imagery_automation as imagery
    from api import raster_service_client as client
    from fastapi import HTTPException

    day = date.today() - timedelta(days=2)
    fields = {name: _field_id(f"recheck-{name}") for name in _RECHECKED}
    names = {field_id: name for name, field_id in fields.items()}
    admin = await asyncpg.connect(_ADMIN_DSN)
    pool = await asyncpg.create_pool(_ADMIN_DSN, min_size=0)
    asked: list[str] = []

    async def raster(path, *, tenant_id, params, timeout_s):
        name = names[path.split("/")[3]]
        asked.append((name, tenant_id, params["index"]))
        if name == "late":
            raise HTTPException(status_code=503)
        point = {
            "mean": 0.6,
            "datetime": (day - timedelta(days=12 if name == "aged" else 0)).isoformat(),
            "quality_gate_passed": True,
            "geometry_revision": 1,
        }
        points = [point] if name in ("held", "aged") else []
        said = {"field_id": fields[name], "index": "ndvi", "points": points}
        return (
            said
            if points
            else said
            | {
                "absence_confirmed": True,
                "query_window": {"since": params["since"], "before": params.get("before", "")},
            }
        )

    async def no_scan(**_query):
        raise AssertionError("the hourly question searches no catalogue")

    async def stored(name):
        return await admin.fetchrow(
            f"SELECT i.last_ndvi_mean AS mean, s.ndvi_age_days AS age, s.version FROM {_TABLE} i"
            " LEFT JOIN field_state s USING (field_id) WHERE i.field_id=$1",
            fields[name],
        )

    monkeypatch.setattr(client, "raster_get_json", raster)
    monkeypatch.setattr(imagery, "search_imagery_scenes", no_scan)
    monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
    square = "[[[44,15],[44.001,15],[44.001,15.001],[44,15.001],[44,15]]]"
    polygon = f'{{"type":"Polygon","coordinates":{square}}}'
    try:
        for name, field_id in fields.items():
            await admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id, geometry)"
                " VALUES ($1,$1,$2::uuid,$3)",
                field_id,
                _TENANT_A,
                polygon,
            )
            await admin.execute(
                "INSERT INTO field_geometry_history (tenant_id, field_id, revision, geometry)"
                " VALUES ($1::uuid,$2,1,$3)",
                _TENANT_A,
                field_id,
                polygon,
            )
            await admin.execute(
                f"INSERT INTO {_TABLE} (field_id, tenant_id, geometry_version, bbox_west,"
                " bbox_south, bbox_east, bbox_north, last_ndvi_mean, last_ndvi_date)"
                " SELECT field_id, tenant_id, geometry_version, 44, 15, 44.001, 15.001, 0.6, $2"
                " FROM fields WHERE field_id=$1",
                field_id,
                day - timedelta(days={"old": 60, "aged": 12}.get(name, 0)),
            )
            async with pool.acquire() as conn, conn.transaction():
                await field_state_projection.recompute_field_state(conn, field_id)
        assert tuple(await stored("gone")) == (0.6, 2, 1)
        # What other evidence once allowed: only this field's verdict changes with the pass.
        await admin.execute(
            "UPDATE field_state SET validity='valid', execution_mode='auto' WHERE field_id=$1",
            fields["gone"],
        )

        worker = imagery.ImageryAutomation()
        assert await worker.recheck_stored_ndvi() == 0, "without a database there is nothing kept"
        worker.set_pool(pool)
        # The database may hold other fields; this test answers for its own.
        load, known = worker.load_from_db, set(names) - {fields["stray"]}

        async def own_fields(**query):
            loaded = await load(**query)
            worker._fields = {k: v for k, v in worker._fields.items() if k in known}
            return loaded

        async def no_answer(**_query):
            return None

        monkeypatch.setattr(worker, "load_from_db", no_answer)
        assert await worker.recheck_stored_ndvi() == 0 and not asked
        monkeypatch.setattr(worker, "load_from_db", own_fields)

        # The mean goes; computing its state again fails, or the pass is stopped: neither is lost.
        monkeypatch.setattr(platform_runtime, "_DB_POOL", None)
        assert await worker.recheck_stored_ndvi() == 1
        # A value past its age waits for the daily scan, and so do the moisture indices.
        assert set(asked) == {(n, _TENANT_A, "ndvi") for n in ("held", "gone", "late", "aged")}
        assert tuple(await stored("gone")) == (None, 2, 1)
        assert f"{fields['gone']}: HTTPException" in caplog.text
        monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
        with monkeypatch.context() as stopped:

            async def cancelled(*_args, **_query):
                raise asyncio.CancelledError

            stopped.setattr(worker, "_save_approved_means", cancelled)
            with pytest.raises(asyncio.CancelledError):
                await worker.recheck_stored_ndvi()
        assert tuple(await stored("gone")) == (None, 2, 1)
        assert await worker.recheck_stored_ndvi() == 0
        assert tuple(await stored("gone")) == (None, None, 2)
        announced = (
            "SELECT entity_id, tenant_id::text, payload FROM events"
            " WHERE event_type='field.state_changed' AND entity_id = ANY($1)"
        )
        told = await admin.fetch(announced, list(fields.values()))
        assert [tuple(row)[:2] for row in told] == [(fields["gone"], _TENANT_A)]
        said = json.loads(told[0]["payload"])
        verdict = await admin.fetchrow(
            "SELECT validity, execution_mode FROM field_state WHERE field_id=$1", fields["gone"]
        )
        assert verdict["execution_mode"] != "auto"
        assert said == dict(verdict) | {"trigger": "imagery.recheck"}
        for name in ("held", "late", "stray"):
            assert tuple(await stored(name)) == (0.6, 2, 1), name
        assert (await stored("aged"))["version"] == 1, "nothing changed: nothing computed again"

        # Whoever writes the value, the kept state follows: another figure of the same day, another
        # day, and a state kept before it named its NDVI.
        write = f"UPDATE {_TABLE} SET last_ndvi_mean=$2, last_ndvi_date=$3 WHERE field_id=$1"
        await admin.execute(write, fields["late"], 0.61, day)
        await admin.execute(write, fields["old"], 0.6, day - timedelta(days=50))
        forget = (
            "UPDATE field_state SET ndvi_age_days=3, inputs = inputs - 'ndvi_mean' - 'ndvi_date'"
        )
        await admin.execute(f"{forget} WHERE field_id=$1", fields["gone"])
        # One place in the pass: the withdrawn one takes it, for its state may call a field ready.
        with monkeypatch.context() as crowded:
            crowded.setattr(imagery, "_RECOMPUTED_AT_ONCE", 1)
            for version in range(3, 11):  # not by chance
                await admin.execute(f"{forget} WHERE field_id=$1", fields["gone"])
                await worker.recheck_stored_ndvi()
                assert (await stored("gone"))["version"] == version
        assert [(await stored(name))["version"] for name in ("late", "old")] == [1, 1]
        await worker.recheck_stored_ndvi()
        assert tuple(await stored("late")) == (0.61, 2, 2)
        assert tuple(await stored("old")) == (0.6, 52, 2)
        assert tuple(await stored("gone")) == (None, None, 10)
        kept = await admin.fetchval(
            "SELECT inputs FROM field_state WHERE field_id=$1", fields["late"]
        )
        assert '"ndvi_mean": "0.61"' in kept and f'"ndvi_date": "{day}"' in kept
        await worker.recheck_stored_ndvi()
        assert (await stored("late"))["version"] == 2
        # Another figure under the same verdict is not told.
        assert len(await admin.fetch(announced, list(fields.values()))) == 1

        # The tracked fields cannot be read: nobody is asked on an old list.
        asked.clear()
        with monkeypatch.context() as away:
            away.setattr(worker, "load_from_db", no_answer)
            assert await worker.recheck_stored_ndvi() == 0 and not asked

        # Other scheduled jobs wait for this one: past its time it asks and computes no more.
        await admin.execute(write, fields["late"], 0.62, day)
        monkeypatch.setattr(imagery, "_RECHECK_BUDGET_S", 0.0)
        asked.clear()
        assert await worker.recheck_stored_ndvi() == 0 and not asked
        assert (await stored("late"))["version"] == 2
        assert "لم يُسأل عن 3 حقل" in caplog.text
    finally:
        await pool.close()
        try:
            for table in ("field_state", _TABLE, "fields"):
                await admin.execute(
                    f"DELETE FROM {table} WHERE field_id = ANY($1)", list(fields.values())
                )
        finally:
            await admin.close()


@pytest.mark.asyncio
async def test_the_recheck_keeps_critical_salinity_and_tells_only_what_it_stored(
    monkeypatch, caplog
):
    """The image goes and the laboratory's critical ECe stays the field's own. The state and its
    event are one write: a state that is not stored is not told, and an event that cannot be
    written does not keep the state from being stored."""
    from datetime import date, timedelta

    from api import field_state_projection, platform_runtime
    from api import imagery_automation as imagery

    day = date.today() - timedelta(days=2)
    fields = {name: _field_id(f"recheck-{name}") for name in ("salty", "unstored", "untold")}
    every = list(fields.values())
    admin = await asyncpg.connect(_ADMIN_DSN)
    pool = await asyncpg.create_pool(_ADMIN_DSN, min_size=0)
    monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
    tag = uuid.uuid4().hex[:12]

    async def kept(name):
        row = await admin.fetchrow(
            "SELECT version, validity, execution_mode, agronomic FROM field_state"
            " WHERE field_id=$1",
            fields[name],
        )
        told = await admin.fetchval(
            "SELECT count(*) FROM events WHERE event_type='field.state_changed' AND entity_id=$1",
            fields[name],
        )
        return row, told

    try:
        for field_id in every:
            await admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id, lat, lon)"
                " VALUES ($1,$1,$2::uuid,15,44)",
                field_id,
                _TENANT_A,
            )
            await admin.execute(
                f"INSERT INTO {_TABLE} (field_id, tenant_id, bbox_west, bbox_south, bbox_east,"
                " bbox_north, last_ndvi_mean, last_ndvi_date)"
                " VALUES ($1,$2::uuid,44,15,44.001,15.001,0.6,$3)",
                field_id,
                _TENANT_A,
                day,
            )
        await admin.execute(
            "INSERT INTO lab_samples (sample_id, tenant_id, field_id, kind, latitude, longitude,"
            " sampled_on, depth_cm_from, depth_cm_to, status, created_by)"
            " VALUES ($1,$2::uuid,$1,'soil',15,44,$3,0,30,'approved','lab-tech')",
            fields["salty"],
            _TENANT_A,
            day,
        )
        await admin.execute(
            "INSERT INTO soil_lab_results (result_id, tenant_id, sample_id, analyte, value_json,"
            " unit, method_code, quality_status, observed_at, approved_by, approved_at)"
            " VALUES (gen_random_uuid(),$2::uuid,$1,'ec_dsm','12.0','dS/m','saturated_paste',"
            "'approved',$3,'reviewer',now())",
            fields["salty"],
            _TENANT_A,
            day,
        )
        for field_id in every:
            async with pool.acquire() as conn, conn.transaction():
                await field_state_projection.recompute_field_state(conn, field_id)
        # What other evidence once allowed, so that each of the three verdicts changes.
        await admin.execute(
            "UPDATE field_state SET validity='valid', execution_mode='auto'"
            " WHERE field_id = ANY($1)",
            every,
        )
        await admin.execute(
            f"UPDATE {_TABLE} SET last_ndvi_mean=NULL, last_ndvi_date=NULL"
            " WHERE field_id = ANY($1)",
            every,
        )
        await admin.execute(
            f"CREATE FUNCTION refuse_{tag}() RETURNS trigger LANGUAGE plpgsql AS"
            " $$BEGIN RAISE EXCEPTION 'refused by the test'; END$$"
        )
        # Refused at the commit, when the event has already been written beside it.
        await admin.execute(
            f"CREATE CONSTRAINT TRIGGER unstored_{tag} AFTER UPDATE ON field_state"
            " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"
            f" WHEN (NEW.field_id = '{fields['unstored']}') EXECUTE FUNCTION refuse_{tag}()"
        )
        await admin.execute(
            f"CREATE TRIGGER untold_{tag} BEFORE INSERT ON events FOR EACH ROW"
            f" WHEN (NEW.entity_id = '{fields['untold']}') EXECUTE FUNCTION refuse_{tag}()"
        )
        worker = imagery.ImageryAutomation()
        worker.set_pool(pool)
        await worker._recompute_outdated_states()

        state, told = await kept("salty")
        agronomic = json.loads(state["agronomic"])
        assert (state["version"], told) == (2, 1)
        assert state["execution_mode"] != "auto"
        assert agronomic["operational_truths"]["salinity_class"] == "critical"
        state, told = await kept("unstored")
        assert (state["version"], state["execution_mode"], told) == (1, "auto", 0)
        assert f"{fields['unstored']}: RaiseError" in caplog.text
        state, told = await kept("untold")
        assert (state["version"], told) == (2, 0)
        assert state["execution_mode"] != "auto"
        assert "emit FIELD_STATE_CHANGED" in caplog.text
    finally:
        await pool.close()
        try:
            await admin.execute(
                f"DROP TRIGGER IF EXISTS unstored_{tag} ON field_state;"
                f"DROP TRIGGER IF EXISTS untold_{tag} ON events;"
                f"DROP FUNCTION IF EXISTS refuse_{tag}()"
            )
            await admin.execute("DELETE FROM soil_lab_results WHERE sample_id = ANY($1)", every)
            for table in ("lab_samples", "field_state", _TABLE, "fields"):
                await admin.execute(f"DELETE FROM {table} WHERE field_id = ANY($1)", every)
        finally:
            await admin.close()


@pytest.mark.asyncio
async def test_the_bulletin_and_the_card_read_only_what_raster_approved(monkeypatch):
    """The bulletin shows a field's approved, recent NDVI to its own tenant, and nothing else.

    ``zonal_stats`` holds rows no image stands behind: they must not reach a reader.
    """
    from datetime import date, timedelta

    from api import platform_runtime
    from api.routers.field_intelligence import _card_boundary
    from api.routers.regional_bulletin import _BULLETIN_SQL, regional_bulletin
    from core.canonical_schemas import UserRole, UserSchema

    def ago(days):
        return date.today() - timedelta(days=days)

    names = ("recent", "last-day", "too-old", "undated", "unscanned", "foreign")
    ids = {name: _field_id(f"bulletin-{name}") for name in names}
    values = {
        "recent": (0.6, ago(2)),
        "last-day": (0.5, ago(14)),
        "too-old": (0.4, ago(15)),
        "undated": (0.3, None),
        "foreign": (0.9, ago(1)),
    }
    polygon = '{"type":"Polygon","coordinates":[[[44,15],[44.001,15],[44.001,15.001],[44,15]]]}'
    admin = await asyncpg.connect(_ADMIN_DSN)
    app = await asyncpg.create_pool(_APP_DSN, min_size=0, max_size=2)
    monkeypatch.setattr(platform_runtime, "_DB_POOL", app)
    try:
        for name, field_id in ids.items():
            tenant = _TENANT_B if name == "foreign" else _TENANT_A
            await admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id, gov, geometry)"
                " VALUES ($1,$1,$2::uuid,'Ibb',$3)",
                field_id,
                tenant,
                polygon,
            )
            for revision in (1, 2):
                await admin.execute(
                    "INSERT INTO field_geometry_history (tenant_id, field_id, revision, geometry)"
                    " VALUES ($1::uuid,$2,$3,$4)",
                    tenant,
                    field_id,
                    revision,
                    polygon,
                )
            await admin.execute(
                "INSERT INTO zonal_stats (field_id, tenant_id, index_name, stat_date, mean)"
                " VALUES ($1,$2::uuid,'ndvi',$3,0.99)",
                field_id,
                tenant,
                ago(0),
            )
            if name in values:
                await admin.execute(
                    f"INSERT INTO {_TABLE} (field_id, tenant_id, bbox_west, bbox_south, bbox_east,"
                    " bbox_north, last_ndvi_mean, last_ndvi_date)"
                    " VALUES ($1,$2::uuid,44,15,45,16,$3,$4)",
                    field_id,
                    tenant,
                    *values[name],
                )

        async def seen(tenant):
            user = UserSchema("bulletin-reader", tenant, UserRole.OWNER, "reader")
            async with platform_runtime.tenant_connection(user) as conn:
                rows = await conn.fetch(_BULLETIN_SQL, None)
            revision = await _card_boundary(user, ids["recent"])
            names_by_id = {field_id: name for name, field_id in ids.items()}
            found = {
                names_by_id[r["field_id"]]: r["ndvi_current"]
                for r in rows
                if r["field_id"] in names_by_id
            }
            return found, revision

        shown, revision = await seen(_TENANT_A)
        assert shown == {
            "recent": pytest.approx(0.6),
            "last-day": pytest.approx(0.5),
            "too-old": None,
            "undated": None,
            "unscanned": None,
        }
        assert revision == 2
        shown, revision = await seen(_TENANT_B)
        assert shown == {"foreign": pytest.approx(0.9)}
        assert revision is None, "another tenant's boundary was read"
        user = UserSchema("bulletin-reader", _TENANT_A, UserRole.OWNER, "reader")
        said = await regional_bulletin(period=None, min_fields_privacy=5, user=user)
        assert said["ndvi_basis"]["current"] == "raster_approved_and_recent"
        assert said["ndvi_basis"]["history"] == "unavailable"
        assert [(g["status"], g["fields_with_current_ndvi"]) for g in said["governorates"]] == [
            ("published", 2)
        ]
    finally:
        await app.close()
        every = list(ids.values())
        for table in ("zonal_stats", _TABLE):
            await admin.execute(f"DELETE FROM {table} WHERE field_id = ANY($1::text[])", every)
        await admin.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "uri", "expected"),
    [
        ("failed", None, False),
        ("pending", None, False),
        ("failed", "s3://test/scene.tif", True),
        ("pending", "s3://test/scene.tif", True),
        ("ready", "s3://test/scene.tif", False),
    ],
)
async def test_publication_requires_a_raster_artifact(monkeypatch, status, uri, expected):
    """R15: a processing failure without a COG is not a publication backlog."""
    from importlib import import_module

    db = import_module("services.raster-service.db_persist")
    schema = f"r15_{uuid.uuid4().hex}"
    app = await asyncpg.connect(_APP_DSN)
    try:
        reader = await app.fetchval("SELECT quote_ident(current_user)")
    finally:
        await app.close()

    admin = await asyncpg.connect(_ADMIN_DSN)
    try:
        # The production connector opens its own session. Limit that reader to this fixture.
        await admin.execute(f"CREATE SCHEMA {schema}")
        await admin.execute(
            f"""CREATE TABLE {schema}.raster_assets (
                field_id text, index_name text, tenant_id uuid, asset_status text,
                cog_uri text, valid_pixel_ratio double precision, acquisition_date date
            )"""
        )
        await admin.execute(f"GRANT USAGE ON SCHEMA {schema} TO {reader}")
        await admin.execute(f"GRANT SELECT ON {schema}.raster_assets TO {reader}")
        await admin.execute(
            f"""INSERT INTO {schema}.raster_assets
               VALUES ('r15', 'ndvi', $1::uuid, $2, $3, 0.9, DATE '2026-12-01')""",
            _TENANT_A,
            status,
            uri,
        )
        separator = "&" if "?" in _APP_DSN else "?"
        monkeypatch.setattr(db, "DATABASE_URL", f"{_APP_DSN}{separator}search_path={schema}")

        async def waiting(field="r15", index="ndvi", tenant=_TENANT_A, **window) -> bool:
            return await db.has_unpublished_asset(field, index, tenant_id=tenant, **window)

        assert await waiting() is expected
        # Of this field, index, tenant and window only; the end of a window is not in it.
        assert not await waiting(field="other")
        assert not await waiting(index="ndmi")
        assert not await waiting(tenant=_TENANT_B)
        assert await waiting(since="2026-12-01", before="2026-12-02") is expected
        assert not await waiting(since="2026-12-02")
        assert not await waiting(before="2026-12-01")
        # An image without one valid pixel is never published; one not measured may yet be.
        for ratio, counts in ((0.0, False), (None, expected)):
            await admin.execute(f"UPDATE {schema}.raster_assets SET valid_pixel_ratio = $1", ratio)
            assert await waiting() is counts, ratio
    finally:
        try:
            await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        finally:
            await admin.close()
