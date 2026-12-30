"""ADR-0061 end to end: a drone image made by raster's own pipeline, on PostgreSQL as the
restricted role, inspected through the person's routes and read through every reader.

Nothing is faked: the orthomosaic is a real GeoTIFF processed by ``/v1/process``, the grants are
v317 events, the tokens are signed, and the readers are the service's own handlers.
"""

import asyncio
import dataclasses
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import asyncpg
import db_persist
import drone_quality
import jwt
import numpy as np
import pytest
import raster_runtime_state
import raster_security_context as security
import raster_settings
import rasterio
from fastapi import HTTPException
from fastapi.testclient import TestClient
from rasterio.transform import from_origin
from routers import drone_quality_records

DSN = os.getenv("RASTER_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="requires RASTER_TEST_DATABASE_URL")

SECRET = uuid4().hex + uuid4().hex
SERVICE = "drone-quality-service-token"
DAY = (datetime.now(UTC).date() - timedelta(days=3)).isoformat()
LAB = "geospatial_lab_review"
CHECKS = ("cloud_and_shadow", "spatial_resolution", "calibration", "georeferencing")
CHECKS += ("spectral_bands",)
# 0.36 ha near Al Bayda; the orthomosaic covers it at 0.5 m.
WEST, SOUTH, EAST, NORTH = 410000, 1550000, 410060, 1550060


def _geometry(west=WEST, south=SOUTH, east=EAST, north=NORTH):
    from rasterio.warp import transform

    xs, ys = transform(
        "EPSG:32638",
        "EPSG:4326",
        [west, east, east, west, west],
        [south, south, north, north, south],
    )
    return {"type": "Polygon", "coordinates": [[list(p) for p in zip(xs, ys, strict=True)]]}


class Farm:
    """One tenant with one field, its people and its images."""

    def __init__(self, client, folder, tenant=None):
        self.client, self.folder = client, folder
        self.tenant, self.field = tenant or str(uuid4()), f"fld_{uuid4().hex}"
        self.sql(
            "INSERT INTO fields(field_id,tenant_id,name,geometry)"
            " VALUES($1::text,$2::uuid,$1::text,$3::jsonb)",
            self.field,
            self.tenant,
            json.dumps(_geometry()),
        )
        self.sql(
            "INSERT INTO field_geometry_history(tenant_id,field_id,revision,geometry)"
            " VALUES($1::uuid,$2,1,$3::jsonb)",
            self.tenant,
            self.field,
            json.dumps(_geometry()),
        )
        self.revision = self.sql(
            "SELECT revision FROM field_geometry_history WHERE field_id=$1", self.field
        )

    def sql(self, statement, *args, user="", role=""):
        async def run():
            conn = await asyncpg.connect(DSN)
            try:
                await conn.execute(
                    "SELECT set_config('app.current_tenant',$1,false),"
                    " set_config('app.current_user_id',$2,false),"
                    " set_config('app.current_role',$3,false)",
                    self.tenant,
                    user,
                    role,
                )
                return await conn.fetchval(statement, *args)
            finally:
                await conn.close()

        return asyncio.run(run())

    def grant(self, user, action="grant", expires=None, specialty="geospatial_quality"):
        self.sql(
            "INSERT INTO user_specialty_events(tenant_id,user_id,specialty,action,actor_user_id,"
            "reason,expires_at) VALUES($1::uuid,$2,$5,$3,'the-owner',"
            "'certificate shown to the owner',$4)",
            self.tenant,
            user,
            action,
            expires,
            specialty,
            user="the-owner",
            role="owner",
        )

    def person(self, user, **claims):
        now = datetime.now(UTC)
        body = {
            "sub": user,
            "tenant_id": self.tenant,
            "role": "expert",
            "type": "access",
            "iss": "sahool-platform",
            "aud": "sahool",
            "iat": now,
            "exp": now + timedelta(minutes=5),
        } | claims
        return {"Authorization": f"Bearer {jwt.encode(body, SECRET, algorithm='HS256')}"}

    @property
    def service(self):
        return {"X-Agent-Token": SERVICE, "X-Tenant-Id": self.tenant}

    def mosaic(self, valid=60, clear=False):
        """A two-band orthomosaic; ``valid`` of its 60 metres hold measurements. With ``clear``, a
        third band says "vegetation, no cloud" everywhere, as Sentinel-2's own class band would."""
        path = Path(self.folder) / f"{uuid4().hex}.tif"
        side = 140  # 70 m at 0.5 m, 5 m around the field
        red, nir = np.full((side, side), 0.05), np.full((side, side), 0.45)
        red[:, 10 + valid * 2 :] = nir[:, 10 + valid * 2 :] = -9999
        bands = [red, nir] + ([np.full((side, side), 4)] if clear else [])
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            width=side,
            height=side,
            count=len(bands),
            dtype="float32",
            crs="EPSG:32638",
            transform=from_origin(WEST - 5, NORTH + 5, 0.5, 0.5),
            nodata=-9999,
        ) as ds:
            ds.write(np.stack(bands).astype("float32"))
        return path

    def image(self, valid=60, **request):
        job = self.process(f"file://{self.mosaic(valid)}", **request)
        assert job["status"] == "completed", job
        return job

    def process(
        self, url, scene="flight-1", day=DAY, index="ndvi", source="drone_orthomosaic", **more
    ):
        answer = self.client.post(
            "/v1/process",
            headers=self.service,
            json={
                "tenant_id": self.tenant,
                "field_id": self.field,
                "raster_url": url,
                "indicator": index,
                "source_format": source,
                "bands": {"red": 1, "nir": 2},
                "pixel_values": "reflectance",
                "scene_id": scene,
                "capture_datetime": day,
            }
            | more,
        )
        assert answer.status_code == 200, answer.text
        return raster_runtime_state.JOBS.get(answer.json()["job_id"])

    def seen(self, scene="flight-1", day=DAY, index="ndvi", user="inspector"):
        answer = self.client.get(
            f"/v1/fields/{self.field}/drone-quality-records",
            params={"index": index, "capture_date": day, "scene_id": scene},
            headers=self.person(user),
        )
        assert answer.status_code == 200, answer.text
        return answer.json()

    def record(self, user="inspector", *, headers=None, failed=(), field=None, **changes):
        scope = {"scene_id": "flight-1", "capture_date": DAY, "index": "ndvi"}
        scope |= {k: changes.pop(k) for k in list(changes) if k in scope}
        if "product_sha256" not in changes:
            seen = self.seen(scope["scene_id"], scope["capture_date"], scope["index"])
            changes["product_sha256"] = seen["images"][0]["product_sha256"]
        body = scope | {
            "checks": {c: {"passed": c not in failed, "finding": "looked at"} for c in CHECKS},
            "passed": not failed,
            "justification": "ground control points and panel readings agree",
            "evidence": "flight report 2026-114",
        }
        return self.client.post(
            f"/v1/fields/{field or self.field}/drone-quality-records",
            headers=headers or self.person(user),
            json=body | changes,
        )

    def follow(self, record, what, user="reviewer", **body):
        body = {"justification": "read again from the source flight"} | body
        return self.client.post(
            f"/v1/fields/{self.field}/drone-quality-records/{record}/{what}",
            headers=self.person(user),
            json=body,
        )

    def review(self, record, user="reviewer", passed=True):
        return self.follow(record, "review", user, passed=passed, evidence="lab receipt 77")

    def accepted_image(self, **image):
        self.image(**image)
        scope = {k: image[k] for k in ("index",) if k in image}
        made = self.record(**scope)
        assert made.status_code == 201, made.text
        assert self.review(made.json()["record_id"]).status_code == 201
        return made.json()["record_id"]

    # ── every reader of the shared rule ────────────────────────────────────────────────
    def readers(self, index="ndvi", day=DAY):
        """Which readers take the image as evidence, and what the refusals are named."""
        get = lambda path, **q: self.client.get(  # noqa: E731
            f"/v1/fields/{self.field}/{path}", headers=self.service, params=q
        )
        out, reasons = {}, set()
        for date in (day, "latest"):
            grid = get("indicator-grid", index=index, date=date)
            assert grid.status_code == 200, grid.text
            product = grid.json()["indicator_product"]
            out[f"grid {date == day}"] = product["quality_gate_passed"]
            reasons |= set(product["quality_gate_reasons"])
        bundle = get("indicator-observation-bundle", indices=index, date=day).json()
        out["bundle"] = index in bundle["observations"]
        served = self.client.get(
            "/v1/indices",
            headers=self.service,
            params={"field_id": self.field, "indices": index, "date": day},
        ).json()
        out["indices"] = served[index] is not None
        reasons |= set(served["evidence"][index]["reasons"])
        plan = self.client.post(
            f"/v1/fields/{self.field}/prescription",
            headers=self.service,
            json={"index": index, "date": day, "n_zones": 2, "grid": 16},
        )
        code = (plan.json().get("detail") or {}) if plan.status_code == 424 else {}
        out["prescription"] = code.get("code") != "RASTER_PRODUCT_NOT_DECISION_ELIGIBLE"
        change = self.client.post(
            f"/v1/fields/{self.field}/change",
            headers=self.service,
            json={"index": index, "date_a": day, "date_b": day, "grid": 16},
        ).json()
        out["change"] = "change_grid_quality_gate_failed" not in (change.get("reason_codes") or [])
        series = get("timeseries", index=index, dates=day)
        out["series"] = series.json()["points"][0].get("quality_gate_passed") is not False
        if index == "ndvi":
            checked = get("timeseries", index=index, validated_ndvi=True, latest=1)
            assert checked.status_code == 200, checked.text
            out["validated series"] = checked.json()["available"]
            batch = self.client.post(
                "/internal/v1/ndvi/current-batch",
                headers=self.service,
                json={"field_ids": [self.field]},
            )
            assert batch.status_code == 200, batch.text
            out["batch"] = batch.json()["observations"][0]["point"] is not None
        assert len(set(out.values())) == 1, out
        return all(out.values()), reasons


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db_persist, "DATABASE_URL", DSN)
    monkeypatch.setattr(raster_settings, "AGENT_TOKEN", SERVICE)
    monkeypatch.setenv("RASTER_NDVI_BATCH_READ", "1")
    monkeypatch.setenv("JWT_SECRET", SECRET)
    monkeypatch.delenv("JWT_PUBLIC_KEY", raising=False)
    monkeypatch.setenv("DATABASE_URL", DSN)
    import main
    from routers import analysis, observability, storage

    # Both copied the token when they were first imported, which another file may have done.
    monkeypatch.setattr(main, "AGENT_TOKEN", SERVICE)
    monkeypatch.setattr(observability, "AGENT_TOKEN", SERVICE)
    monkeypatch.setattr(analysis, "AGENT_TOKEN", SERVICE)
    monkeypatch.setattr(main, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(storage, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(raster_settings, "UPLOAD_DIR", str(tmp_path))
    yield TestClient(main.app)


@pytest.fixture
def farm(client, tmp_path):
    farm = Farm(client, tmp_path)
    farm.grant("inspector")
    farm.grant("reviewer", specialty=LAB)
    return farm


def _reason(farm, name, **image):
    """Refused by every reader, for this reason beside the missing mask and for no other."""
    accepted, reasons = farm.readers(**image)
    assert not accepted
    assert reasons == {"cloud_not_accounted_for", name}


@pytest.mark.parametrize("index", ["ndvi", "savi"])
def test_a_reviewed_inspection_makes_one_drone_image_evidence_for_every_reader(farm, index):
    farm.image(index=index)
    _reason(farm, "drone_quality_record_missing", index=index)

    made = farm.record(index=index)
    assert made.status_code == 201, made.text
    assert made.json()["actor_user_id"] == "inspector"
    _reason(farm, "drone_quality_record_not_reviewed", index=index)

    record = made.json()["record_id"]
    assert farm.review(record).status_code == 201
    assert farm.readers(index) == (True, set())
    grid = farm.client.get(
        f"/v1/fields/{farm.field}/indicator-grid",
        headers=farm.service,
        params={"index": index, "date": DAY},
    ).json()
    assert grid["drone_quality"] == {"accepted": True, "reasons": [], "record_id": record}
    assert grid["indicator_product"]["provenance"]["qa_mask_version"] == (
        f"drone-quality-record/{record}"
    )

    # Withdrawn by its reviewer: the very next read refuses it.
    # TEST_ONLY: that holds whatever a worker still has in memory.
    assert farm.follow(record, "withdrawal").status_code == 201
    _reason(farm, "drone_quality_record_withdrawn", index=index)

    # A correction is a new record, and the newest one decides.
    again = farm.record(index=index)
    assert again.status_code == 201
    assert farm.review(again.json()["record_id"]).status_code == 201
    assert farm.readers(index) == (True, set())
    assert farm.record(index=index, failed=["calibration"]).status_code == 201
    _reason(farm, "drone_quality_inspection_failed", index=index)


def test_the_record_shows_who_what_and_why(farm):
    record = farm.accepted_image()
    seen = farm.seen()
    recorded, reviewed = seen["events"]
    stored = Path(farm.sql("SELECT cog_uri FROM raster_assets WHERE field_id=$1", farm.field)[7:])
    from hashlib import sha256

    assert seen["images"][0]["product_sha256"] == sha256(stored.read_bytes()).hexdigest()
    assert (recorded["event_id"], recorded["actor_user_id"]) == (record, "inspector")
    assert recorded["scene_id"] == "flight-1" and recorded["image_source"] == "drone_orthomosaic"
    assert recorded["field_area_m2"] == pytest.approx(3600, rel=0.01)
    assert recorded["field_valid_ratio"] == 1.0
    # Found by raster in the stored file itself; a request that states them is refused.
    size = [recorded[name] for name in ("pixel_width_m", "pixel_height_m")]
    assert size == pytest.approx([0.5, 0.5], rel=0.01)
    assert recorded["reference_system"] == "EPSG:32638"
    for name, value in (("pixel_width_m", 0.1), ("reference_system", "EPSG:4326")):
        assert seen["images"][0][name] == recorded[name]
        assert farm.record(**{name: value}).status_code == 422
    assert recorded["product_sha256"] == seen["images"][0]["product_sha256"]
    assert set(recorded["checks"]) == set(CHECKS)
    assert recorded["justification"] and recorded["evidence"] == "flight report 2026-114"
    assert (reviewed["record_event"], reviewed["actor_user_id"]) == ("reviewed", "reviewer")
    for event in (recorded, reviewed):
        granted = farm.sql(
            "SELECT user_id FROM user_specialty_events WHERE event_seq=$1",
            event["authority_event_seq"],
            role="owner",
        )
        assert granted == event["actor_user_id"]
    assert "file://" not in str(seen)


@pytest.mark.parametrize("check", CHECKS)
def test_a_failed_or_missing_check_never_passes(farm, check):
    farm.image()
    checks = {c: {"passed": c != check, "finding": "looked at"} for c in CHECKS}
    assert farm.record(checks=checks, passed=True).status_code == 422
    unknown = checks | {check: {"passed": None, "finding": "not looked at"}}
    assert farm.record(checks=unknown, passed=False).status_code == 422
    del checks[check]
    assert farm.record(checks=checks, passed=True).status_code == 422
    made = farm.record(failed=[check])
    assert made.status_code == 201
    assert farm.review(made.json()["record_id"]).status_code == 201
    _reason(farm, "drone_quality_inspection_failed")


def test_the_lab_can_refuse_an_inspection(farm):
    farm.image()
    made = farm.record()
    assert farm.review(made.json()["record_id"], passed=False).status_code == 201
    _reason(farm, "drone_quality_review_failed")


def test_a_record_speaks_for_its_own_image_only(farm, client, tmp_path):
    farm.accepted_image()
    other_day = (datetime.now(UTC).date() - timedelta(days=2)).isoformat()
    farm.image(index="savi")
    _reason(farm, "drone_quality_record_missing", index="savi")

    # Another field and another tenant, with an image of the same flight, day and index.
    stranger = Farm(client, tmp_path)
    stranger.image()
    _reason(stranger, "drone_quality_record_missing")
    stranger.grant("inspector")
    record = farm.seen()["events"][0]["event_id"]
    assert stranger.seen()["events"] == []
    stranger.grant("reviewer", specialty=LAB)
    assert stranger.follow(record, "withdrawal").status_code == 404
    assert farm.record(field=stranger.field, product_sha256="0" * 64).status_code == 404
    assert farm.readers() == (True, set())

    # A newer flight has no record: the older accepted image does not speak for it.
    farm.image(scene="flight-2", day=other_day)
    grid = client.get(
        f"/v1/fields/{farm.field}/indicator-grid", headers=farm.service, params={"index": "ndvi"}
    ).json()
    assert grid["date"] == other_day
    assert "drone_quality_record_missing" in grid["indicator_product"]["quality_gate_reasons"]


@pytest.mark.parametrize(
    "change",
    [
        "geometry_revision = geometry_revision + 1",
        "geometry_revision = NULL",
        "field_geometry_hash = repeat('0', 64)",
        "scene_id = 'flight-9'",
    ],
    ids=["later revision", "unknown revision", "other outline", "other flight"],
)
def test_a_record_does_not_follow_the_image_to_another_boundary_or_flight(farm, change):
    farm.accepted_image()
    farm.sql(f"UPDATE raster_assets SET {change} WHERE field_id=$1", farm.field)
    _reason(farm, "drone_quality_record_of_another_image")


def test_an_outline_known_to_neither_side_is_no_match(farm):
    """The table does not ask for the outline's digest, so only the reader can notice that image
    and inspection both lack it. Two unknowns are not the same field."""
    farm.image()
    farm.sql("UPDATE raster_assets SET field_geometry_hash=NULL WHERE field_id=$1", farm.field)
    made = farm.record()
    assert made.status_code == 201, made.text
    assert farm.review(made.json()["record_id"]).status_code == 201
    held = "SELECT count(*) FROM drone_quality_events WHERE field_id=$1 AND record_event='recorded'"
    assert farm.sql(held + " AND field_geometry_hash IS NULL", farm.field) == 1
    _reason(farm, "drone_quality_record_of_another_image")


def test_the_same_file_listed_under_another_index_or_day_has_no_record(farm):
    farm.accepted_image()
    move = "UPDATE raster_assets SET {} WHERE field_id=$1"
    farm.sql(move.format("index_name='savi'"), farm.field)
    _reason(farm, "drone_quality_record_missing", index="savi")
    before = (datetime.now(UTC).date() - timedelta(days=5)).isoformat()
    farm.sql(move.format(f"index_name='ndvi', acquisition_date='{before}'"), farm.field)
    _reason(farm, "drone_quality_record_missing", day=before)


def test_the_same_file_listed_under_another_field_has_no_record(farm):
    farm.accepted_image()
    neighbour = Farm(farm.client, farm.folder, tenant=farm.tenant)
    neighbour.image()
    uri = farm.sql("SELECT cog_uri FROM raster_assets WHERE field_id=$1", farm.field)
    farm.sql("UPDATE raster_assets SET cog_uri=$2 WHERE field_id=$1", neighbour.field, uri)
    _reason(neighbour, "drone_quality_record_missing")
    assert farm.readers() == (True, set())


@pytest.mark.parametrize("mask", [None, "sentinel2_scl/2"], ids=["no mask", "a known mask"])
@pytest.mark.parametrize("index", ["ndvi", "savi"])
def test_a_reported_cloud_of_zero_does_not_stand_in_for_the_inspection(farm, index, mask):
    farm.image(index=index)
    farm.sql(
        "UPDATE raster_assets SET cloud_pct=0, qa_mask_version=$2, provenance="
        "jsonb_set(provenance, '{stats,cloud_mask_applied}', 'true') WHERE field_id=$1",
        farm.field,
        mask,
    )
    _reason(farm, "drone_quality_record_missing", index=index)
    made = farm.record(index=index)
    _reason(farm, "drone_quality_record_not_reviewed", index=index)
    assert farm.review(made.json()["record_id"]).status_code == 201
    assert farm.readers(index) == (True, set())
    assert farm.follow(made.json()["record_id"], "withdrawal").status_code == 201
    _reason(farm, "drone_quality_record_withdrawn", index=index)


def test_a_pipeline_that_reports_no_cloud_does_not_publish_a_drone_measurement(farm, monkeypatch):
    """None does so today: a drone image has no strategy. One that did would change nothing."""
    import raster_cloud_mask_strategies as strategies

    unmasked = strategies.NoOpCloudMaskStrategy.apply

    def says_clear(self, **given):
        return dataclasses.replace(unmasked(self, **given), cloud_pct=0.0)

    monkeypatch.setattr(strategies.NoOpCloudMaskStrategy, "apply", says_clear)
    farm.image()
    assert farm.sql("SELECT cloud_pct FROM raster_assets WHERE field_id=$1", farm.field) == 0
    _reason(farm, "drone_quality_record_missing")
    sent = "SELECT payload->>'{}' FROM raster_observation_outbox WHERE payload->>'field_id'=$1"
    assert farm.sql(sent.format("cloud_pct"), farm.field) == "0.0"
    assert farm.sql(sent.format("quality_gate_passed"), farm.field) == "false"


def _offers(farm):
    """What the canonical store is offered of the field, oldest first."""
    rows = farm.sql(
        "SELECT json_agg(payload ORDER BY id)::text FROM raster_observation_outbox"
        " WHERE field_id=$1",
        farm.field,
    )
    return [(o["qa_mask_version"], o["quality_gate_passed"]) for o in json.loads(rows)], json.loads(
        rows
    )


def test_an_inspection_reaches_the_canonical_store_and_so_does_its_withdrawal(farm):
    farm.image()
    assert _offers(farm)[0] == [(None, False)]
    record = farm.record().json()["record_id"]
    assert len(_offers(farm)[0]) == 1  # recorded is not reviewed
    answer = farm.review(record)
    assert (answer.status_code, answer.json()["observation_offered"]) == (201, True)
    name = f"drone-quality-record/{record}"
    grid = farm.client.get(
        f"/v1/fields/{farm.field}/indicator-grid",
        headers=farm.service,
        params={"index": "ndvi", "date": DAY},
    ).json()
    product = grid["indicator_product"]["provenance"]
    seen, offered = _offers(farm)
    assert seen == [(None, False), (name, True)]
    # indicators-service finds the row by what raster's own answer about the image names.
    assert grid["grid_identity"]["geometry_revision"] == offered[1]["geometry_revision"]
    for part in ("algorithm_version", "qa_mask_version"):
        assert product[part] == offered[1][part], part
    assert farm.follow(record, "withdrawal").status_code == 201
    seen, offered = _offers(farm)
    assert seen == [(None, False), (name, True), (f"{name}/withdrawn", False)]
    changes = {"qa_mask_version", "quality_gate_passed"}
    same = [{k: v for k, v in o.items() if k not in changes} for o in offered]
    assert same[0] == same[1] == same[2]


def test_a_newer_record_of_the_image_ends_the_acceptance_of_the_older_one(farm):
    farm.image(scene="flight-2", index="savi")
    other = farm.record(index="savi", scene_id="flight-2").json()["record_id"]
    assert farm.review(other).json()["observation_offered"] is True
    first = farm.accepted_image()
    second = farm.record().json()["record_id"]
    names = [f"drone-quality-record/{r}" for r in (other, first, second)]
    ended = [(None, False), (names[0], True), (None, False), (names[1], True)]
    ended += [(f"{names[1]}/superseded", False)]
    assert _offers(farm)[0] == ended
    _reason(farm, "drone_quality_record_not_reviewed")
    assert farm.review(second).json()["observation_offered"] is True
    assert farm.follow(second, "withdrawal").status_code == 201
    third = farm.record().json()["record_id"]
    ended += [(names[2], True), (f"{names[2]}/withdrawn", False)]
    assert _offers(farm)[0] == ended
    # A late review of a record that is no longer the newest offers nothing, and says so also
    # when the newest is accepted.
    fourth = farm.record().json()["record_id"]
    assert farm.review(fourth).json()["observation_offered"] is True
    assert farm.review(third).json()["observation_offered"] is False
    assert _offers(farm)[0] == ended + [(f"drone-quality-record/{fourth}", True)]


def _listed_again(farm, column, value):
    """The accepted image's own row once more, with another ``column``."""
    copied = "field_id,tenant_id,scene_id,acquisition_date,satellite,index_name,cog_uri,provenance"
    copied += ",asset_status,geometry_revision,field_geometry_hash,product_identity_key"
    shown = copied.replace(column, "$2").replace("product_identity_key", "$3")
    kind = "::date" if column == "acquisition_date" else "::text"
    farm.sql(
        f"INSERT INTO raster_assets({copied}) SELECT {shown.replace('$2', '$2::text' + kind)}"
        " FROM raster_assets WHERE field_id=$1 AND scene_id='flight-1' ORDER BY id LIMIT 1",
        farm.field,
        value,
        f"{farm.field} listed as {value}",
    )


def test_a_record_ends_and_offers_nothing_of_another_flight_index_or_day(farm):
    first = farm.accepted_image()
    farm.image(scene="flight-2")
    assert farm.record(scene_id="flight-2").status_code == 201
    said = [(None, False), (f"drone-quality-record/{first}", True), (None, False)]
    assert _offers(farm)[0] == said
    before = (datetime.now(UTC).date() - timedelta(days=5)).isoformat()
    _listed_again(farm, "index_name", "savi")
    other = farm.record(index="savi").json()["record_id"]
    _listed_again(farm, "acquisition_date", before)
    assert farm.record(capture_date=before).status_code == 201
    assert _offers(farm)[0] == said
    # What the row carries was published as ndvi, so nothing is offered as savi.
    assert farm.review(other).json()["observation_offered"] is False
    again = farm.record().json()["record_id"]
    assert farm.review(again).json()["observation_offered"] is True
    said += [(f"drone-quality-record/{first}/superseded", False)]
    said += [(f"drone-quality-record/{again}", True)]
    assert _offers(farm)[0] == said


def test_an_image_of_an_older_boundary_is_not_offered_and_its_withdrawal_is_kept(farm):
    farm.image()
    record = farm.record().json()["record_id"]
    farm.sql(
        "UPDATE fields SET geometry=$2::jsonb WHERE field_id=$1",
        farm.field,
        json.dumps(_geometry(west=WEST + 300, east=EAST + 300)),
    )
    late = farm.review(record)
    assert (late.status_code, late.json()["observation_offered"]) == (201, False)
    assert farm.follow(record, "withdrawal").status_code == 201
    assert _offers(farm)[0] == [(None, False)]


def test_a_boundary_saved_again_is_a_new_one(farm):
    farm.accepted_image()
    assert farm.readers() == (True, set())
    # The same outline as before: what was cut for the first saving is not cut for the last.
    farm.sql(
        "INSERT INTO field_geometry_history(tenant_id,field_id,revision,geometry)"
        " SELECT tenant_id,field_id,revision+1,geometry FROM field_geometry_history"
        " WHERE field_id=$1",
        farm.field,
    )
    _reason(farm, "drone_quality_record_of_another_image")
    farm.accepted_image()
    assert farm.readers() == (True, set())


def test_an_image_that_is_no_longer_current_is_not_offered(farm):
    farm.image()
    record = farm.record().json()["record_id"]
    farm.sql("UPDATE raster_assets SET asset_status='stale' WHERE field_id=$1", farm.field)
    assert farm.review(record).json()["observation_offered"] is False
    assert _offers(farm)[0] == [(None, False)]


def test_only_what_the_readers_accept_is_offered_as_accepted(farm):
    farm.image(valid=30)
    record = farm.record().json()["record_id"]
    assert farm.review(record).json()["observation_offered"] is True
    # Inspected, and still too small a share of the field.
    assert _offers(farm)[0][-1] == (f"drone-quality-record/{record}", False)

    farm.image(scene="flight-2", index="savi")
    record = farm.record(index="savi", scene_id="flight-2").json()["record_id"]
    refused = farm.review(record, passed=False)
    assert (refused.status_code, refused.json()["observation_offered"]) == (201, False)

    record = farm.record(index="savi", scene_id="flight-2").json()["record_id"]
    stored = farm.sql(
        "SELECT cog_uri FROM raster_assets WHERE field_id=$1 AND index_name='savi'", farm.field
    )[7:]
    kept = Path(stored).read_bytes()
    Path(stored).write_bytes(kept + b"0")
    late = farm.review(record)
    assert (late.status_code, late.json()["observation_offered"]) == (201, False)
    assert len(_offers(farm)[0]) == 3

    # An image that cannot be read can still be refused.
    Path(stored).write_bytes(kept)
    record = farm.record(index="savi", scene_id="flight-2").json()["record_id"]
    Path(stored).unlink()
    assert farm.review(record).status_code == 503
    refused = farm.review(record, passed=False)
    assert (refused.status_code, refused.json()["observation_offered"]) == (201, False)


NEXT_DAY = (datetime.fromisoformat(DAY) + timedelta(days=1)).date().isoformat()


@pytest.mark.parametrize(
    "key,value",
    [
        ("tenant_id", "00000000-0000-4000-8000-000000000001"),
        ("field_id", "another"),
        ("scene_id", "another-flight"),
        ("indicator", "ndre"),
        ("geometry_revision", 2),
        ("geometry_revision", None),
        ("geometry_revision", True),
        ("cog_uri", "file:///another-product.tif"),
        ("product_identity_key", "another-product"),
        ("product_identity_key", None),
        ("acquired_at", f"{DAY}T01:00:00+03:00"),
        ("acquired_at", "0001-01-01T01:00:00+03:00"),
        ("acquired_at", "invalid"),
        ("acquired_at", None),
    ],
)
def test_the_observation_of_another_product_is_not_offered(farm, key, value, caplog):
    """What it says is intact, by its digest; it is of another image than the one inspected."""
    farm.image()
    other = Farm(farm.client, farm.folder, tenant=farm.tenant)
    record = farm.record().json()["record_id"]
    _say_of_the_image(farm, **{key: other.field if value == "another" else value})
    answer = farm.review(record)
    assert (answer.status_code, answer.json()["observation_offered"]) == (201, False)
    assert "is of another product or day" in caplog.text
    assert _offers(farm)[0] == [(None, False)]
    count = "SELECT count(*) FROM raster_observation_outbox WHERE field_id=$1"
    assert farm.sql(count, other.field) == 0


@pytest.mark.parametrize(
    "stored",
    [
        "NULL",
        "'null'",
        "'[]'",
        "'\"text\"'",
        "'7'",
        "provenance || '{\"observation_payload\": []}'",
        'provenance || \'{"observation_payload": "text"}\'',
        "jsonb_set(provenance, '{observation_payload,valid_pixel_ratio}', '1e5000')",
        "jsonb_set(provenance, '{observation_payload,valid_pixel_ratio}', '0.5')",
        "provenance - 'observation_payload_sha256'",
        "jsonb_set(provenance, '{observation_payload}', "
        "(repeat('[', 14000) || repeat(']', 14000))::jsonb)",
    ],
)
def test_a_review_is_kept_where_what_was_said_of_the_image_cannot_be_read(farm, stored, caplog):
    """The person's verdict stands; what nobody can read is offered to no one."""
    farm.image()
    record = farm.record().json()["record_id"]
    farm.sql(
        f"UPDATE raster_assets SET provenance = ({stored})::jsonb WHERE field_id=$1", farm.field
    )
    answer = farm.review(record)
    assert (answer.status_code, answer.json().get("observation_offered")) == (201, False)
    assert "is missing or altered" in caplog.text
    kept = "SELECT passed FROM drone_quality_events WHERE record_id=$1::uuid"
    assert farm.sql(kept, record) is True
    assert _offers(farm)[0] == [(None, False)]


def test_a_share_no_number_holds_is_no_share(farm):
    """Intact by its digest, and still no measure of the field: kept, and not a passed gate."""
    farm.image()
    record = farm.record().json()["record_id"]
    _say_of_the_image(farm, valid_pixel_ratio=10**310)
    farm.sql(
        "UPDATE raster_assets SET provenance = provenance - 'field_coverage' WHERE field_id=$1",
        farm.field,
    )
    answer = farm.review(record)
    assert answer.status_code == 201, answer.text
    assert farm.sql("SELECT passed FROM drone_quality_events WHERE record_id=$1::uuid", record)
    assert not any(passed for _, passed in _offers(farm)[0])


def _say_of_the_image(farm, **changes):
    stored = "SELECT (provenance->'observation_payload')::text FROM raster_assets WHERE field_id=$1"
    said = json.loads(farm.sql(stored, farm.field)) | changes
    farm.sql(
        "UPDATE raster_assets SET provenance = provenance || jsonb_build_object("
        "'observation_payload',$2::jsonb,'observation_payload_sha256',$3::text) WHERE field_id=$1",
        farm.field,
        json.dumps(said),
        drone_quality_records.outbox.payload_sha256(said),
    )


def test_a_product_without_an_identity_is_not_offered(farm):
    farm.image()
    record = farm.record().json()["record_id"]
    _say_of_the_image(farm, product_identity_key=None)
    farm.sql("UPDATE raster_assets SET product_identity_key=NULL WHERE field_id=$1", farm.field)
    answer = farm.review(record)
    assert (answer.status_code, answer.json()["observation_offered"]) == (201, False)


@pytest.mark.parametrize(
    "said",
    [
        {"acquired_at": f"{NEXT_DAY}T01:00:00+03:00"},
        {"acquired_at": DAY},
        {"tenant_id": str.upper},
    ],
    ids=["another zone", "a day", "capitals"],
)
def test_the_same_product_written_otherwise_is_offered(farm, said):
    farm.image()
    record = farm.record().json()["record_id"]
    _say_of_the_image(farm, **{k: v(farm.tenant) if callable(v) else v for k, v in said.items()})
    assert farm.review(record).json()["observation_offered"] is True
    assert _offers(farm)[0][-1] == (f"drone-quality-record/{record}", True)


@pytest.mark.parametrize("taken", [f"{DAY}T23:30:00Z", f"{NEXT_DAY}T01:00:00+03:00"])
def test_an_image_taken_near_midnight_is_offered(farm, taken):
    farm.image(day=taken)
    record = farm.record().json()["record_id"]
    assert farm.review(record).json()["observation_offered"] is True


def test_a_review_is_kept_only_with_its_offer(farm, monkeypatch):
    farm.image()
    record = farm.record().json()["record_id"]
    stored = Path(farm.sql("SELECT cog_uri FROM raster_assets WHERE field_id=$1", farm.field)[7:])
    away = stored.with_suffix(".away")
    stored.rename(away)
    assert farm.review(record).status_code == 503
    away.rename(stored)

    async def down(conn, payload):
        raise OSError("outbox down")

    with monkeypatch.context() as broken:
        broken.setattr(drone_quality_records.outbox, "enqueue_in_transaction", down)
        assert farm.review(record).status_code == 503
    assert [e["record_event"] for e in farm.seen()["events"]] == ["recorded"]
    assert farm.review(record).json()["observation_offered"] is True


def test_what_ends_an_acceptance_is_kept_though_the_outbox_is_down(farm, monkeypatch):
    first = farm.accepted_image()
    offered = [(None, False), (f"drone-quality-record/{first}", True)]

    async def down(conn, payload):
        await conn.execute("SELECT 1/0")  # the database's own error, inside the transaction

    with monkeypatch.context() as broken:
        broken.setattr(drone_quality_records.outbox, "enqueue_in_transaction", down)
        ended = farm.follow(first, "withdrawal")
        assert (ended.status_code, ended.json()["observation_end_pending"]) == (201, True)
        _reason(farm, "drone_quality_record_withdrawn")
        assert _offers(farm)[0] == offered
        assert farm.record(passed=False).json()["observation_end_pending"] is True
    # The next record of the image offers the end that is missing, once.
    for _ in range(2):
        assert farm.record().json()["observation_end_pending"] is False
        assert _offers(farm)[0] == offered + [(f"drone-quality-record/{first}/superseded", False)]


def test_withdrawing_an_older_record_says_nothing_after_a_newer_acceptance(farm):
    first = farm.accepted_image()
    second = farm.record().json()["record_id"]
    assert farm.review(second).json()["observation_offered"] is True
    before = _offers(farm)[0]
    assert before[-1] == (f"drone-quality-record/{second}", True)
    late = farm.follow(first, "withdrawal")
    assert (late.status_code, late.json()["observation_end_pending"]) == (201, False)
    assert _offers(farm)[0] == before
    assert farm.readers() == (True, set())


@pytest.mark.parametrize(
    "change", ["- 'observation_payload'", '|| \'{"observation_payload_sha256":"0"}\'']
)
def test_an_image_published_before_its_payload_was_kept_is_accepted_and_not_offered(farm, change):
    farm.image()
    farm.sql(
        f"UPDATE raster_assets SET provenance=provenance {change} WHERE field_id=$1", farm.field
    )
    answer = farm.review(farm.record().json()["record_id"])
    assert (answer.status_code, answer.json()["observation_offered"]) == (201, False)
    assert farm.readers() == (True, set())
    assert _offers(farm)[0] == [(None, False)]


def test_the_image_is_read_before_anything_is_locked(farm, monkeypatch):
    farm.image()
    record = farm.record().json()["record_id"]
    drone_quality._digests.clear()
    order, sha256, hold = [], drone_quality.object_store.sha256, drone_quality_records._hold

    def read(*of):
        order.append("read")
        return sha256(*of)

    async def held(*of):
        order.append("lock")
        await hold(*of)

    monkeypatch.setattr(drone_quality.object_store, "sha256", read)
    monkeypatch.setattr(drone_quality_records, "_hold", held)
    assert farm.review(record).json()["observation_offered"] is True
    assert order == ["read", "lock"]


def test_a_newer_record_waits_for_a_review_under_way(farm, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    farm.image()
    first = farm.record().json()["record_id"]
    with ThreadPoolExecutor(1) as pool:
        judged, begun = drone_quality.judged, []

        async def meanwhile(records, layer):
            if not begun:
                begun.append(pool.submit(farm.record))
                await asyncio.sleep(1.5)
                assert not begun[0].done()
            return await judged(records, layer)

        with monkeypatch.context() as during:
            during.setattr(drone_quality, "judged", meanwhile)
            assert farm.review(first).json()["observation_offered"] is True
        assert begun[0].result(timeout=20).status_code == 201
    name = f"drone-quality-record/{first}"
    assert _offers(farm)[0] == [(None, False), (name, True), (f"{name}/superseded", False)]


def test_a_satellite_image_measured_clear_needs_no_inspection(farm):
    farm.image(source="sentinel2_l2a")
    assert farm.readers() == (False, {"cloud_not_accounted_for"})
    farm.sql("UPDATE raster_assets SET cloud_pct=0 WHERE field_id=$1", farm.field)
    assert farm.readers() == (True, set())


def test_a_record_is_of_these_bytes(farm):
    farm.accepted_image()
    stored = Path(farm.sql("SELECT cog_uri FROM raster_assets WHERE field_id=$1", farm.field)[7:])
    inspected = stored.read_bytes()
    farm.image(scene="flight-2", index="savi")
    other = farm.sql(
        "SELECT cog_uri FROM raster_assets WHERE field_id=$1 AND index_name='savi'", farm.field
    )
    stored.write_bytes(Path(other[7:]).read_bytes())
    _reason(farm, "drone_quality_image_bytes_differ")
    digest = farm.seen()["events"][0]["product_sha256"]
    assert farm.record(product_sha256=digest).status_code == 409
    stored.write_bytes(inspected)
    assert farm.readers() == (True, set())


def _beside(image, kind):
    """A side file that changes what GDAL reads of ``image``; the image keeps its bytes."""
    side = Path(f"{image}{kind}")
    if kind == ".aux.xml":
        side.write_text(
            '<PAMDataset><PAMRasterBand band="1"><Scale>9</Scale></PAMRasterBand></PAMDataset>'
        )
        return side
    with rasterio.open(image) as whole:
        half = 1 if kind == ".msk" else 2
        profile = {"width": whole.width // half, "height": whole.height // half, "count": 1}
    profile |= {"driver": "GTiff", "dtype": "uint8" if kind == ".msk" else "float32"}
    with rasterio.open(side, "w", **profile) as ds:
        ds.update_tags(INTERNAL_MASK_FLAGS_1="2")
        ds.write(np.zeros((1, ds.height, ds.width), profile["dtype"]))
    return side


@pytest.mark.parametrize("kind", [".aux.xml", ".ovr", ".msk"])
def test_a_side_file_the_digest_does_not_cover_refuses_the_image(farm, monkeypatch, kind):
    farm.accepted_image()
    stored = Path(farm.sql("SELECT cog_uri FROM raster_assets WHERE field_id=$1", farm.field)[7:])
    inspected = stored.read_bytes()
    with monkeypatch.context() as during:
        _between_verdict_and_pixels(
            during,
            happens=lambda: _beside(stored, kind),
            before=lambda: Path(f"{stored}{kind}").unlink(missing_ok=True),
        )
        _reason(farm, "drone_quality_image_has_side_files")
    side = _beside(stored, kind)
    assert stored.read_bytes() == inspected
    _reason(farm, "drone_quality_image_has_side_files")
    shown = farm.seen()["images"][0]
    assert shown["product_sha256"] is None
    assert shown["unreadable"] == "drone_quality_image_has_side_files"
    refused = farm.record(product_sha256="0" * 64)
    assert refused.status_code == 409
    assert refused.json()["detail"] == {"error": "drone_quality_image_has_side_files"}
    side.unlink()
    assert farm.readers() == (True, set())


@pytest.mark.parametrize("missing", ["crs", "transform"])
def test_an_image_without_a_georeference_is_not_recorded(farm, missing):
    farm.image()
    stored = Path(farm.sql("SELECT cog_uri FROM raster_assets WHERE field_id=$1", farm.field)[7:])
    with rasterio.open(stored) as ds:
        profile, pixels = (
            {k: ds.profile[k] for k in ("width", "height", "count", "dtype")},
            ds.read(),
        )
        placed = {"crs": ds.crs, "transform": ds.transform}
    del placed[missing]
    with rasterio.open(stored, "w", driver="GTiff", **profile, **placed) as ds:
        ds.write(pixels)
    assert farm.seen()["images"][0]["reference_system"] is None
    refused = farm.record()
    assert refused.status_code == 409
    assert refused.json()["detail"] == {"error": "drone_image_not_georeferenced"}


def _received(farm, kind, path, **said):
    answer = farm.client.post(
        f"/v1/upload/{kind}",
        headers=farm.service,
        files={"file": ("ortho.tif", path.read_bytes())},
        data={"tenant_id": farm.tenant} | said,
    )
    assert answer.status_code == 200, answer.text
    return Path(answer.json()["raster_url"][7:])


def _refused_as_satellite(farm, path):
    job = farm.process(f"file://{path}", **SCENE)
    if job["status"] == "completed":
        return False
    assert job["error_message"] == "drone_upload_declared_as_another_source", job
    assert job["publication_eligible"] is False
    return True


# A scene class band that says "no cloud" everywhere accounts for the cloud of a satellite image.
SCENE = {"source": "sentinel2_l2a", "bands": {"red": 1, "nir": 2, "scl": 3}}


@pytest.mark.parametrize(
    "how", ["as received", "renamed", "sent again", "before the digests", "linked"]
)
def test_a_drone_upload_does_not_pass_for_a_satellite_image(farm, how):
    path = _received(farm, "drone", farm.mosaic(clear=True))
    if how == "renamed":
        (Path(farm.folder) / "scenes").mkdir()
        path = path.rename(Path(farm.folder) / "scenes" / "S2A_scene.tif")
    elif how == "sent again":
        path = _received(farm, "raster", path)
    elif how in ("before the digests", "linked"):
        for mark in (Path(farm.folder) / "drone_uploads").glob("*/*"):
            mark.unlink()
        if how == "linked":
            link = Path(farm.folder) / "S2A_scene.tif"
            link.symlink_to(path)
            path = link
    assert _refused_as_satellite(farm, path)
    # What it is can still be processed, and then waits for its inspection in every reader.
    assert farm.process(f"file://{path}")["status"] == "completed"
    _reason(farm, "drone_quality_record_missing")
    assert _refused_as_satellite(farm, path)
    _reason(farm, "drone_quality_record_missing")


def test_an_accepted_drone_image_is_shown_and_no_change_is_inferred_through_it(farm):
    """ADR-0061: its camera gives other figures than a satellite's for the same crop."""
    farm.accepted_image()
    first_of_month = datetime.fromisoformat(DAY).date().replace(day=1)
    old, new = (str(first_of_month - timedelta(days=d)) for d in (40, 10))  # two other months
    for captured in (old, new):
        scene = _received(farm, "raster", farm.mosaic(clear=True))
        job = farm.process(f"file://{scene}", scene=f"S2 {captured}", day=captured, **SCENE)
        assert job["status"] == "completed", job

    def series(*days, **more):
        answer = farm.client.get(
            f"/v1/fields/{farm.field}/timeseries",
            headers=farm.service,
            params={"index": "ndvi", "dates": ",".join(days)} | more,
        )
        assert answer.status_code == 200, answer.text
        return answer.json()

    def change(a, b):
        answer = farm.client.post(
            f"/v1/fields/{farm.field}/change",
            headers=farm.service,
            json={"index": "ndvi", "date_a": a, "date_b": b, "grid": 16},
        )
        return answer.json().get("reason_codes") or []

    whole = series(old, new, DAY, validated_ndvi=True)
    shown = {p["datetime"]: p.get("drone_image", False) for p in whole["points"]}
    assert shown == {old: False, new: False, DAY: True}
    months = [m["month"] for m in whole["monthly_composite"]]
    assert months == [old[:7], new[:7]] and whole["trend"]["points"] == 2

    masked = series(old, new, DAY, common_mask=True)
    told = {s["datetime"]: s["reason"] for s in masked["common_mask"]["scenes"]}
    assert told == {old: None, new: None, DAY: "drone_image"}
    pair = series(new, DAY, common_mask=True)
    assert pair["common_mask"]["status"] != "ok" and pair["trend"].get("slope") is None

    camera = "change_grid_different_cameras"
    assert camera in change(new, DAY) and camera in change(DAY, old)
    assert camera not in change(old, new) and camera not in change(DAY, DAY)

    def grid(day):
        answer = farm.client.get(
            f"/v1/fields/{farm.field}/indicator-grid",
            headers=farm.service,
            params={"index": "ndvi", "date": day, "grid": 16},
        )
        return answer.json()

    def detect(before, after):
        # As the remote-sensing skill tells its caller to: two grids and the identity of each.
        sides = {"before": grid(before), "after": grid(after)}
        body = {"field_id": farm.field, "index": "ndvi"}
        for name, day in (("before", before), ("after", after)):
            body[f"date_{name}"] = day
            body[f"grid_{name}"] = sides[name]["grid"]
            body[f"grid_{name}_identity"] = sides[name]["grid_identity"]
        return farm.client.post("/v1/change/detect", headers=farm.service, json=body)

    assert grid(DAY)["grid_identity"]["camera"] == "drone"
    assert "camera" not in grid(new)["grid_identity"]
    refused = detect(new, DAY)
    assert refused.status_code == 422 and camera in refused.text
    alike = detect(old, new)
    assert alike.status_code == 200 and "camera" not in alike.json()["grid_identity"], alike.text


def test_the_farm_sets_how_small_an_ndvi_change_the_map_calls_a_change(farm):
    """ADR-0064: the farm's number, then the request's; what cannot be read is said."""
    first_of_month = datetime.fromisoformat(DAY).date().replace(day=1)
    old, new = (str(first_of_month - timedelta(days=d)) for d in (40, 10))
    for captured in (old, new):
        scene = _received(farm, "raster", farm.mosaic(clear=True))
        job = farm.process(f"file://{scene}", scene=f"S2 {captured}", day=captured, **SCENE)
        assert job["status"] == "completed", job

    def thresholds(index="ndvi", **more):
        answer = farm.client.post(
            f"/v1/fields/{farm.field}/change",
            headers=farm.service,
            json={"index": index, "date_a": old, "date_b": new, "grid": 16, **more},
        ).json()
        assert answer["real_data"] is True, answer
        return answer["thresholds"]["slight"], answer["thresholds"]["slight_from"]

    def accept(value):
        farm.sql(
            "INSERT INTO settings (setting_id, tenant_id, scope, key, value) VALUES"
            " ('set_' || gen_random_uuid(), $1::uuid, 'farm', 'fs1:' || $2::text || ':ndvi',"
            " jsonb_build_object('farm_id', $2::text, 'version', 1, 'value', $3::jsonb))"
            " ON CONFLICT (tenant_id, scope, key) DO UPDATE SET value = EXCLUDED.value",
            farm.tenant,
            on,
            json.dumps(value),
        )

    on = f"fm-{farm.field}"[:50]
    accept({"value": 0.05, "decided_by": "Dr A., report 12"})
    assert thresholds() == (0.1, "service_default"), "the field is on no farm"
    farm.sql(
        "INSERT INTO farms (farm_id, name, tenant_id) VALUES ($1::text, $1::text, $2::uuid)",
        on,
        farm.tenant,
    )
    farm.sql("UPDATE fields SET farm_id = $1 WHERE field_id = $2", on, farm.field)
    accept({})
    assert thresholds() == (0.1, "service_default")
    accept({"value": 0.05, "decided_by": "Dr A., report 12"})
    assert thresholds() == (0.05, "farm_setting")
    assert thresholds(slight_threshold=0.08) == (0.08, "request")
    accept({"value": 9, "decided_by": "typed around the route"})
    assert thresholds() == (0.1, "service_default_farm_value_unread")
    accept({})
    assert thresholds() == (0.1, "service_default")


def test_several_indices_at_once_do_not_get_a_drone_upload_past_the_rule(farm):
    path = _received(farm, "drone", farm.mosaic(clear=True))
    answer = farm.client.post(
        "/v1/process/batch",
        headers=farm.service,
        json={
            "tenant_id": farm.tenant,
            "field_id": farm.field,
            "raster_url": f"file://{path}",
            "indicators": ["ndvi", "savi"],
            "source_format": SCENE["source"],
            "bands": SCENE["bands"],
            "scene_id": "flight-1",
            "capture_datetime": DAY,
        },
    )
    assert answer.status_code == 200, answer.text
    job = raster_runtime_state.JOBS.get(answer.json()["job_id"])
    assert job["status"] != "completed", job
    told = json.dumps(job, default=str)
    assert told.count("drone_upload_declared_as_another_source") >= 2, told
    assert farm.sql("SELECT count(*) FROM raster_assets WHERE field_id=$1", farm.field) == 0


def test_one_tenants_upload_says_nothing_to_another(farm, client, tmp_path):
    mosaic = farm.mosaic(clear=True)
    _received(farm, "drone", mosaic)
    stranger = Farm(client, tmp_path)
    assert not _refused_as_satellite(stranger, _received(stranger, "raster", mosaic))
    assert stranger.readers() == (True, set())
    # Nor can the stranger take the mark back; the tenant's own id may be written in any form.
    _received(stranger, "raster", mosaic, not_a_drone_image="true")
    path = _received(farm, "raster", mosaic)
    assert _refused_as_satellite(farm, path)
    other_form = farm.tenant.replace("-", "").upper()
    assert drone_quality.was_uploaded(str(path), farm.folder, other_form)


def test_a_mistaken_upload_is_taken_back_by_the_tenant_that_made_it(farm):
    scene = farm.mosaic(clear=True)
    mistaken = _received(farm, "drone", scene)
    assert _refused_as_satellite(farm, _received(farm, "raster", scene))
    path = _received(farm, "raster", scene, not_a_drone_image="true")
    assert not _refused_as_satellite(farm, path)
    assert farm.readers() == (True, set())
    # The first copy keeps its name, what was withdrawn stays, and sending it again marks it again.
    assert _refused_as_satellite(farm, mistaken)
    assert len(list(Path(farm.folder).glob("drone_uploads/*/*.withdrawn.*"))) == 1
    _received(farm, "drone", scene)
    assert _refused_as_satellite(farm, path)


def _sent(farm, kind, header=None, **form):
    """The answer to an upload that names its tenant in the header, the form, both or neither."""
    return farm.client.post(
        f"/v1/upload/{kind}",
        headers={"X-Agent-Token": SERVICE} | ({"X-Tenant-Id": header} if header else {}),
        files={"file": ("scene.tif", farm.mosaic(clear=True).read_bytes())},
        data=form,
    )


@pytest.mark.parametrize("kind", ["drone", "raster"])
def test_an_upload_is_of_a_tenant_that_can_be_told(farm, kind):
    before = {p for p in Path(farm.folder).rglob("*") if p.name.startswith(("ras_", "drone_"))}
    said = {"not_a_drone_image": "true"} if kind == "raster" else {}
    for wrong in (" ", "abc", farm.tenant + "0"):
        for header in (None, farm.tenant):
            assert _sent(farm, kind, header, tenant_id=wrong, **said).status_code == 422, wrong
    assert _sent(farm, kind, **said).status_code == 422
    assert _sent(farm, kind, farm.tenant, tenant_id=str(uuid4()), **said).status_code == 403
    after = {p for p in Path(farm.folder).rglob("*") if p.name.startswith(("ras_", "drone_"))}
    assert after == before, "refused before anything is stored"


def test_the_header_and_the_form_may_write_one_tenant_differently(farm):
    for form in (farm.tenant.upper(), farm.tenant.replace("-", ""), f"urn:uuid:{farm.tenant}"):
        made = _sent(farm, "drone", farm.tenant, tenant_id=form)
        assert made.status_code == 200, made.text
        path = _received(farm, "raster", farm.mosaic(clear=True))
        assert _refused_as_satellite(farm, path), form
        told = _sent(farm, "raster", farm.tenant.upper(), tenant_id=form, not_a_drone_image="true")
        assert told.json()["drone_upload"] == "withdrawn"
        assert not _refused_as_satellite(farm, path)


def test_an_ordinary_raster_upload_needs_no_tenant(farm):
    for form in ({}, {"tenant_id": "abc"}, {"tenant_id": str(uuid4())}):
        for header in (None, farm.tenant):
            answer = _sent(farm, "raster", header, **form)
            assert answer.status_code == 200, answer.text
            assert set(answer.json()) == {"raster_url"}


def test_a_withdrawal_says_what_it_found_and_keeps_every_trace(farm, client, tmp_path, caplog):
    said = {"not_a_drone_image": "true"}
    stranger = Farm(client, tmp_path)
    assert _sent(farm, "drone", farm.tenant, tenant_id=farm.tenant).status_code == 200
    # The same words whether nobody sent it or only another tenant did.
    for asked in (stranger, Farm(client, tmp_path)):
        told = _sent(asked, "raster", asked.tenant, **said)
        assert told.json()["drone_upload"] == "none_by_this_tenant"
    for time in (1, 2):
        caplog.clear()
        told = _sent(farm, "raster", farm.tenant, **said)  # the header alone is enough
        assert told.json()["drone_upload"] == "withdrawn"
        logged = [r.getMessage() for r in caplog.records if farm.tenant in r.getMessage()]
        assert any("no drone image" in line for line in logged), caplog.text
        assert len(list(Path(farm.folder).glob("drone_uploads/*/*.withdrawn.*"))) == time
        assert _sent(farm, "raster", farm.tenant, **said).json()["drone_upload"] != "withdrawn"
        assert _sent(farm, "drone", tenant_id=farm.tenant).status_code == 200


def test_a_withdrawal_that_failed_is_not_answered_as_one(farm):
    (Path(farm.folder) / "drone_uploads").write_text("in the way")
    answer = _sent(farm, "raster", farm.tenant, not_a_drone_image="true")
    assert (answer.status_code, answer.json()["detail"]) == (500, "raster_upload_save_failed")
    assert not list(Path(farm.folder).glob("ras_*.tif"))


def test_an_upload_that_cannot_be_marked_is_not_received(farm):
    (Path(farm.folder) / "drone_uploads").write_text("in the way")
    answer = farm.client.post(
        "/v1/upload/drone",
        headers=farm.service,
        files={"file": ("ortho.tif", farm.mosaic().read_bytes())},
        data={"tenant_id": farm.tenant},
    )
    assert (answer.status_code, answer.json()["detail"]) == (500, "drone_upload_save_failed")
    assert not list(Path(farm.folder).glob("drone_*.tif"))


def test_a_pixel_size_is_that_of_the_bytes_that_were_hashed(farm, monkeypatch, tmp_path):
    image = tmp_path / "ndvi.tif"

    def write(width, height):
        with rasterio.open(
            image,
            "w",
            driver="GTiff",
            width=20,
            height=20,
            count=1,
            dtype="float32",
            crs="EPSG:32638",
            transform=from_origin(WEST, NORTH, width, height),
        ) as ds:
            ds.write(np.ones((1, 20, 20), "float32"))

    write(0.5, 2.0)
    found = drone_quality_records.measured(image.as_uri())
    assert (found["pixel_width_m"], found["pixel_height_m"]) == pytest.approx((0.5, 2.0), rel=0.01)
    size = drone_quality_records._ground_pixel_size_m

    def then_replaced(*args):
        write(3.0, 3.0)
        return size(*args)

    monkeypatch.setattr(drone_quality_records, "_ground_pixel_size_m", then_replaced)
    with pytest.raises(OSError, match="replaced"):
        drone_quality_records.measured(image.as_uri())


def test_a_satellite_scene_raster_received_is_processed_as_before(farm):
    _received(farm, "drone", farm.mosaic(valid=59, clear=True))  # as long as the scene, not it
    path = _received(farm, "raster", farm.mosaic(clear=True))
    assert not _refused_as_satellite(farm, path)
    assert farm.readers() == (True, set())


def _between_verdict_and_pixels(monkeypatch, happens, before=lambda: None):
    """Every reader takes its verdict, then this happens, then it reads the pixels."""
    judged = drone_quality.judged

    async def then(records, layer):
        await asyncio.to_thread(before)
        verdict = await judged(records, layer)
        await asyncio.to_thread(happens)
        return verdict

    monkeypatch.setattr(drone_quality, "judged", then)


def test_bytes_replaced_after_the_verdict_never_go_out_as_inspected(farm, monkeypatch):
    farm.accepted_image()
    stored = Path(farm.sql("SELECT cog_uri FROM raster_assets WHERE field_id=$1", farm.field)[7:])
    inspected = stored.read_bytes()
    farm.image(scene="flight-2", index="savi")
    uri = "SELECT cog_uri FROM raster_assets WHERE field_id=$1 AND index_name='savi'"
    other = Path(farm.sql(uri, farm.field)[7:]).read_bytes()
    assert farm.readers() == (True, set())
    _between_verdict_and_pixels(
        monkeypatch,
        happens=lambda: stored.write_bytes(other),
        before=lambda: stored.write_bytes(inspected),
    )
    _reason(farm, "drone_quality_image_bytes_differ")


@pytest.mark.parametrize(
    "change, then",
    [
        (
            "INSERT INTO drone_quality_events(tenant_id,field_id,record_event,record_id,"
            "actor_user_id,recorded_at,justification) SELECT tenant_id,field_id,'withdrawn',"
            "event_id,'inspector',now(),'taken back while it was read' FROM drone_quality_events"
            " WHERE field_id=$1 AND record_event='recorded'",
            "drone_quality_record_withdrawn",
        ),
        (
            "UPDATE raster_assets SET geometry_revision=geometry_revision+1 WHERE field_id=$1",
            "drone_quality_record_of_another_image",
        ),
    ],
    ids=["withdrawn", "boundary changed"],
)
def test_a_change_during_the_read_holds_from_the_next_read(farm, monkeypatch, change, then):
    """The inspection is read per ADR-0061. A changed image identity also cancels this read."""
    farm.accepted_image()

    def passed():
        answer = farm.client.get(
            f"/v1/fields/{farm.field}/indicator-grid", headers=farm.service, params={"date": DAY}
        )
        if answer.status_code == 503:
            assert answer.json()["detail"] == "raster_lookup_failed"
            assert "no-store" in answer.headers["Cache-Control"]
            return None
        return answer.json()["indicator_product"]["quality_gate_passed"]

    with monkeypatch.context() as during:
        _between_verdict_and_pixels(during, lambda: farm.sql(change, farm.field, user="inspector"))
        expected = None if then == "drone_quality_record_of_another_image" else True
        assert passed() is expected
    assert passed() is False
    _reason(farm, then)


def test_the_share_is_rasters_own_and_keeps_its_minimum(farm):
    farm.image(valid=30)
    made = farm.record()
    assert made.status_code == 201, made.text
    assert farm.review(made.json()["record_id"]).status_code == 201
    # The mask is accounted for; the share is what refuses, and nothing in the record lifts it.
    assert farm.readers() == (False, {"valid_pixel_share_below_minimum"})
    assert farm.record(field_valid_ratio=0.99).status_code == 422

    farm.sql(
        "UPDATE raster_assets SET provenance = provenance - 'field_coverage' WHERE field_id=$1",
        farm.field,
    )
    assert farm.readers() == (False, {"valid_pixel_share_not_measured"})
    refused = farm.record()
    assert refused.status_code == 409
    assert refused.json()["detail"] == {"error": "valid_pixel_share_not_measured"}


@pytest.mark.parametrize("source", ["custom", "sentinel2_l2a"])
def test_no_record_can_speak_for_a_satellite_image(farm, source):
    farm.image(source=source)
    assert farm.seen()["images"] == []
    refused = farm.record(product_sha256="0" * 64)
    assert refused.status_code == 404
    uri = farm.sql("SELECT cog_uri FROM raster_assets WHERE field_id=$1", farm.field)

    # Even one written straight into the table by a holder of the specialty.
    insert = (
        "INSERT INTO drone_quality_events(tenant_id,field_id,record_event,actor_user_id,"
        "recorded_at,passed,justification,evidence,checks,image_source,scene_id,index_name,"
        "capture_date,geometry_revision,field_geometry_hash,product_uri,product_sha256,"
        "field_area_m2,field_valid_ratio,pixel_width_m,pixel_height_m,reference_system)"
        " SELECT tenant_id,field_id,'recorded','inspector',now(),true,'written by hand in SQL',"
        "'no evidence',$2::jsonb,$3,scene_id,index_name,acquisition_date,geometry_revision,"
        "field_geometry_hash,cog_uri,$4,3600,1,0.5,0.5,'EPSG:32638' FROM raster_assets WHERE field_id=$1"
        " RETURNING event_id::text"
    )
    checks = json.dumps({c: {"passed": True, "finding": "ok"} for c in CHECKS})
    digest = drone_quality_records.measured(uri)["product_sha256"]
    with pytest.raises(asyncpg.CheckViolationError):
        farm.sql(insert, farm.field, checks, source, digest, user="inspector")
    forged = farm.sql(insert, farm.field, checks, "drone_orthomosaic", digest, user="inspector")
    assert farm.review(forged).status_code == 201
    assert farm.readers() == (False, {"cloud_not_accounted_for"})


def test_the_same_product_processed_again_as_satellite_is_no_drone_image(farm):
    farm.image(provider="operator-7")
    made = farm.record()
    assert farm.review(made.json()["record_id"]).status_code == 201
    assert farm.readers() == (True, set())
    farm.image(provider="operator-7", source="sentinel2_l2a")
    assert farm.sql("SELECT count(*) FROM raster_assets WHERE field_id=$1", farm.field) == 1
    assert farm.seen()["images"] == []
    assert farm.readers() == (False, {"cloud_not_accounted_for"})


def test_the_author_is_the_signed_caller_and_nobody_else(farm):
    farm.image()
    digest = farm.seen()["images"][0]["product_sha256"]

    def attempt(headers, **body):
        return farm.record(headers=headers, product_sha256=digest, **body).status_code

    assert attempt({"X-User-Id": "inspector", "X-Tenant-Id": farm.tenant}) == 401
    assert attempt(farm.service) == 401
    assert attempt({"Authorization": "Bearer not.a.token"}) == 401
    mismatch = farm.person("inspector") | {"X-Tenant-Id": str(uuid4())}
    assert attempt(mismatch) == 403
    assert attempt(farm.person("inspector", tenant_id=str(uuid4()))) == 404
    assert attempt(farm.person("inspector"), actor_user_id="somebody") == 422
    # A role, even the owner's, is not the specialty; nor is a header that names a holder.
    for role in ("owner", "expert"):
        named = farm.person("nobody", role=role) | {"X-User-Id": "inspector"}
        refused = farm.record(headers=named, product_sha256=digest)
        assert refused.status_code == 403
        assert refused.json()["detail"] == {"error": "drone_quality_specialty_required"}
    assert farm.seen()["events"] == []


def test_the_specialty_must_be_held_when_the_record_is_made(farm):
    farm.image()
    farm.grant("late", expires=datetime.now(UTC) - timedelta(seconds=1))
    assert farm.record("late").status_code == 403
    farm.grant("left")
    farm.grant("left", action="revoke")
    assert farm.record("left").status_code == 403
    made = farm.record()
    farm.grant("late", expires=datetime.now(UTC) - timedelta(seconds=1), specialty=LAB)
    farm.grant("left", specialty=LAB)
    farm.grant("left", action="revoke", specialty=LAB)
    for lost in ("late", "left"):
        assert farm.review(made.json()["record_id"], user=lost).status_code == 403
    assert farm.review(made.json()["record_id"]).status_code == 201
    # Losing it later does not undo what was recorded while it was held; a withdrawal does.
    farm.grant("inspector", action="revoke")
    assert farm.readers() == (True, set())
    assert farm.record().status_code == 403
    assert farm.follow(made.json()["record_id"], "withdrawal", "inspector").status_code == 201
    _reason(farm, "drone_quality_record_withdrawn")


def test_the_lab_reviews_and_does_not_inspect_and_the_inspectors_do_not_review(farm):
    farm.image()
    refused = farm.record("reviewer")
    assert refused.status_code == 403
    assert refused.json()["detail"] == {"error": "drone_quality_specialty_required"}
    record = farm.record().json()["record_id"]
    farm.grant("colleague")
    refused = farm.review(record, user="colleague")
    assert refused.status_code == 403
    assert refused.json()["detail"] == {"error": "drone_quality_lab_specialty_required"}
    _reason(farm, "drone_quality_record_not_reviewed")
    # A person may hold both; losing one leaves the other.
    farm.grant("colleague", specialty=LAB)
    farm.grant("colleague", action="revoke")
    assert farm.record("colleague").status_code == 403
    assert farm.review(record, user="colleague").status_code == 201
    assert farm.readers() == (True, set())
    # Either may take a record back.
    assert farm.follow(record, "withdrawal").status_code == 201
    second = farm.record().json()["record_id"]
    farm.grant("another")
    assert farm.follow(second, "withdrawal", "another").status_code == 201


def test_a_withdrawal_rests_on_the_newest_grant_still_held(farm):
    farm.image()
    farm.grant("both")
    farm.grant("both", specialty=LAB)

    def withdrawn_under():
        record = farm.record().json()["record_id"]
        assert farm.follow(record, "withdrawal", "both").status_code == 201
        return farm.sql(
            "SELECT s.specialty || ' ' || s.action FROM drone_quality_events e"
            " JOIN user_specialty_events s ON s.event_seq = e.authority_event_seq"
            " WHERE e.record_id = $1::uuid AND e.record_event = 'withdrawn'",
            record,
            role="owner",
        )

    assert withdrawn_under() == f"{LAB} grant"
    # The newest event of all is now a revoke; the other specialty is still held.
    farm.grant("both", action="revoke", specialty=LAB)
    assert withdrawn_under() == "geospatial_quality grant"


def test_the_review_is_another_persons_and_given_once(farm):
    farm.image()
    for same in ("inspector", "Inspector"):
        farm.grant(same, specialty=LAB)
    record = farm.record().json()["record_id"]
    for same in ("inspector", "Inspector"):
        refused = farm.review(record, user=same)
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"] == {"error": "drone_quality_reviewer_is_the_recorder"}
    assert farm.follow(record, "withdrawal", "stranger").status_code == 403
    assert farm.review(record).status_code == 201
    assert farm.review(record).status_code == 409
    assert farm.follow(str(uuid4()), "withdrawal").status_code == 404
    assert farm.follow(record, "withdrawal").status_code == 201
    assert farm.follow(record, "withdrawal").status_code == 409
    second = farm.record().json()["record_id"]
    assert farm.follow(second, "withdrawal", "inspector").status_code == 201
    refused = farm.review(second)
    assert refused.status_code == 409
    assert refused.json()["detail"] == {"error": "drone_quality_record_withdrawn"}


def test_text_the_database_cannot_hold_is_the_callers_mistake(farm):
    farm.image()
    record = farm.record().json()["record_id"]
    for words in ("ground points agree\x00", "\x00" * 20):
        checks = {c: {"passed": True, "finding": words} for c in CHECKS}
        for wrong in ({"checks": checks}, {"justification": words}, {"evidence": words}):
            assert farm.record(**wrong).status_code == 422, wrong
        assert farm.follow(record, "withdrawal", justification=words).status_code == 422
        wrong = {"passed": True, "evidence": "lab receipt 77", "justification": words}
        assert farm.follow(record, "review", **wrong).status_code == 422
    listed = farm.client.get(
        f"/v1/fields/{farm.field}/drone-quality-records",
        params={"index": "ndvi", "capture_date": DAY, "scene_id": "flight\x001"},
        headers=farm.person("inspector"),
    )
    assert listed.status_code == 422
    assert farm.record(justification="two lines\nare still text").status_code == 201


def test_a_field_that_is_not_the_tenants_takes_no_event(farm):
    farm.image()
    record = farm.record().json()["record_id"]
    digest = farm.seen()["images"][0]["product_sha256"]
    farm.sql("DELETE FROM fields WHERE field_id=$1", farm.field)
    for answer in (
        farm.record(product_sha256=digest),
        farm.review(record),
        farm.follow(record, "withdrawal"),
        farm.client.get(
            f"/v1/fields/{farm.field}/drone-quality-records",
            params={"index": "ndvi", "capture_date": DAY, "scene_id": "flight-1"},
            headers=farm.person("inspector"),
        ),
    ):
        assert (answer.status_code, answer.json()["detail"]) == (404, "field_not_found")


def test_an_image_listed_anew_while_it_is_recorded_is_not_recorded(farm, monkeypatch):
    farm.image()
    digest = farm.seen()["images"][0]["product_sha256"]
    measured = drone_quality_records.measured

    def then(uri):
        found = measured(uri)
        farm.sql("UPDATE raster_assets SET cog_uri=cog_uri||'x' WHERE field_id=$1", farm.field)
        return found

    monkeypatch.setattr(drone_quality_records, "measured", then)
    refused = farm.record(product_sha256=digest)
    assert refused.status_code == 409
    assert refused.json()["detail"] == {"error": "drone_image_replaced"}


def test_a_recorded_event_is_never_changed(farm):
    farm.accepted_image()
    for statement in (
        "UPDATE drone_quality_events SET passed=true WHERE field_id=$1",
        "DELETE FROM drone_quality_events WHERE field_id=$1",
    ):
        with pytest.raises(asyncpg.PostgresError) as refused:
            farm.sql(statement, farm.field, user="inspector")
        assert refused.value.sqlstate in ("42501", "55000")
    assert len(farm.seen()["events"]) == 2


def test_not_being_able_to_look_is_not_an_absent_record(farm, monkeypatch):
    farm.accepted_image()
    monkeypatch.setattr(drone_quality, "_RECORDS", drone_quality._RECORDS + " nonsense")
    grid = farm.client.get(
        f"/v1/fields/{farm.field}/indicator-grid", headers=farm.service, params={"date": DAY}
    ).json()
    assert grid["indicator_product"]["quality_gate_reasons"] == [
        "cloud_not_accounted_for",
        "drone_quality_record_not_read",
    ]
    # A caller that answers for the measurement gets no answer, rather than an older day.
    checked = farm.client.get(
        f"/v1/fields/{farm.field}/timeseries",
        headers=farm.service,
        params={"index": "ndvi", "validated_ndvi": True, "latest": 1},
    )
    assert checked.status_code == 503


def test_a_right_the_service_lacks_is_not_the_persons_refusal(farm, monkeypatch):
    """PostgreSQL says "permission denied" with the code the table's own refusals use. That is an
    installation that is not finished: 503 without the database's words, never "you may not"."""
    needs = "FROM drone_quality_events r"
    assert needs in drone_quality_records._EVENTS
    barred = "FROM (SELECT * FROM drone_quality_events WHERE EXISTS (SELECT 1 FROM pg_authid)) r"
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        farm.sql("SELECT count(*) FROM pg_authid")
    monkeypatch.setattr(
        drone_quality_records, "_EVENTS", drone_quality_records._EVENTS.replace(needs, barred)
    )
    answer = farm.client.get(
        f"/v1/fields/{farm.field}/drone-quality-records",
        params={"index": "ndvi", "capture_date": DAY, "scene_id": "flight-1"},
        headers=farm.person("inspector"),
    )
    assert (answer.status_code, answer.json()) == (
        503,
        {"detail": "drone_quality_store_unavailable"},
    )


def test_a_failed_look_takes_no_answer_from_the_satellite_fields(farm, monkeypatch):
    # The drone field also has an older satellite day, which must not pass for the current one.
    before = (datetime.now(UTC).date() - timedelta(days=9)).isoformat()
    farm.image(source="sentinel2_l2a", scene="S2", day=before)
    farm.sql("UPDATE raster_assets SET cloud_pct=0 WHERE field_id=$1", farm.field)
    farm.accepted_image()
    beside = Farm(farm.client, farm.folder, tenant=farm.tenant)
    beside.image(source="sentinel2_l2a")
    beside.sql("UPDATE raster_assets SET cloud_pct=0 WHERE field_id=$1", beside.field)

    def batch():
        answer = farm.client.post(
            "/internal/v1/ndvi/current-batch",
            headers=farm.service,
            json={"field_ids": [farm.field, beside.field]},
        )
        assert answer.status_code == 200, answer.text
        return [{"field_id": o.pop("field_id")} | o for o in answer.json()["observations"]]

    drone, satellite = batch()
    assert drone["point"]["scene_id"] == "flight-1" and satellite["point"]
    monkeypatch.setattr(drone_quality, "_RECORDS", drone_quality._RECORDS + " nonsense")
    # The reason is the one vegetation-analysis-service takes; any other costs it the whole batch.
    refused = {"field_id": farm.field, "point": None, "reason": "raster_image_unreadable"}
    assert batch() == [refused, satellite]


def test_before_its_migration_a_drone_image_is_refused_as_today(farm, monkeypatch):
    farm.image()
    monkeypatch.setattr(drone_quality, "_INSTALLED", "SELECT false")
    _reason(farm, "drone_quality_record_not_read")


def test_a_worker_without_the_database_does_not_trust_its_memory(farm, monkeypatch):
    import raster_field_runtime

    farm.accepted_image()
    assert farm.readers() == (True, set())

    async def read():
        scope = security.REQ_TENANT.set(farm.tenant)
        try:
            return await raster_field_runtime._real_field_grid(farm.field, "ndvi", DAY, 16)
        finally:
            security.REQ_TENANT.reset(scope)

    monkeypatch.setattr(db_persist, "DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    with pytest.raises(HTTPException) as unavailable:
        asyncio.run(read())
    assert (unavailable.value.status_code, unavailable.value.detail) == (
        503,
        "raster_lookup_failed",
    )
    assert "no-store" in unavailable.value.headers["Cache-Control"]


def test_nobody_holds_the_specialty_until_an_owner_grants_it(client, tmp_path):
    farm = Farm(client, tmp_path)
    farm.image()
    assert farm.record(headers=farm.person("inspector", role="owner")).status_code == 403
    _reason(farm, "drone_quality_record_missing")


def test_a_new_field_boundary_invalidates_drone_evidence_before_the_worker(farm):
    farm.accepted_image()
    assert farm.readers() == (True, set())
    revision = farm.sql(
        "WITH changed AS (UPDATE fields SET geometry=$3::jsonb WHERE field_id=$2 "
        "AND tenant_id=$1::uuid RETURNING tenant_id, field_id, geometry) "
        "INSERT INTO field_geometry_history(tenant_id,field_id,revision,geometry) "
        "SELECT tenant_id,field_id,2,geometry FROM changed RETURNING revision",
        farm.tenant,
        farm.field,
        json.dumps(_geometry(west=WEST + 300, east=EAST + 300)),
    )
    assert revision == 2
    assert (
        farm.sql("SELECT geometry_revision FROM raster_assets WHERE field_id=$1", farm.field) == 1
    )
    _reason(farm, "drone_quality_record_of_another_image")


def test_a_new_field_boundary_without_matching_history_is_not_evidence(farm):
    farm.accepted_image()
    farm.sql(
        "UPDATE fields SET geometry=$2::jsonb WHERE field_id=$1",
        farm.field,
        json.dumps(_geometry(west=WEST + 300, east=EAST + 300)),
    )
    _reason(farm, "drone_quality_record_of_another_image")
