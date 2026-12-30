"""One synthetic tenant and field, real service tokens, role gates, RLS and projection worker."""

import hashlib
import os
import secrets
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import asyncpg
import test_media_live as media
import test_season_live as season
from test_evidence_ledgers_live import _FLAGS

TENANT = str(uuid4())
FIELD = "lab-" + uuid4().hex[:12]
PIN = "lab-" + uuid4().hex[:12]
PATH = {"field_id": FIELD, "pin_id": PIN}
NOTE = "limited PG role, synthetic tenant"
OBJECTS = NOTE + ", in-memory S3"
REASON = "isolated acceptance test only"


def setup(key):
    os.environ.update(
        dict.fromkeys(
            (
                *_FLAGS,
                "SCOUT_MEDIA_ENABLED",
                "SCOUT_MEDIA_SEASON_LINK_ENABLED",
                "SCOUT_INGEST_ENABLED",
                "SEASON_ENTRY_ENABLED",
                "FIELD_FORMS_ENABLED",
            ),
            "1",
        )
    )
    os.environ.update(
        SCOUT_MEDIA_SERVICE_TOKEN=media._TOKEN,
        SCOUT_INGEST_READ_TOKEN=key,
        SEASON_ENTRY_SERVICE_TOKEN=season._TOKEN,
        SEASON_EDGE_HMAC_KEY=season._HMAC,
        FIELD_FORMS_SERVICE_TOKEN=secrets.token_hex(32),
        FIELD_FORMS_SYNC_HMAC_KEY=secrets.token_hex(32),
        S3_BUCKET=media._BUCKET,
        S3_ENDPOINT="https://objects.example.org",
        S3_ACCESS_KEY="lab",
        S3_SECRET_KEY=secrets.token_hex(32),
        S3_PUBLIC_ENDPOINT="",
    )


async def observations(lab):
    from projection_worker import run_once

    tokens = {}
    for provider in ("odk", "kobo"):
        token = secrets.token_hex(32)
        tokens[provider] = {"X-Scout-Ingest-Token": token}
        await lab.admin.execute(
            """INSERT INTO external_ingest_sources
            (tenant_id,provider,server,form_id,token_hash,mapping_version,enabled)
            VALUES ($1::uuid,$2,'local.test',$3,$4,'1.0.0',true)""",
            TENANT,
            provider,
            FIELD,
            hashlib.sha256(token.encode()).hexdigest(),
        )
    odk = {
        "meta": {"instanceID": str(uuid4())},
        "field_id": FIELD,
        "value": 2,
        "observed_property": "count",
    }
    kobo = {
        "meta/instanceID": str(uuid4()),
        "_submission_time": "2026-07-14T10:00:00",
        "group/field_id": FIELD,
        "group/observed_property": "rainfall_mm",
        "group/value": 0,
        "group/lat": "15.36",
        "group/lng": 44.17,
        "group/severity": "low",
    }
    endpoint = "/internal/ingest/submissions/kobo"
    assert (await lab.client.post(endpoint, json=kobo, headers=tokens["odk"])).status_code == 403
    for override in ({"field_id": "other"}, {"value": False}):
        result = await lab.client.post(endpoint, json={**kobo, **override}, headers=tokens["kobo"])
        assert result.status_code == 422 and "ambiguous_" in result.json()["detail"]
    for provider, body in (("odk", odk), ("kobo", kobo)):
        res = await lab.request(
            f"ingest_{provider}_submission",
            headers=tokens[provider],
            json=body,
            note=NOTE + ", source-bound token",
        )
        assert res.json()["outcome"] == "accepted", res.text
    conn = await asyncpg.connect(os.environ["DATABASE_URL"])
    try:
        summary = await run_once(conn)
        assert summary["projected"] >= 2, summary
    finally:
        await conn.close()
    headers = {
        "X-Tenant-Id": TENANT,
        "X-Scout-Ingest-Read-Token": os.environ["SCOUT_INGEST_READ_TOKEN"],
    }
    obs = await lab.request(
        "read_external_observations",
        headers=headers,
        params={"field_id": FIELD},
        note=NOTE + ", projected ODK and grouped Kobo",
    )
    values = {row["observed_property"]: row["value"] for row in obs.json()["observations"]}
    assert values == {"count": 2, "rainfall_mm": 0}, values
    assert type(values["rainfall_mm"]) is int
    row = next(x for x in obs.json()["observations"] if x["observed_property"] == "rainfall_mm")
    assert (row["lat"], row["lng"], row["severity"]) == (15.36, 44.17, "low")
    other = await lab.client.get(
        "/internal/scouting/external-observations",
        headers={**headers, "X-Tenant-Id": str(uuid4())},
        params={"field_id": FIELD},
    )
    assert other.json()["count"] == 0


async def forms(lab):
    headers = {
        "X-Field-Forms-Token": os.environ["FIELD_FORMS_SERVICE_TOKEN"],
        "X-Tenant-Id": TENANT,
        "X-Actor-Id": "operator",
        "X-Device-Id": "lab-reader",
    }

    async def call(name, **kwargs):
        r = await lab.request(name, headers=headers, note=NOTE + ", signed field form", **kwargs)
        return r.json()

    code = "form-" + uuid4().hex[:8]
    await call("create_definition", json={"code": code, "title": "تسجيل المطر"}, expected=201)
    schema = {
        "fields": [
            {
                "key": "rainfall_mm",
                "field_type": "number",
                "validation_rules": {"min": 0, "max": 500},
            }
        ]
    }
    version = await call(
        "create_version", path={"code": code}, json={"schema_json": schema}, expected=201
    )
    vid = version["version_id"]
    await call("publish_version", path={"version_id": vid})
    await call("create_assignment", json={"form_version_id": vid, "field_id": FIELD}, expected=201)
    data = await call(
        "download_forms",
        params={"field_id": FIELD, "actor_id": "operator", "device_id": "lab-reader"},
    )
    definition = data["forms"][0]
    assert definition["schema_hash"] == version["schema_hash"]
    answer = {
        "provider": "odk",
        "server": "local.test",
        "instance_id": str(uuid4()),
        "submitted_at": datetime.now(UTC).isoformat(),
        "field_id": FIELD,
        "form_version_id": vid,
        "schema_hash": definition["schema_hash"],
        "answers": {"rainfall_mm": 0},
        "assignment_revision": definition["revision"],
        "definition_sync_token": definition["definition_sync_token"],
    }
    result = await call("submit_form", json=answer, expected=201)
    assert result["trust_status"] == "accepted"
    await call(
        "retire_version", path={"version_id": vid}, json={"mode": "withdrawn", "reason": REASON}
    )


async def seasons(lab):
    headers = season._hdr(TENANT)
    path = {}

    async def call(name, **kwargs):
        return await lab.request(
            name,
            path=path,
            headers=kwargs.pop("headers", headers),
            note=OBJECTS + ", local HMAC",
            **kwargs,
        )

    draft = {
        "field_id": FIELD,
        "observed_at_from": "2025-11-01",
        "observed_at_to": "2026-05-01",
        "season_label": "isolated lab",
        "draft_key": str(uuid4()),
    }
    sid = (await call("create_season_draft", json=draft, expected=201)).json()["season_id"]
    path["season_id"] = sid
    await call("patch_season_draft", json={"notes": REASON})
    ev = await call(
        "add_season_event",
        json={"event_type": "irrigation", "event_date": "2025-12-01"},
        expected=201,
    )
    assert ev.json()["low_confidence"] is True
    await call("add_season_cost", json={"item_label": "lab", "amount": 1}, expected=201)
    await call(
        "set_season_harvest",
        json={"harvest_date": "2026-05-01", "harvest_precision": "day", "yield_kg_ha": 1234},
    )
    await call("upload_logbook", content=media._picture())
    await call("get_logbook_url")
    url = f"/internal/seasons/{sid}/accept"
    assert (await lab.client.post(url, headers=headers)).status_code == 401
    await call("accept_season", headers=season._hdr(TENANT, reviewer=True, accept_path=url))
    await call("list_seasons")
    details = (await call("season_detail")).json()
    assert details["calibration_eligible"] is False and len(details["costs"]) == 1
    return sid


async def scout(lab):
    import media_api

    s3 = media._FakeS3()
    media_api.blob_store._s3_client = lambda endpoint_url=None: s3
    await lab.admin.execute(
        "INSERT INTO fields(field_id,name,tenant_id) VALUES ($1,$1,$2::uuid)", FIELD, TENANT
    )
    await lab.request("healthz", note="scout process")
    await lab.request("readyz", note=NOTE)
    await observations(lab)
    await forms(lab)
    sid = await seasons(lab)
    await evidence(lab, sid)


async def evidence(lab, sid):
    for key, role in (
        ("owner", "owner"),
        ("worker", "worker"),
        ("expert", "expert"),
        ("visitor", "farmer"),
    ):
        uid = await lab.admin.fetchval(
            """INSERT INTO users (email,password_hash,full_name,role,tenant_id,active)
          VALUES($1,'!', $2,$3,$4::uuid,true) RETURNING id""",
            f"{uuid4()}@lab.invalid",
            key,
            role,
            TENANT,
        )
        media.USERS[key] = {"id": uid, "role": role, "tenant": TENANT}
    await lab.admin.execute(
        """INSERT INTO scouting_pins(pin_id,tenant_id,field_id,lat,lng,issue_category)
       VALUES ($1,$2::uuid,$3,15.3,44.2,'pest')""",
        PIN,
        TENANT,
        FIELD,
    )
    await lab.admin.execute(
        """INSERT INTO field_boundaries(field_id,field_name,tenant_id)
       VALUES ($1,$1,$2::uuid) ON CONFLICT DO NOTHING""",
        FIELD,
        TENANT,
    )

    def event(**payload):
        return {"event_id": str(uuid4()), **payload}

    async def call(name, user="expert", **kwargs):
        res = await lab.request(
            name,
            headers=kwargs.pop("headers", media._jhdr(user)),
            path=kwargs.pop("path", PATH),
            note=kwargs.pop("note", OBJECTS),
            **kwargs,
        )
        return res.json()

    def grant(user, scope):
        return event(
            user_id=media.USERS[user]["id"],
            scope=scope,
            reason=REASON,
            expires_at=(datetime.now(UTC) + timedelta(days=2)).isoformat(),
        )

    admin_url = f"/internal/scouting-media/admin/fields/{FIELD}/grants"
    for user, scopes in (
        (
            "expert",
            (
                "read",
                "context",
                "upload",
                "season_link",
                "detection_link",
                "lab_link",
                "diagnosis_review",
                "treatment_review",
            ),
        ),
        ("worker", ("read", "tissue_sample")),
    ):
        for scope in scopes:
            response = await lab.client.post(
                admin_url, headers=media._jhdr("owner"), json=grant(user, "photo." + scope)
            )
            assert response.status_code == 201, (scope, response.text)

    picture = media._picture()
    await call("post_pin_photo", content=picture, headers=media._hdr(user="expert", data=picture))
    assert (
        await lab.client.get(media._path(PIN, FIELD), headers=media._jhdr("visitor"))
    ).status_code == 403
    issued = await call(
        "issue_scout_photo_grant", "owner", json=grant("visitor", "photo.read"), expected=201
    )
    listing = await call("list_scout_photo_grants", "owner")
    assert issued["grant_id"] in {item["grant_id"] for item in listing["grants"]}
    await call("get_pin_photo", "visitor")
    await call(
        "revoke_scout_photo_grant",
        "owner",
        path={**PATH, "grant_id": issued["grant_id"]},
        json=event(reason=REASON),
    )
    assert (
        await lab.client.get(media._path(PIN, FIELD), headers=media._jhdr("visitor"))
    ).status_code == 403
    await call("post_pin_photo_season_link_event", json=event(action="link", season_id=sid))
    await call("list_pin_photo_season_link_events")
    await call("post_retention_policy", "owner", json=event(min_retention_days=730, reason=REASON))
    await call("post_retention_event", "owner", json=event(action="legal_hold", reason=REASON))
    await call("get_evidence_retention")
    sample = "lab-" + uuid4().hex[:12]
    await lab.admin.execute(
        """INSERT INTO lab_samples
        (sample_id,tenant_id,field_id,kind,latitude,longitude,status,created_by)
        VALUES ($1,$2::uuid,$3,'water',15.3,44.2,'sampled','lab')""",
        sample,
        TENANT,
        FIELD,
    )
    result = await call("post_lab_link", json=event(action="link", sample_id=sample))
    assert result["current"]["plant_tissue_sample"] is False
    await call("get_lab_links")
    context = await call("get_pin_photo_context")
    assert context["lab_sample"]["sample_id"] == sample and context["evidence"]["persisted"]
    assert context["automatic_pesticide_action_authorized"] is False
    tissue = {
        "sample_id": str(uuid4()),
        "collection_event_id": str(uuid4()),
        "barcode": "LAB-" + uuid4().hex[:10].upper(),
        "specimen_type": "leaf",
        "collected_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        "collection_note": REASON,
    }
    await call("create_tissue_sample", "worker", expected=201, json=tissue)
    await call(
        "record_custody_event",
        "worker",
        path={**PATH, "sample_id": tissue["sample_id"]},
        json=event(
            action="handed_over",
            previous_event_id=tissue["collection_event_id"],
            recipient_ref="lab-01",
            note=REASON,
        ),
    )
    tissue_state = await call("list_tissue_samples", "worker")
    assert tissue_state["laboratory_result_approved"] is False
    # Do not issue a specialist credential, attest a model artifact or authorise treatment.
    check = await call(
        "post_credential_event",
        "owner",
        json=event(
            subject_user_id=media.USERS["owner"]["id"],
            discipline="agronomy",
            action="attest_registry_check",
            reason=REASON,
        ),
        expected=403,
        kind="denied",
        note=NOTE + ", self-attestation rejected",
    )
    assert check["detail"] == "scout_credentials_self_attestation_denied"
    missing = await call(
        "post_detection_link",
        json=event(action="link", detection_provenance_id=2147483647),
        expected=422,
        kind="validation",
        note=NOTE + ", missing image proof",
    )
    assert missing["detail"] == "scout_photo_detection_image_proof_missing"
    await call("get_detection_links")
    review = await call(
        "post_human_review",
        json=event(
            action="review",
            assessment="suspected",
            diagnosis_code="lab.none",
            review_method="photo_review",
            reason=REASON,
        ),
        expected=403,
        kind="denied",
        note=NOTE + ", no specialist credential",
    )
    assert "credential" in review["detail"]
    await call("get_human_reviews")
    proposal = await call(
        "post_treatment_event",
        json=event(
            action="propose",
            plan_sha256="e" * 64,
            source_review_event_id=str(uuid4()),
            reason=REASON,
        ),
        expected=403,
        kind="denied",
        note=NOTE + ", no specialist credential",
    )
    assert "credential" in proposal["detail"]
    await call("get_treatment_events")
