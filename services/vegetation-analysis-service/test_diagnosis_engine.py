from datetime import UTC, datetime
from uuid import UUID

import pytest
from diagnosis_engine import build_diagnosis

from shared.contracts.decision_identity import candidate_decision_id


def confirmed_record():
    return {
        "anomaly_ref": "urn:sahool:anomaly:anm_abc",
        "tenant_id": "88ddb9f8-cf89-4398-a404-fe88ec4d4bb6",
        "field_id": "fld_abc",
        "season_id": "season_2026",
        "status": "confirmed",
        "payload": {
            "signal_type": "ndmi_decline",
            "confidence": "0.78",
            "verification_evidence_refs": ["urn:sahool:evidence:evd_1"],
            "verification_evidence": [
                {
                    "evidence_ref": "urn:sahool:evidence:evd_1",
                    "tenant_id": "88ddb9f8-cf89-4398-a404-fe88ec4d4bb6",
                    "source_system": "task-service",
                    "evidence_type": "ground_verification",
                    "relation_type": "corroborating",
                    "captured_at": "2026-07-15T00:00:00Z",
                    "content_hash": "a" * 64,
                    "verification_state": "verified",
                }
            ],
            "disposition_reason_codes": ["soil_dry"],
        },
    }


def test_builds_hypothesis_not_prescription():
    diagnosis = build_diagnosis(
        anomaly_record=confirmed_record(),
        tenant_id=UUID("88ddb9f8-cf89-4398-a404-fe88ec4d4bb6"),
    )
    assert diagnosis.suspected_condition == "water_stress"
    assert "prescription" not in type(diagnosis).model_fields
    assert diagnosis.evidence_bundle.evidence[0].verification_state == "verified"


def test_requires_confirmed_anomaly():
    record = confirmed_record()
    record["status"] = "triaged"
    with pytest.raises(ValueError, match="confirmed"):
        build_diagnosis(
            anomaly_record=record, tenant_id=UUID("88ddb9f8-cf89-4398-a404-fe88ec4d4bb6")
        )


def test_preserves_source_evidence_hash_capture_time_and_input_quality():
    record = confirmed_record()
    diagnosis = build_diagnosis(anomaly_record=record, tenant_id=UUID(record["tenant_id"]))
    evidence = diagnosis.evidence_bundle.evidence[0]
    assert evidence.content_hash == "a" * 64
    assert evidence.captured_at == datetime(2026, 7, 15, tzinfo=UTC)
    assert str(diagnosis.confidence) == "0.78"


@pytest.mark.parametrize("mutation", ["metadata_missing", "cross_tenant", "not_verified"])
def test_unverifiable_metadata_cannot_become_a_diagnosis(mutation):
    record = confirmed_record()
    if mutation == "metadata_missing":
        record["payload"].pop("verification_evidence")
    elif mutation == "cross_tenant":
        record["payload"]["verification_evidence"][0]["tenant_id"] = str(UUID(int=2))
    else:
        record["payload"]["verification_evidence"][0]["verification_state"] = "pending"
    with pytest.raises(ValueError):
        build_diagnosis(anomaly_record=record, tenant_id=UUID(record["tenant_id"]))


# --- stored-diagnosis reload (referral path) -------------------------------------------------
# The diagnosis is persisted with ``model_dump(mode="json")``. The strict ContractModel used to be
# reloaded with ``model_validate`` on that dict, which rejects the JSON-mode datetime/UUID/Decimal/
# enum strings, so the decision referral failed before ever reaching the bridge.


def _stored_payload():
    record = confirmed_record()
    diagnosis = build_diagnosis(anomaly_record=record, tenant_id=UUID(record["tenant_id"]))
    return diagnosis, diagnosis.model_dump(mode="json")


def test_stored_json_mode_diagnosis_reloads_and_equals_original():
    from diagnosis_engine import load_stored_diagnosis

    from shared.contracts.remote_sensing import DiagnosisHypothesisV1

    original, stored = _stored_payload()
    # Pin the regression: the old reload really is rejected by the strict contract.
    with pytest.raises(ValueError):
        DiagnosisHypothesisV1.model_validate(stored)
    assert load_stored_diagnosis(stored) == original


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda p: p.pop("tenant_id"),
        lambda p: p.update(confidence="not-a-number"),
        lambda p: p.update(proposed_at="yesterday"),
        lambda p: p.update(unexpected_field=1),
    ],
)
def test_corrupt_stored_diagnosis_is_refused_as_invalid_transition(corrupt):
    from anomaly_store import InvalidTransition
    from diagnosis_engine import load_stored_diagnosis

    _, stored = _stored_payload()
    corrupt(stored)
    with pytest.raises(InvalidTransition, match="stored_diagnosis_invalid"):
        load_stored_diagnosis(stored)


@pytest.mark.parametrize("payload", [None, {}])
def test_missing_stored_diagnosis_is_refused(payload):
    from anomaly_store import InvalidTransition
    from diagnosis_engine import load_stored_diagnosis

    with pytest.raises(InvalidTransition, match="diagnosis_not_proposed"):
        load_stored_diagnosis(payload)


def test_non_mapping_stored_diagnosis_is_refused():
    from anomaly_store import InvalidTransition
    from diagnosis_engine import load_stored_diagnosis

    with pytest.raises(InvalidTransition, match="stored_diagnosis_invalid"):
        load_stored_diagnosis(["not", "a", "mapping"])


def _referral_harness(monkeypatch, stored):
    import asyncio

    import main
    from routers import diagnoses

    tenant = confirmed_record()["tenant_id"]
    referred: list = []

    class _Store:
        async def get(self, ref, tenant_id):
            return {"tenant_id": tenant, "payload": {"diagnosis": stored}}

        async def reserve_referral(self, ref, *, expected_version, **kwargs):
            return {"aggregate_version": expected_version + 1}

        async def finish_referral(self, ref, *, reserved_version, result, tenant_id):
            assert reserved_version == 4
            return {"status": "decision_referred", "patch": result}

    class _Bridge:
        async def refer(self, *, diagnosis, **kwargs):
            referred.append(diagnosis)
            return {"referral": {"id": "r1"}, "decision_service": {"decision_id": "d1"}}

    monkeypatch.setattr(main, "_verify_claims", lambda token: {"tenant_id": tenant})
    monkeypatch.setattr(main, "_tenant_from_claims", lambda claims: tenant)
    monkeypatch.setattr(diagnoses, "_store", _Store())
    monkeypatch.setattr(diagnoses, "_bridge", _Bridge())
    request = diagnoses.ReferralRequest(
        expected_version=3, field_state_ref="urn:sahool:field-state:1"
    )

    def call():
        return asyncio.run(
            diagnoses.refer_to_decision(
                "urn:sahool:anomaly:anm_abc", request, authorization="Bearer t", token="t"
            )
        )

    return call, referred


def test_referral_endpoint_reaches_bridge_with_reloaded_diagnosis(monkeypatch):
    original, stored = _stored_payload()
    call, referred = _referral_harness(monkeypatch, stored)
    out = call()
    assert referred == [original]
    assert out["anomaly"]["status"] == "decision_referred"


def test_referral_endpoint_refuses_corrupt_stored_diagnosis_with_409(monkeypatch):
    from fastapi import HTTPException

    _, stored = _stored_payload()
    stored["confidence"] = "garbage"
    call, referred = _referral_harness(monkeypatch, stored)
    with pytest.raises(HTTPException) as exc:
        call()
    assert exc.value.status_code == 409
    assert referred == []


# --- single-cause selection (register case 3) ------------------------------------------------
# The cause used to come from the spectral signal type: ``ndmi_decline`` was water stress
# whatever the scout reported (``salt_crust_observed`` included) and ``ndre_decline`` was a
# nutrient deficiency even with ``aphid_colonies_observed`` and no pest alternative.


def _record_with(
    signal_type, codes, *, evidence_type="ground_verification", relation="corroborating"
):
    record = confirmed_record()
    record["payload"]["signal_type"] = signal_type
    record["payload"]["disposition_reason_codes"] = codes
    record["payload"]["verification_evidence"][0]["evidence_type"] = evidence_type
    record["payload"]["verification_evidence"][0]["relation_type"] = relation
    return record


def _diagnose(signal_type, codes, **kw):
    record = _record_with(signal_type, codes, **kw)
    return build_diagnosis(anomaly_record=record, tenant_id=UUID(record["tenant_id"]))


def test_same_signal_with_different_discriminating_codes_gives_different_causes():
    dry = _diagnose("ndmi_decline", ["soil_dry"])
    salt = _diagnose("ndmi_decline", ["salt_crust_observed"])
    assert dry.suspected_condition == "water_stress"
    assert salt.suspected_condition == "salinity"
    assert "water_stress" in salt.alternative_conditions


def test_pest_code_on_red_edge_decline_is_not_a_nutrient_deficiency():
    d = _diagnose("ndre_decline", ["aphid_colonies_observed"])
    assert d.suspected_condition == "pest_damage"
    assert "nutrient_deficiency" in d.alternative_conditions


@pytest.mark.parametrize("signal_type", ["ndre_decline", "ndmi_decline", "ndvi_drop", "lst_rise"])
def test_signal_without_discriminating_codes_is_unspecified_with_pest_and_disease(signal_type):
    d = _diagnose(signal_type, ["anomaly_confirmed_visually"])
    assert d.suspected_condition == "vegetation_stress_unspecified"
    assert {"pest_damage", "disease"} <= set(d.alternative_conditions)


def test_codes_naming_two_causes_stay_unspecified():
    d = _diagnose("ndmi_decline", ["soil_dry", "aphid_colonies_observed"])
    assert d.suspected_condition == "vegetation_stress_unspecified"
    assert {"water_stress", "pest_damage"} <= set(d.alternative_conditions)


def test_satellite_only_evidence_requires_ground_verification():
    d = _diagnose("ndre_decline", [], evidence_type="satellite_observation", relation="primary")
    assert d.suspected_condition == "vegetation_stress_unspecified"
    assert str(d.ground_verification_requirement) == "required"


def test_ground_supported_single_cause_is_never_marked_not_required():
    d = _diagnose("ndmi_decline", ["soil_dry"])
    assert str(d.ground_verification_requirement) == "recommended"
    unspecified = _diagnose("ndmi_decline", [])
    assert str(unspecified.ground_verification_requirement) == "required"


@pytest.mark.parametrize(
    ("code", "cause"),
    [
        ("salt_crust_observed", "salinity"),
        ("leaf_rust_pustules", "disease"),
        ("water_deficit_signs", "water_stress"),
        ("standing_water", "waterlogging"),
    ],
)
def test_reason_codes_match_word_starts_not_substrings(code, cause):
    assert _diagnose("ndvi_drop", [code]).suspected_condition == cause


@pytest.mark.parametrize("key", ["field_state_ref", "soil_context_ref", "weather_context_ref"])
def test_invalid_referral_never_opens_http_client(monkeypatch, key):
    import asyncio
    from unittest.mock import Mock

    import decision_bridge
    from pydantic import ValidationError

    client = Mock(side_effect=AssertionError("invalid context reached decision transport"))
    monkeypatch.setattr(decision_bridge.httpx, "AsyncClient", client)
    diagnosis, _ = _stored_payload()
    refs = {"field_state_ref": "urn:sahool:field-state:1", key: "invalid"}
    bridge = decision_bridge.DecisionBridge(base_url="http://decision.invalid")
    with pytest.raises(ValidationError, match=key):
        asyncio.run(bridge.refer(diagnosis=diagnosis, authorization="", **refs))
    client.assert_not_called()


def _referral_race(
    monkeypatch,
    tmp_path,
    *,
    fail_second=False,
    first_receipts=None,
    request_keys=None,
    pause_post=1,
):
    import asyncio
    import json
    from functools import partial

    import httpx
    import main
    from anomaly_runtime import AnomalyStoreFacade
    from anomaly_store import AnomalyStore
    from decision_bridge import DecisionBridge
    from routers import diagnoses

    row = confirmed_record()
    tenant, ref = row["tenant_id"], row["anomaly_ref"]
    db = AnomalyStore(str(tmp_path / "referral.db"))
    db.upsert_detected(row)
    for version, state in enumerate(
        ["verification_requested", "confirmed", "diagnosis_proposed"], 1
    ):
        db.transition(
            ref,
            state,
            expected_version=version,
            tenant_id=tenant,
            patch={"diagnosis": _stored_payload()[1]} if version == 3 else None,
        )
    posts = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def send(request):
        path = request.url.path
        posts.append(path)
        if request_keys is not None:
            request_keys.append((path, request.headers["Idempotency-Key"]))
        if fail_second and len(posts) == 2:
            return httpx.Response(503)
        if len(posts) == pause_post:
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
        body = json.loads(request.content)
        if path.endswith("/vegetation-snapshots"):
            receipt = {
                "persisted": True,
                "snapshot_id": "veg_fixture",
                "snapshot_hash": body["snapshot_hash"],
            }
        else:
            receipt = {
                "accepted": True,
                "authoritative": True,
                "persisted": True,
                "tenant_id": tenant,
                "stage": body["stage"],
                "decision_id": candidate_decision_id(
                    tenant, body["decision_value"]["candidate_lineage_id"]
                ),
            }
        if first_receipts and path in first_receipts:
            return first_receipts.pop(path)(receipt)
        return httpx.Response(200, json=receipt)

    monkeypatch.setattr(
        httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(send))
    )
    monkeypatch.setattr(main, "_verify_claims", lambda token: {"tenant_id": tenant})
    monkeypatch.setattr(main, "_tenant_from_claims", lambda claims: tenant)
    monkeypatch.setattr(diagnoses, "_store", AnomalyStoreFacade(db))
    monkeypatch.setattr(diagnoses, "_bridge", DecisionBridge(base_url="http://decision.test"))

    async def call(version, field_state_ref="urn:sahool:field-state:1"):
        request = diagnoses.ReferralRequest(
            expected_version=version, field_state_ref=field_state_ref
        )
        return await diagnoses.refer_to_decision(ref, request, authorization="", token="fixture")

    return call, posts, entered, release


def test_stale_referral_writes_nothing(monkeypatch, tmp_path):
    import asyncio

    from fastapi import HTTPException

    call, posts, _, release = _referral_race(monkeypatch, tmp_path)
    release.set()
    with pytest.raises(HTTPException) as err:
        asyncio.run(call(3))
    assert err.value.status_code == 409
    assert posts == []


def test_concurrent_referrals_only_winner_posts(monkeypatch, tmp_path):
    import asyncio

    from fastapi import HTTPException

    async def race():
        call, posts, entered, release = _referral_race(monkeypatch, tmp_path)
        first = asyncio.create_task(call(4))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            with pytest.raises(HTTPException) as err:
                await call(4)
            assert err.value.status_code == 409
            assert posts == ["/v1/evidence/vegetation-snapshots"]
        finally:
            release.set()
            result = await asyncio.gather(first, return_exceptions=True)
        assert result[0]["anomaly"]["status"] == "decision_referred"
        assert posts == ["/v1/evidence/vegetation-snapshots", "/v1/decisions/record"]

    asyncio.run(race())


def test_referral_failure_requires_fresh_version_for_retry(monkeypatch, tmp_path):
    import asyncio

    from fastapi import HTTPException

    async def retry():
        call, posts, _, release = _referral_race(monkeypatch, tmp_path, fail_second=True)
        release.set()
        for version, status in [(4, 424), (4, 409)]:
            with pytest.raises(HTTPException) as err:
                await call(version)
            assert err.value.status_code == status
            assert len(posts) == 2
        with pytest.raises(HTTPException) as err:
            await call(6, field_state_ref="urn:sahool:field-state:2")
        assert err.value.status_code == 409 and err.value.detail == "referral_context_changed"
        assert len(posts) == 2
        result = await call(6)
        assert result["anomaly"]["aggregate_version"] == 8
        assert result["anomaly"]["status"] == "decision_referred"
        assert posts[2:] == posts[:2]

    asyncio.run(retry())


@pytest.mark.parametrize(
    ("endpoint", "status", "override"),
    [
        ("snapshot", 200, []),
        ("snapshot", 200, {"snapshot_id": None}),
        ("snapshot", 200, {"snapshot_hash": "wrong"}),
        ("snapshot", 200, {"persisted": False}),
        ("decision", 200, []),
        ("decision", 200, {"authoritative": False, "persisted": False}),
        ("decision", 200, {"persisted": "true"}),
        ("decision", 200, {"accepted": False}),
        ("decision", 200, {"decision_id": ""}),
        pytest.param(
            "decision",
            200,
            {"decision_id": "dec_2662caa50c4e5965e9299b35"},
            id="same-tenant-other-candidate",
        ),
        ("decision", 200, {"tenant_id": "other-tenant"}),
        ("decision", 200, {"stage": "recommendation"}),
        ("decision", 302, {}),
        ("decision", 200, "invalid json"),
    ],
)
def test_bad_referral_receipt_releases_claim_without_advancing(
    monkeypatch, tmp_path, endpoint, status, override
):
    import asyncio

    import httpx
    from fastapi import HTTPException
    from routers import diagnoses

    snapshot_path = "/v1/evidence/vegetation-snapshots"
    decision_path = "/v1/decisions/record"
    failed_path = snapshot_path if endpoint == "snapshot" else decision_path

    def first_receipt(receipt):
        if override == "invalid json":
            return httpx.Response(status, content=b"not JSON")
        body = {**receipt, **override} if isinstance(override, dict) else override
        return httpx.Response(status, json=body)

    async def retry():
        keys = []
        call, posts, _, release = _referral_race(
            monkeypatch, tmp_path, first_receipts={failed_path: first_receipt}, request_keys=keys
        )
        release.set()
        with pytest.raises(HTTPException) as err:
            await call(4)
        assert err.value.status_code == 424
        expected_posts = (
            [snapshot_path] if endpoint == "snapshot" else [snapshot_path, decision_path]
        )
        assert posts == expected_posts
        fixture = confirmed_record()
        record = await diagnoses._store.get(fixture["anomaly_ref"], tenant_id=fixture["tenant_id"])
        assert record["aggregate_version"] == 6
        assert record["status"] == "diagnosis_proposed"
        assert "referral_pending" not in record["payload"]
        assert "decision_service" not in record["payload"]
        assert "decision_referral" not in record["payload"]
        assert (
            record["payload"]["referral_retry_context"]["field_state_ref"]
            == "urn:sahool:field-state:1"
        )

        result = await call(6)
        assert result["anomaly"]["status"] == "decision_referred"
        assert result["decision_service"]["persisted"] is True
        assert posts == [*expected_posts, snapshot_path, decision_path]
        for request_path, key in keys[: len(expected_posts)]:
            assert (request_path, key) in keys[len(expected_posts) :]

    asyncio.run(retry())


@pytest.mark.parametrize("pause_post", [1, 2], ids=["snapshot", "decision"])
def test_cancelled_referral_releases_claim_with_same_retry_identity(
    monkeypatch, tmp_path, pause_post
):
    import asyncio

    from routers import diagnoses

    async def cancel_and_retry():
        keys = []
        call, _, entered, _ = _referral_race(
            monkeypatch, tmp_path, request_keys=keys, pause_post=pause_post
        )
        referral = asyncio.create_task(call(4))
        await asyncio.wait_for(entered.wait(), 5)
        referral.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(referral, 5)

        fixture = confirmed_record()
        record = await diagnoses._store.get(fixture["anomaly_ref"], tenant_id=fixture["tenant_id"])
        assert record["aggregate_version"] == 6
        assert record["status"] == "diagnosis_proposed"
        assert "referral_pending" not in record["payload"]
        assert (
            record["payload"]["referral_retry_context"]["field_state_ref"]
            == "urn:sahool:field-state:1"
        )
        assert len(keys) == pause_post
        result = await call(6)
        assert result["anomaly"]["status"] == "decision_referred"
        assert result["anomaly"]["aggregate_version"] == 8
        assert keys[:pause_post] == keys[pause_post : 2 * pause_post]

    asyncio.run(cancel_and_retry())


@pytest.mark.parametrize("operation", ["reserve_referral", "finish_referral"])
def test_cancelled_referral_settles_versioned_store_write(monkeypatch, tmp_path, operation):
    import asyncio

    from routers import diagnoses

    async def cancel_at_store_boundary():
        call, posts, _, release = _referral_race(monkeypatch, tmp_path)
        release.set()
        entered, reply = asyncio.Event(), asyncio.Event()
        write = getattr(diagnoses._store, operation)

        async def pause_write(*args, **kwargs):
            if operation == "reserve_referral":
                # A database commit can succeed before the waiting request sees the result.
                outcome = await write(*args, **kwargs)
            entered.set()
            await asyncio.wait_for(reply.wait(), 5)
            if operation == "finish_referral":
                outcome = await write(*args, **kwargs)
            return outcome

        monkeypatch.setattr(diagnoses._store, operation, pause_write)
        referral = asyncio.create_task(call(4))
        await asyncio.wait_for(entered.wait(), 5)
        referral.cancel()
        await asyncio.sleep(0)
        referral.cancel()
        reply.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(referral, 5)

        fixture = confirmed_record()
        record = await diagnoses._store.get(fixture["anomaly_ref"], tenant_id=fixture["tenant_id"])
        assert record["aggregate_version"] == 6
        assert "referral_pending" not in record["payload"]
        if operation == "reserve_referral":
            assert posts == []
            assert record["status"] == "diagnosis_proposed"
            assert (
                record["payload"]["referral_retry_context"]["field_state_ref"]
                == "urn:sahool:field-state:1"
            )
        else:
            assert len(posts) == 2
            assert record["status"] == "decision_referred"
            assert record["payload"]["decision_service"]["persisted"] is True

    asyncio.run(cancel_at_store_boundary())


@pytest.mark.parametrize("error", ["invalid_url", "unexpected"])
def test_bridge_exception_settles_reservation_without_a_second_dispatch(
    monkeypatch, tmp_path, error
):
    import asyncio

    import httpx
    from fastapi import HTTPException
    from routers import diagnoses

    call, posts, _, release = _referral_race(monkeypatch, tmp_path)
    release.set()
    original = diagnoses._bridge.refer

    async def broken(**kwargs):
        if error == "invalid_url":
            raise httpx.InvalidURL("unexpected endpoint")
        raise TypeError("provider response")

    monkeypatch.setattr(diagnoses._bridge, "refer", broken)

    async def check():
        with pytest.raises(HTTPException if error == "invalid_url" else TypeError) as err:
            await call(4)
        if error == "invalid_url":
            assert err.value.status_code == 424
        assert not posts
        row = confirmed_record()
        record = await diagnoses._store.get(row["anomaly_ref"], tenant_id=row["tenant_id"])
        assert record["aggregate_version"] == 6
        assert "referral_pending" not in record["payload"]
        assert (
            record["payload"]["referral_retry_context"]["field_state_ref"]
            == "urn:sahool:field-state:1"
        )
        monkeypatch.setattr(diagnoses._bridge, "refer", original)
        assert (await call(6))["anomaly"]["status"] == "decision_referred"
        assert len(posts) == 2

    asyncio.run(check())


def test_vision_claim_binds_content_and_version(monkeypatch, tmp_path):
    import asyncio

    from anomaly_store import InvalidTransition
    from routers import diagnoses

    _, posts, _, _ = _referral_race(monkeypatch, tmp_path)
    row = confirmed_record()
    ref = row["anomaly_ref"]
    tenant = row["tenant_id"]

    async def check():
        current = await diagnoses._store.get(ref, tenant_id=tenant)
        assert current["aggregate_version"] == 4
        actual = current["payload"]["diagnosis"]
        fields = dict(
            expected_version=4,
            tenant_id=tenant,
            context={"field_state_ref": "urn:sahool:field-state:1"},
        )
        with pytest.raises(InvalidTransition, match="referral_diagnosis_changed"):
            await diagnoses._store.reserve_referral(
                ref, **fields, diagnosis={**actual, "diagnosis_ref": "urn:sahool:diagnosis:changed"}
            )
        unchanged = await diagnoses._store.get(ref, tenant_id=tenant)
        assert unchanged == current and not posts
        held = await diagnoses._store.reserve_referral(ref, **fields, diagnosis=actual)
        assert held["aggregate_version"] == held["payload"]["referral_pending"]["version"] == 5

    asyncio.run(check())


@pytest.mark.parametrize(
    "boundary", ["before_commit", "lost_ack", "lost_failure_ack", "permanent", "conflict"]
)
def test_referral_settlement_recovery_is_version_bound(monkeypatch, tmp_path, boundary):
    import asyncio

    from fastapi import HTTPException
    from routers import diagnoses

    call, posts, _, release = _referral_race(
        monkeypatch, tmp_path, fail_second=boundary == "lost_failure_ack"
    )
    release.set()
    original = diagnoses._store.finish_referral
    attempts = []

    async def faulty(ref, **kwargs):
        attempts.append(kwargs["reserved_version"])
        if boundary == "permanent" or boundary == "before_commit" and len(attempts) == 1:
            raise ConnectionError("lost connection before write")
        if len(attempts) == 1:
            if boundary == "conflict":
                kwargs["result"] = None
            await original(ref, **kwargs)
            raise TimeoutError("lost acknowledgement")
        return await original(ref, **kwargs)

    monkeypatch.setattr(diagnoses._store, "finish_referral", faulty)

    async def check():
        if boundary in ("permanent", "conflict"):
            with pytest.raises((ConnectionError, TimeoutError)):
                await call(4)
        elif boundary == "lost_failure_ack":
            with pytest.raises(HTTPException) as exc:
                await call(4)
            assert exc.value.status_code == 424
        else:
            assert (await call(4))["anomaly"]["status"] == "decision_referred"
        assert len(posts) == 2
        assert attempts == ([5, 5] if boundary in ("before_commit", "permanent") else [5])
        row = confirmed_record()
        record = await diagnoses._store.get(row["anomaly_ref"], tenant_id=row["tenant_id"])
        if boundary == "permanent":
            assert (
                record["aggregate_version"] == record["payload"]["referral_pending"]["version"] == 5
            )
        else:
            assert record["aggregate_version"] == 6
            assert "referral_pending" not in record["payload"]
            assert ("referral_retry_context" in record["payload"]) == (
                boundary in ("lost_failure_ack", "conflict")
            )

    asyncio.run(check())


@pytest.mark.parametrize("mismatch", ["tenant", "context", "version", "receipt"])
def test_ambiguous_store_read_never_overrides_referral_claim(monkeypatch, tmp_path, mismatch):
    import asyncio

    from routers import diagnoses

    call, posts, _, release = _referral_race(monkeypatch, tmp_path)
    release.set()
    write = diagnoses._store.finish_referral
    read = diagnoses._store.get
    attempts = []

    async def lose_ack(ref, **kwargs):
        attempts.append(kwargs["reserved_version"])
        if mismatch in ("version", "receipt"):
            await write(ref, **kwargs)
        raise TimeoutError("uncertain local outcome")

    async def inconsistent_read(*args, **kwargs):
        record = await read(*args, **kwargs)
        if attempts:
            if mismatch == "tenant":
                record["tenant_id"] = "other"
            elif mismatch == "context":
                record["payload"]["referral_pending"]["context"] = {}
            elif mismatch == "version":
                record["aggregate_version"] += 1
            else:
                record["payload"]["decision_service"]["decision_id"] = "different"
        return record

    monkeypatch.setattr(diagnoses._store, "finish_referral", lose_ack)
    monkeypatch.setattr(diagnoses._store, "get", inconsistent_read)

    async def check():
        with pytest.raises(TimeoutError, match="uncertain local outcome"):
            await call(4)
        assert attempts == [5] and len(posts) == 2

    asyncio.run(check())


def test_referral_rejects_changed_diagnosis_and_unclaimed_finish(monkeypatch, tmp_path):
    import asyncio

    from anomaly_store import InvalidTransition
    from routers import diagnoses

    async def check():
        call, posts, _, release = _referral_race(monkeypatch, tmp_path)
        row = confirmed_record()
        ref, tenant = row["anomaly_ref"], row["tenant_id"]
        with pytest.raises(InvalidTransition, match="referral_diagnosis_changed"):
            await diagnoses._store.reserve_referral(
                ref, expected_version=4, tenant_id=tenant, diagnosis={}, context={}
            )
        with pytest.raises(InvalidTransition, match="referral_reservation_mismatch"):
            await diagnoses._store.finish_referral(
                ref, reserved_version=4, tenant_id=tenant, result=None
            )
        assert posts == []
        release.set()
        assert (await call(4))["anomaly"]["status"] == "decision_referred"

    asyncio.run(check())


@pytest.mark.parametrize("boundary", ["before_commit", "own_claim", "other_claim"])
def test_only_our_own_committed_referral_may_recover_a_lost_claim_ack(
    monkeypatch, tmp_path, boundary
):
    import asyncio

    from routers import diagnoses

    call, posts, _, release = _referral_race(monkeypatch, tmp_path)
    release.set()
    reserve = diagnoses._store.reserve_referral

    async def lose_ack(ref, **kwargs):
        if boundary == "other_claim":
            kwargs["attempt_id"] = "another"
        if boundary != "before_commit":
            await reserve(ref, **kwargs)
        raise TimeoutError("lost claim acknowledgement")

    monkeypatch.setattr(diagnoses._store, "reserve_referral", lose_ack)

    async def check():
        if boundary == "own_claim":
            response = await call(4)
            assert response["anomaly"]["status"] == "decision_referred"
            assert "referral_pending" not in response["anomaly"]["payload"]
            assert len(posts) == 2
        else:
            with pytest.raises(TimeoutError, match="lost claim acknowledgement"):
                await call(4)
            assert posts == []

    asyncio.run(check())


def test_strict_referral_checks_lineage_before_claim_and_pins_it_for_retry(monkeypatch, tmp_path):
    import asyncio

    from fastapi import HTTPException
    from pydantic import ValidationError
    from routers import diagnoses

    monkeypatch.setenv("ENVIRONMENT", "production")
    _, posts, _, release = _referral_race(monkeypatch, tmp_path, fail_second=True)
    release.set()
    row = confirmed_record()
    ref = row["anomaly_ref"]
    lineage = {
        "crop_id": "wheat",
        "cultivar_id": "yecora",
        "agronomic_context_snapshot_id": "agctx_" + "a" * 20,
        "field_historical_context_snapshot_id": "fhist_" + "b" * 20,
        "feature_manifest_id": "fmanif_" + "c" * 20,
        "feature_manifest_hash": "d" * 64,
    }

    async def refer(version, context):
        request = diagnoses.ReferralRequest(
            expected_version=version,
            field_state_ref="urn:sahool:field-state:1",
            agronomic_context=context,
        )
        return await diagnoses.refer_to_decision(ref, request, authorization="", token="fixture")

    async def check():
        with pytest.raises(HTTPException) as missing:
            await refer(4, None)
        assert (missing.value.status_code, missing.value.detail) == (
            422,
            "agronomic_context_required",
        )
        for invalid in (
            {},
            {**lineage, "feature_manifest_hash": "bad"},
            {**lineage, "crop_id": " "},
        ):
            with pytest.raises(ValidationError):
                await refer(4, invalid)
        assert posts == []
        first = await diagnoses._store.get(ref, tenant_id=row["tenant_id"])
        assert first["aggregate_version"] == 4
        with pytest.raises(HTTPException) as lost:
            await refer(4, lineage)
        assert lost.value.status_code == 424
        with pytest.raises(HTTPException) as changed:
            await refer(6, {**lineage, "cultivar_id": "other"})
        assert changed.value.detail == "referral_context_changed"
        assert len(posts) == 2
        saved = await refer(6, lineage)
        assert saved["anomaly"]["status"] == "decision_referred"
        assert len(posts) == 4

    asyncio.run(check())
