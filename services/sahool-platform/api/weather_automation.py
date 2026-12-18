"""
api/weather_automation.py — أتمتة سحب الطقس (من weather-service، W1-22)

الفجوة التي يسدّها:
  endpoints الطقس (/weather/current، /weather/forecast) تعمل عند الطلب فقط
  — كلّ استدعاء يضرب Open-Meteo. لا يوجد سحب دوري يحدّث الطقس للحقول
  المسجّلة مسبقاً (proactive)، ولا cache يقلّل الضغط على المصدر الخارجي.

ما يفعله:
  ✓ يسحب الطقس دوريّاً (عبر scheduler) لإحداثيّات مسجّلة
  ✓ يخزّنه في cache بالذاكرة (TTL) — endpoints تقرأ منه بسرعة
  ✓ يعيد استخدام connector openmeteo الموجود (لا تكرار)
  ✓ معزول: فشل إحداثيّة واحدة لا يوقف البقيّة
  ✗ ليس تخزيناً دائماً (لا DB هنا) — cache بالذاكرة للجلسة
  ✗ لا يخترع حقولاً — يسحب فقط للإحداثيّات المسجّلة صراحةً

مبدأ الصدق: لو لم تُسجَّل إحداثيّات، المهمّة لا تفعل شيئاً (لا تخمّن مواقع).
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime

logger = logging.getLogger("sahool.weather_automation")

# مدّة صلاحيّة الـcache (الطقس يوميّ، نحدّثه كلّ ساعة كحدّ أقصى)
WEATHER_TTL_SECONDS = 3600.0
_CELL_LOCATION_BASIS = "rounded_cell_v1"

# المواقع المتابَعة = صفوف هذا الجدول المُلتزَمة وحدها. لا يُقرأ ``fields`` هنا عمداً: المسبح
# يتجاوز RLS ونطاقُه محصورٌ بجدولَي الطقس (tests_v9/test_elevated_context_scope.py).
_TRACKED_LOCATIONS_SQL = "SELECT location_key, lat, lon, field_id FROM weather_automation_locations"

# v309: a registration is unique per (rounded cell, field), so per tenant. The cell alone was the
# key, and a conflict with another tenant's row told the caller that tenant held the cell (lab
# receipt 1875-v2). The scheduler still fetches each distinct cell once (``_locations`` is keyed
# by the cell), and the cache stays keyed by the cell: public weather, not a registration.
# No conflict target on purpose: the table's one unique key is the arbiter, so this code runs on
# the schema before v309 (the cell key) and after it, and can be deployed before the migration.
_LOCATION_CONFLICT_CLAUSE = "ON CONFLICT DO NOTHING"


def observed_at_utc(*candidates: object) -> str | None:
    """The first offset-aware ISO instant among ``candidates``, normalised to UTC; else ``None``.

    R-DX02: the cache used to measure age from the fetch alone, so a reading whose valid time
    was weeks old entered with age 0. The observation instant is the owner's ``valid_time``
    (offset-aware) or a ``timestamp`` that carries an offset. A naive wall-clock string
    (Open-Meteo ``current.time`` under ``timezone=auto``) names no instant and is refused here
    rather than read as UTC. ``refresh_all`` stores it beside ``observed_at_epoch``, the
    number the SQL readers of ``weather_automation_cache`` use.
    """
    for value in candidates:
        if not isinstance(value, str) or not value:
            continue
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                continue
            return parsed.astimezone(UTC).isoformat(timespec="seconds")
        except (ValueError, OverflowError):
            continue
    return None


@dataclass
class CachedWeather:
    lat: float
    lon: float
    data: dict
    fetched_at: float  # epoch seconds — when the platform fetched it, not when it was valid

    def __post_init__(self) -> None:
        # Both scheduler refresh and DB hydration can select any registration
        # in a shared cell. Keep only the public cell coordinates and strip
        # field identity from legacy payloads without mutating the source.
        self.lat, self.lon = WeatherAutomation._key(self.lat, self.lon)
        if isinstance(self.data, dict) and "field_id" in self.data:
            self.data = self.data.copy()
            self.data.pop("field_id")

    @property
    def observed_at(self) -> str | None:
        data = self.data if isinstance(self.data, dict) else {}
        return observed_at_utc(
            data.get("observed_at"), data.get("valid_time"), data.get("timestamp")
        )

    @property
    def fetch_age_seconds(self) -> float:
        return time.time() - self.fetched_at

    @property
    def observation_age_seconds(self) -> float | None:
        observed = self.observed_at
        if observed is None:
            return None
        return time.time() - datetime.fromisoformat(observed).timestamp()

    @property
    def age_seconds(self) -> float:
        """Age of the reading: the older of fetch and observation (R-DX02).

        A fetch never makes a reading fresher than its own valid time; an observation in the
        future never makes it fresher than its fetch. Unknown observation ⇒ the fetch age.
        """
        observation_age = self.observation_age_seconds
        fetch_age = self.fetch_age_seconds
        return fetch_age if observation_age is None else max(fetch_age, observation_age)

    @property
    def is_stale(self) -> bool:
        return self.age_seconds > WEATHER_TTL_SECONDS

    def to_dict(self) -> dict:
        observation_age = self.observation_age_seconds
        data = self.data if isinstance(self.data, dict) else {}
        return {
            # A cell can serve multiple registrations. Never return the selected
            # registration's coordinates or identity from a legacy cache entry.
            "lat": round(self.lat, 3),
            "lon": round(self.lon, 3),
            "data": {
                key: value
                for key, value in data.items()
                if key not in {"lat", "lon", "latitude", "longitude", "field_id", "tenant_id"}
                and (
                    key != "canonical_state_id"
                    or data.get("location_basis") == _CELL_LOCATION_BASIS
                )
            },
            "fetched_at_epoch": round(self.fetched_at, 1),
            "observed_at": self.observed_at,
            "age_seconds": round(self.age_seconds, 1),
            "fetch_age_seconds": round(self.fetch_age_seconds, 1),
            "observation_age_seconds": (
                round(observation_age, 1) if observation_age is not None else None
            ),
            "is_stale": self.is_stale,
            "quality_status": data.get("quality_status"),
        }


class WeatherAutomation:
    """يدير الإحداثيّات المسجّلة + cache الطقس + السحب الدوري.

    التخزين: بالذاكرة افتراضيّاً، مع استمرار اختياري لقاعدة البيانات
    (load_from_db / persist) — لو توفّر pool. بلا pool يعمل بالذاكرة فقط
    (صدق: لا يدّعي استمراريّة لا يملكها).
    """

    def __init__(self) -> None:
        # مفتاح: (round(lat,3), round(lon,3)) لتجنّب ازدواج طفيف
        self._locations: dict[tuple[float, float], dict] = {}
        self._cache: dict[tuple[float, float], CachedWeather] = {}
        self._pool = None  # asyncpg pool — يُضبط عبر set_pool

    def set_pool(self, pool) -> None:
        """يربط pool القاعدة لتمكين الاستمرار الدائم."""
        self._pool = pool

    @staticmethod
    def _key(lat: float, lon: float) -> tuple[float, float]:
        return (round(lat, 3), round(lon, 3))

    @staticmethod
    def _key_str(lat: float, lon: float) -> str:
        return f"{round(lat, 3)},{round(lon, 3)}"

    async def load_from_db(self) -> int:
        """يحمّل الإحداثيّات المسجّلة + آخر cache من القاعدة عند الإقلاع.

        صدق: لو لا pool، لا يفعل شيئاً ويُرجع 0.

        عابر للمستأجِرين بالتصميم: مجدوِل خلفيّ يسحب الطقس لكلّ الإحداثيّات
        المسجّلة عبر المستأجِرين، فلا يُضبط app.current_tenant على هذه الاتّصالات
        الخام قصداً. تحت الدور المُقيَّد (NOBYPASSRLS/FORCE RLS) تحتاج هذه المسارات
        دوراً خدميّاً مخصّصاً (BYPASSRLS) — متابعة نشر، لا تغيير سلوك.
        """
        if self._pool is None:
            return 0
        synced = await self.sync_from_db()
        loaded = synced["tracked"] if synced else 0
        try:
            async with self._pool.acquire() as conn:
                # حمّل آخر cache (إن وُجد)
                # One row per cell: a cell may hold several registrations (v309).
                crows = await conn.fetch(
                    "SELECT DISTINCT ON (c.location_key) c.location_key, l.lat, l.lon, "
                    "c.data_json, EXTRACT(EPOCH FROM c.fetched_at) AS fetched_epoch "
                    "FROM weather_automation_cache c "
                    "JOIN weather_automation_locations l "
                    "  ON l.location_key = c.location_key "
                    "WHERE c.fetched_at IS NOT NULL "
                    "ORDER BY c.location_key, l.registered_at"
                )
                import json as _json

                for r in crows:
                    k = self._key(r["lat"], r["lon"])
                    data = r["data_json"]
                    if isinstance(data, str):
                        data = _json.loads(data)
                    self._cache[k] = CachedWeather(
                        r["lat"],
                        r["lon"],
                        data,
                        float(r["fetched_epoch"]),
                    )
        except Exception as e:  # noqa: BLE001
            logger.warning("فشل تحميل أتمتة الطقس من القاعدة: %s", e)
        return loaded

    async def _fetch_tracked_rows(self) -> list:
        async with self._pool.acquire() as conn:
            return list(await conn.fetch(_TRACKED_LOCATIONS_SQL))

    async def sync_from_db(self) -> dict | None:
        """يستبدل المواقع المتابَعة بالمُلتزَم في القاعدة: يُضيف الجديدَ ويُسقط ما حُذف صفُّه.

        R6: كانت المجموعة تُبنى عند الإقلاع وحده، فالحقلُ المُنشَأ بعده (يُسجَّل في
        معاملته عبر ``register_on_connection``) لا يُسحَب طقسُه حتّى إعادة التشغيل.
        تُستدعى في كلّ تكّة من ``refresh_all``. المفتاحُ الخليّةُ المُقرَّبة، فلا ازدواج.
        عابرٌ للمستأجرين كـ``load_from_db`` (مسبح المهامّ). قراءةٌ فاشلة ⇒ ``None``
        وتبقى المجموعةُ كما هي (لا تُمحى الجدولةُ بعطلٍ عابر).
        """
        if self._pool is None:
            return None
        try:
            rows = await self._fetch_tracked_rows()
        except Exception as e:  # noqa: BLE001
            logger.warning("فشل مزامنة مواقع الطقس من القاعدة: %s", e)
            return None
        fresh: dict[tuple[float, float], dict] = {}
        for r in rows:
            fresh[self._key(r["lat"], r["lon"])] = {
                "lat": r["lat"],
                "lon": r["lon"],
                "field_id": r["field_id"],
            }
        added = len(fresh.keys() - self._locations.keys())
        removed = self._locations.keys() - fresh.keys()
        for k in removed:
            self._cache.pop(k, None)
        self._locations = fresh
        return {"tracked": len(fresh), "added": added, "removed": len(removed)}

    async def is_registered_cell(self, pool, field_id: str, lat: float, lon: float) -> bool:
        # Registration retains the original point when a boundary edit stays
        # in the same cell. Verify both keys with the registration's rounding.
        key = self._key_str(lat, lon)
        row = await pool.fetchrow(
            "SELECT lat, lon FROM weather_automation_locations "
            "WHERE field_id = $1 AND location_key = $2",
            field_id,
            key,
        )
        return row is not None and self._key_str(row["lat"], row["lon"]) == key

    async def has_persisted_cell(
        self, pool, field_id: str, lat: float, lon: float, started: datetime, payload: dict
    ) -> bool:
        key = self._key_str(lat, lon)
        row = await pool.fetchrow(
            "SELECT l.lat, l.lon FROM weather_automation_cache c "
            "JOIN weather_automation_locations l ON l.location_key = c.location_key "
            "WHERE l.field_id = $1 AND c.location_key = $2 "
            "AND (l.registered_at IS NULL OR c.fetched_at >= l.registered_at) "
            "AND c.fetched_at >= $3 AND c.data_json = $4::jsonb",
            field_id,
            key,
            started,
            json.dumps(payload, allow_nan=False),
        )
        return row is not None and self._key_str(row["lat"], row["lon"]) == key

    async def _persist_cache(self, lat: float, lon: float, payload: dict) -> None:
        if self._pool is None:
            return
        try:
            import json as _json

            async with self._pool.acquire() as conn:
                await conn.execute(
                    "INSERT INTO weather_automation_cache "
                    "(location_key, data_json, fetched_at) VALUES ($1,$2,NOW()) "
                    "ON CONFLICT (location_key) DO UPDATE SET "
                    "data_json=EXCLUDED.data_json, fetched_at=NOW()",
                    self._key_str(lat, lon),
                    _json.dumps(payload),
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("فشل حفظ cache الطقس: %s", e)

    def register_location(self, lat: float, lon: float, field_id: str | None = None) -> None:
        """يسجّل إحداثيّة لسحب طقسها دوريّاً (بالذاكرة فوراً)."""
        k = self._key(lat, lon)
        self._locations[k] = {"lat": lat, "lon": lon, "field_id": field_id}

    async def register_location_persistent(
        self, lat: float, lon: float, field_id: str | None = None
    ) -> None:
        """يسجّل + يحفظ في القاعدة (لو توفّر pool).

        للمُستدعين الموثوقين بلا سياق مستأجِر فقط (المُجدوِل/البذر): `self._pool` هو
        مسبحُ المهامّ (BYPASSRLS). مسارُ الطلب يكتب عبر
        `register_location_on_tenant_connection` — يحرسه
        `test_routers_do_not_write_through_the_jobs_pool`.
        """
        if self._pool is None:
            self.register_location(lat, lon, field_id)
            return
        try:
            async with self._pool.acquire() as conn:
                await self._insert_location_if_absent(conn, lat, lon, field_id)
                # The cell is what the scheduler fetches; publish a row the database
                # actually retained for it, not the caller's arguments.
                row = await conn.fetchrow(
                    _TRACKED_LOCATIONS_SQL + " WHERE location_key = $1", self._key_str(lat, lon)
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("فشل تثبيت موقع الطقس: %s", exc)
            return
        if row is not None:
            self.register_location(row["lat"], row["lon"], row["field_id"])

    async def register_on_connection(self, conn, *, lat: float, lon: float, field_id: str) -> None:
        """يُثبِّت نيّة متابعة الطقس مع الحقل في معاملة المُستدعي؛ بلا نداء مزوّد.

        نظيرُ `ImageryAutomation.register_on_connection` بالعقد نفسه: المُستدعي يملك
        المعاملة، والفشل يجب أن يُرجِعها. كان تسجيلُ الموقع يجري في نقطة أتمتة يدويّة
        وحدها، فحقلٌ مُنشَأ حديثاً لا يُسحَب طقسُه حتّى يمرّ عليه مشغّل — وهذه فجوة
        M4 لا عطلُ مجدوِل.

        سياسة `v73` تشترط في WITH CHECK وجودَ صفّ `fields` بالمستأجِر نفسه؛ وهو
        موجودٌ داخل هذه المعاملة لأنّ إدراج الحقل يسبقه.

        **`DO NOTHING` لا `DO UPDATE` عن قصد** (مراجعة #1009): `DO UPDATE` كان يسرق
        ارتباطَ حقلٍ سابق ويُفشِل إنشاء الحقل تحت FORCE RLS. ومنذ v309 المفتاح
        (الخليّة المُقرَّبة ~١١٠م، الحقل): لكلّ حقل صفُّه في الخليّة، فلا يصطدم حقلٌ
        بحقل مستأجِرٍ آخر ولا يكشف وجودَه (إيصال المختبر 1875-v2). والتعارضُ لا يقع إلّا
        على صفّ الحقل نفسه، أي تسجيلٌ مكرَّر. والسحبُ يبقى مرّةً لكلّ خليّة.

        ولا تُمَسّ الذاكرة هنا: `register_location` كان يُدخِل الحقل في سجلّ المُجدوِل
        **قبل** التزام المعاملة، فيبقى حقلٌ مُتراجَعٌ عنه (merge/split) قيدَ المعالجة
        في `refresh_all`. الذاكرةُ تُبنى من `load_from_db` أي من المُلتزَم وحده.
        """
        if not field_id:
            raise ValueError("field_id مطلوب لتسجيل متابعة الطقس")
        await self.register_location_on_tenant_connection(conn, lat=lat, lon=lon, field_id=field_id)

    async def register_location_on_tenant_connection(
        self, conn, *, lat: float, lon: float, field_id: str | None
    ) -> bool:
        """إدراجُ الموقع على اتّصالٍ يملكه المُستدعي (سياق المستأجِر، RLS v73).

        مسارُ الطلب (`POST /automation/weather/register`) يكتب هنا لا عبر
        `register_location_persistent`: ذاك يكتب على `self._pool` — مسبحُ المهامّ
        (`sahool_jobs`، BYPASSRLS) — فكان `field_id` غيرُ المُتحقَّق منه يتجاوز سياسة
        `v73` و`DO UPDATE` يسرق ارتباطَ موقعِ مستأجِرٍ آخر. `DO NOTHING` للعلّة نفسها
        الموثَّقة في `register_on_connection`. ولا تُمَسّ الذاكرة: يُحدِّثها المُستدعي
        بعد الالتزام إذا أُضيف صف جديد فقط.
        """
        return await self._insert_location_if_absent(conn, lat, lon, field_id)

    async def _insert_location_if_absent(
        self, conn, lat: float, lon: float, field_id: str | None
    ) -> bool:
        """Both callers supply their own connection. A conflict is this field's own row (v309)."""
        status = await conn.execute(
            "INSERT INTO weather_automation_locations "
            "(location_key, lat, lon, field_id) VALUES ($1,$2,$3,$4) " + _LOCATION_CONFLICT_CLAUSE,
            self._key_str(lat, lon),
            lat,
            lon,
            field_id,
        )
        return status == "INSERT 0 1"

    def unregister_location(self, lat: float, lon: float) -> bool:
        k = self._key(lat, lon)
        existed = k in self._locations
        self._locations.pop(k, None)
        self._cache.pop(k, None)
        return existed

    def get_cached(self, lat: float, lon: float) -> CachedWeather | None:
        """يقرأ من الـcache (قد يكون stale — على الـcaller الفحص)."""
        return self._cache.get(self._key(lat, lon))

    def registered_count(self) -> int:
        return len(self._locations)

    def aggregate_status(self) -> dict:
        """حالة عامة غير كاشفة لعدد المواقع أو إدخالات cache عبر المستأجرين.

        المتعقّب والـcache مشتركان ومفاتيحهما لا تحمل tenant_id؛ لذلك لا يجوز
        إرجاع أيّ cardinality لغير مدير المنصّة. تُترك العدّادات التفصيلية
        في ``status()`` المحمية بصلاحية PLATFORM_MANAGE.
        """
        return {
            "scope": "tenant",
            "ttl_seconds": WEATHER_TTL_SECONDS,
        }

    def status(self) -> dict:
        """عرض المنصّة الكامل (كلّ الإحداثيّات + الطقس) — لـ``PLATFORM_MANAGE`` وحده."""
        return {
            "scope": "platform",
            "registered_locations": len(self._locations),
            "cached_entries": len(self._cache),
            "ttl_seconds": WEATHER_TTL_SECONDS,
            "entries": [c.to_dict() for c in self._cache.values()],
        }

    async def refresh_all(self) -> dict:
        """يسحب الطقس لكلّ الإحداثيّات المسجّلة (تُستدعى من scheduler).

        معزول: فشل إحداثيّة لا يوقف البقيّة. يُرجع ملخّص النجاح/الفشل.
        صدق: لو لا إحداثيّات مسجّلة، لا يفعل شيئاً (لا يضرب المصدر بلا داعٍ).
        يبدأ بمزامنة المواقع من القاعدة (R6) — بلا pool تبقى الذاكرة وحدها.
        """
        await self.sync_from_db()
        if not self._locations:
            return {"refreshed": 0, "failed": 0, "note": "لا إحداثيّات مسجّلة"}

        # استيراد متأخّر — العميل يحتاج httpx (متاح في الحاوية). الطقسُ من weather-service
        # (W1-22) لا من موصّل المزوّد؛ والغيابُ يصل `None` كما هو.
        from api.weather_service_client import current_reading, describe_weather_ar

        refreshed = 0
        failed = 0
        errors: list[str] = []
        for k in list(self._locations):
            lat, lon = k
            try:
                d = await current_reading(lat or 0.0, lon or 0.0)
                # Provenance is read tolerantly: a reading without it is stored as undeclared.
                valid_time = getattr(d, "valid_time", None)
                observed = observed_at_utc(valid_time, d.timestamp)
                payload = {
                    "temperature_c": d.temperature_c,
                    "humidity_pct": d.humidity_pct,
                    "wind_speed_ms": d.wind_speed_ms,
                    "precipitation_mm": d.precipitation_mm,
                    "cloud_cover_pct": d.cloud_cover_pct,
                    "weather_code": d.weather_code,
                    "weather_ar": describe_weather_ar(d.weather_code),
                    "timestamp": d.timestamp,
                    # R-DX02: the observation instant and the owner's quality travel with the
                    # reading; the fetch instant stays ``fetched_at`` (age = the older of both).
                    "valid_time": valid_time,
                    "observed_at": observed,
                    # The same instant as a number for the SQL readers (no text parse in SQL).
                    "observed_at_epoch": (
                        datetime.fromisoformat(observed).timestamp() if observed else None
                    ),
                    "quality_status": getattr(d, "quality_status", None),
                    "missing_fields": list(getattr(d, "missing_fields", ()) or ()),
                    "limitations": list(getattr(d, "limitations", ()) or ()),
                    "canonical_state_id": getattr(d, "canonical_state_id", None),
                    "location_basis": _CELL_LOCATION_BASIS,
                    # No field_id: the cell's cache is shared by every tenant registered in
                    # it (v309), so it carries public weather only, never a field's identity.
                    "source": "weather-service",
                }
                self._cache[k] = CachedWeather(lat, lon, payload, time.time())
                await self._persist_cache(lat, lon, payload)
                refreshed += 1
            except Exception as e:  # noqa: BLE001 — عزل لكلّ إحداثيّة
                failed += 1
                errors.append(f"({lat},{lon}): {type(e).__name__}")
                logger.warning("فشل سحب طقس %s,%s: %s", lat, lon, e)

        return {
            "refreshed": refreshed,
            "failed": failed,
            "errors": errors[:10],
        }


# مثيل وحيد للتطبيق
weather_automation = WeatherAutomation()
