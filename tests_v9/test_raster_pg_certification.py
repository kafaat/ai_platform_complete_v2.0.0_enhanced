"""The raster gate must certify the actual JUnit output before probing PostgreSQL."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest

from scripts.raster_pg import required_cases

pytestmark = pytest.mark.unit

# Independent fixture: removing a required case from the adapter must fail a test.
LIVE_CASES = [
    (
        "test_raster_batch_postgres_integration",
        "test_database_connection_uses_an_unprivileged_nonowner_role",
    ),
    (
        "test_raster_batch_postgres_integration",
        "test_real_postgres_dual_worker_recovery_and_fencing",
    ),
    (
        "test_raster_batch_postgres_integration",
        "test_distinct_claim_cannot_reuse_an_existing_job_id",
    ),
    (
        "test_raster_batch_postgres_integration",
        "test_concurrent_claims_share_one_lease_and_one_attempt[2]",
    ),
    (
        "test_raster_batch_postgres_integration",
        "test_concurrent_claims_share_one_lease_and_one_attempt[8]",
    ),
    (
        "test_single_scene_concurrent_pg",
        "test_concurrent_enqueue_leaves_one_item_and_no_orphan_run[2]",
    ),
    (
        "test_single_scene_concurrent_pg",
        "test_concurrent_enqueue_leaves_one_item_and_no_orphan_run[8]",
    ),
    (
        "test_single_scene_concurrent_pg",
        "test_an_image_from_before_its_share_was_recorded_is_processed_again",
    ),
    (
        "test_ndvi_batch_pg",
        "test_current_and_batch_recheck_catalog_ownership_and_asset_state",
    ),
    ("test_ndvi_batch_pg", "test_batch_sql_rejects_misbound_rows_before_the_reader"),
    (
        "test_ndvi_batch_pg",
        "test_the_catalogue_keeps_a_replaced_version_out_of_every_decision[corrupt]",
    ),
    (
        "test_ndvi_batch_pg",
        "test_the_catalogue_keeps_a_replaced_version_out_of_every_decision[missing]",
    ),
    ("test_raster_read_pool", "test_real_reuse_resets_tenant_and_isolated_from_other_loops"),
    ("test_raster_read_pool", "test_date_discovery_reuses_lease_without_leaking_tenant"),
] + [
    ("test_drone_quality_record_pg", case)  # ADR-0061
    for case in (
        "test_a_reviewed_inspection_makes_one_drone_image_evidence_for_every_reader[ndvi]",
        "test_a_reviewed_inspection_makes_one_drone_image_evidence_for_every_reader[savi]",
        "test_a_record_speaks_for_its_own_image_only",
        "test_a_record_is_of_these_bytes",
        "test_a_reported_cloud_of_zero_does_not_stand_in_for_the_inspection[ndvi-no mask]",
        "test_a_satellite_image_measured_clear_needs_no_inspection",
        "test_an_inspection_reaches_the_canonical_store_and_so_does_its_withdrawal",
        "test_a_newer_record_of_the_image_ends_the_acceptance_of_the_older_one",
        "test_a_review_is_kept_only_with_its_offer",
        "test_the_observation_of_another_product_is_not_offered[field_id-another]",
        "test_the_observation_of_another_product_is_not_offered[scene_id-another-flight]",
        "test_bytes_replaced_after_the_verdict_never_go_out_as_inspected",
        "test_the_share_is_rasters_own_and_keeps_its_minimum",
        "test_no_record_can_speak_for_a_satellite_image[custom]",
        "test_no_record_can_speak_for_a_satellite_image[sentinel2_l2a]",
        "test_the_author_is_the_signed_caller_and_nobody_else",
        "test_the_specialty_must_be_held_when_the_record_is_made",
        "test_the_review_is_another_persons_and_given_once",
        "test_not_being_able_to_look_is_not_an_absent_record",
        "test_nobody_holds_the_specialty_until_an_owner_grants_it",
        "test_a_drone_upload_does_not_pass_for_a_satellite_image[as received]",
        "test_one_tenants_upload_says_nothing_to_another",
        "test_a_side_file_the_digest_does_not_cover_refuses_the_image[.aux.xml]",
        "test_an_image_without_a_georeference_is_not_recorded[crs]",
        "test_a_failed_look_takes_no_answer_from_the_satellite_fields",
        "test_the_farm_sets_how_small_an_ndvi_change_the_map_calls_a_change",
    )
]
LIVE_CASES += [
    ("test_cdse_timeline_pg", f"test_native_timestamp_must_belong_to_this_pixel_source[{case}]")
    for case in (
        "verified",
        "wrong_scene",
        "wrong_cog",
        "wrong_day",
        "no_valid_pixels",
        "no_receipt",
        "wrong_algorithm",
        "wrong_mask",
        "bare_date",
    )
]
LIVE_CASES += [
    (
        "test_cdse_backfill_recovery_pg",
        "test_backfill_tenant_transaction_enforces_rls_and_resets_after_error",
    ),
    ("test_cdse_shutdown_pg", "test_ready_asset_keeps_foreign_run_item_ownership"),
    (
        "test_ndvi_publication_pg",
        "test_publication_uses_raw_cog_identity_and_resets_pooled_tenant",
    ),
    (
        "test_field_product_ownership_pg",
        "test_coincident_fields_separate_inserts_reads_and_retries",
    ),
]

LIVE_CASES += [
    (
        "test_ndvi_batch_pg",
        "test_an_image_withdrawn_elsewhere_is_not_decided_on_in_an_outage[the database]",
    ),
    (
        "test_ndvi_batch_pg",
        "test_an_image_withdrawn_elsewhere_is_not_decided_on_in_an_outage[the image query]",
    ),
    (
        "test_ndvi_batch_pg",
        "test_a_copy_in_memory_answers_only_while_the_catalogue_names_its_file[cdse-evalscript-sha256:84c00a126afeca98ce81397ace61e2799217065d9f498c2aee2dcc968a83abe2-corrupt]",
    ),
    (
        "test_ndvi_batch_pg",
        "test_a_copy_in_memory_answers_only_while_the_catalogue_names_its_file[cdse-evalscript-sha256:84c00a126afeca98ce81397ace61e2799217065d9f498c2aee2dcc968a83abe2-missing]",
    ),
    (
        "test_ndvi_batch_pg",
        "test_a_copy_in_memory_answers_only_while_the_catalogue_names_its_file[cdse-evalscript-sha256:a2063d674a84d174a4d52d311989930e4d3a3116e64987722e5a871caf2976e0-corrupt]",
    ),
    (
        "test_ndvi_batch_pg",
        "test_a_copy_in_memory_answers_only_while_the_catalogue_names_its_file[cdse-evalscript-sha256:a2063d674a84d174a4d52d311989930e4d3a3116e64987722e5a871caf2976e0-missing]",
    ),
    (
        "test_ndvi_batch_pg",
        "test_a_copy_in_memory_answers_only_while_the_catalogue_names_its_file[another-producer/1-corrupt]",
    ),
    (
        "test_ndvi_batch_pg",
        "test_a_copy_in_memory_answers_only_while_the_catalogue_names_its_file[another-producer/1-missing]",
    ),
    ("test_ndvi_batch_pg", "test_an_older_radar_image_does_not_answer_for_the_latest[corrupt]"),
    ("test_ndvi_batch_pg", "test_an_older_radar_image_does_not_answer_for_the_latest[missing]"),
    ("test_ndvi_batch_pg", "test_an_issued_address_stands_on_the_ready_row_of_its_own_file"),
    ("test_ndvi_batch_pg", "test_a_field_whose_only_image_has_no_capture_day_has_no_image"),
    ("test_ndvi_publication_pg", "test_a_reused_uri_does_not_authorize_an_old_layer[index]"),
    (
        "test_ndvi_publication_pg",
        "test_a_reused_uri_does_not_authorize_an_old_layer[acquisition_date]",
    ),
    ("test_ndvi_publication_pg", "test_a_reused_uri_does_not_authorize_an_old_layer[scene_id]"),
    (
        "test_ndvi_publication_pg",
        "test_a_reused_uri_does_not_authorize_an_old_layer[geometry_revision]",
    ),
    ("test_ndvi_batch_pg", "test_committed_withdrawal_during_outage_requires_fresh_listing"),
    ("test_ndvi_batch_pg", "test_withdrawal_between_read_and_answer[series]"),
    ("test_ndvi_batch_pg", "test_withdrawal_between_read_and_answer[batch]"),
    ("test_ndvi_batch_pg", "test_withdrawal_between_read_and_answer[prescription]"),
    ("test_ndvi_batch_pg", "test_withdrawal_between_read_and_answer[means]"),
    ("test_ndvi_batch_pg", "test_withdrawal_between_read_and_answer[pixel]"),
    ("test_ndvi_batch_pg", "test_withdrawal_between_read_and_answer[older]"),
    ("test_ndvi_batch_pg", "test_withdrawal_between_read_and_answer[quality]"),
    ("test_ndvi_batch_pg", "test_withdrawal_between_read_and_answer[change]"),
    ("test_ndvi_batch_pg", "test_withdrawal_between_read_and_answer[bundle]"),
    ("test_ndvi_batch_pg", "test_only_a_row_the_batch_rests_on_can_refuse_it[own_older]"),
    ("test_ndvi_batch_pg", "test_only_a_row_the_batch_rests_on_can_refuse_it[neighbour_older]"),
    ("test_ndvi_batch_pg", "test_only_a_row_the_batch_rests_on_can_refuse_it[touched]"),
    ("test_ndvi_batch_pg", "test_only_a_row_the_batch_rests_on_can_refuse_it[own_newer]"),
    ("test_ndvi_batch_pg", "test_only_a_row_the_batch_rests_on_can_refuse_it[newer_refused]"),
]


def _report(path, cases=LIVE_CASES, unsuccessful=None):
    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite", tests=str(len(cases)))
    for module, name in cases:
        case = ET.SubElement(
            suite, "testcase", classname=f"services.raster-service.{module}", name=name
        )
    if unsuccessful is not None:
        ET.SubElement(case, unsuccessful)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def _session(path, status=pytest.ExitCode.OK):
    writer = Mock()
    config = SimpleNamespace(
        option=SimpleNamespace(xmlpath=str(path), raster_pg_major=15),
        get_terminal_writer=lambda: writer,
    )
    return SimpleNamespace(config=config, exitstatus=status), writer


def _finish(session, exitstatus=pytest.ExitCode.OK):
    """Resume the wrapper around the inner hooks, without running real PG probes."""
    hook = required_cases.pytest_sessionfinish(session, exitstatus)
    next(hook)
    with pytest.raises(StopIteration):
        next(hook)


@pytest.fixture
def evidence_guard(monkeypatch):
    guard = Mock(return_value=0)
    monkeypatch.setattr(required_cases.live_pg_evidence_guard, "main", guard)
    return guard


@pytest.mark.parametrize(
    ("major", "contract"),
    [
        (15, "raster_live_pg_schema_contract.json"),
        (16, "raster_live_pg16_schema_contract.json"),
    ],
)
def test_complete_report_reaches_existing_guard_with_actual_junit_path(
    tmp_path, evidence_guard, major, contract
):
    stale_path = tmp_path / "ci-requested.xml"
    actual_path = tmp_path / "lab-selected.junit.xml"
    session, writer = _session(stale_path)
    session.config.option.raster_pg_major = major
    hook = required_cases.pytest_sessionfinish(session, pytest.ExitCode.OK)

    next(hook)
    evidence_guard.assert_not_called()
    assert not actual_path.exists()
    # Simulate JUnit writing after the shim has selected its own report path.
    session.config.option.xmlpath = str(actual_path)
    _report(actual_path)
    with pytest.raises(StopIteration):
        next(hook)

    assert session.exitstatus == pytest.ExitCode.OK
    writer.line.assert_not_called()
    evidence_guard.assert_called_once_with(
        [
            "--junit",
            str(actual_path),
            "--min-executed",
            str(len(LIVE_CASES)),
            "--evidence",
            str(actual_path.with_suffix(".evidence.json")),
            "--schema-contract",
            str(Path(__file__).resolve().parents[1] / "docs/architecture" / contract),
        ]
    )
    assert not stale_path.exists()


@pytest.mark.parametrize("missing", LIVE_CASES, ids=[name for _, name in LIVE_CASES])
def test_each_required_case_is_enforced_before_guard(tmp_path, evidence_guard, missing):
    path = tmp_path / "report.xml"
    _report(path, cases=[case for case in LIVE_CASES if case != missing])
    session, writer = _session(path)

    _finish(session)

    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    evidence_guard.assert_not_called()
    assert "missing JUnit cases" in writer.line.call_args.args[0]
    assert missing[1] in writer.line.call_args.args[0]
    assert not path.with_suffix(".evidence.json").exists()


@pytest.mark.parametrize("outcome", ["skipped", "failure", "error"])
def test_unsuccessful_case_never_reaches_guard(tmp_path, evidence_guard, outcome):
    path = tmp_path / "report.xml"
    _report(path, unsuccessful=outcome)
    session, writer = _session(path)

    _finish(session)

    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    evidence_guard.assert_not_called()
    assert "unsuccessful case" in writer.line.call_args.args[0]
    assert not path.with_suffix(".evidence.json").exists()


@pytest.mark.parametrize("problem", ["duplicate", "empty", "missing", "corrupt", "wrong-module"])
def test_invalid_report_never_reaches_guard(tmp_path, evidence_guard, problem):
    path = tmp_path / "report.xml"
    if problem == "duplicate":
        _report(path, cases=[*LIVE_CASES, LIVE_CASES[0]])
    elif problem == "empty":
        _report(path, cases=[])
    elif problem == "corrupt":
        path.write_text("<testsuites>", encoding="utf-8")
    elif problem == "wrong-module":
        _report(path, cases=[("unrelated_test_module", name) for _, name in LIVE_CASES])
    session, writer = _session(path)

    _finish(session)

    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    evidence_guard.assert_not_called()
    writer.line.assert_called_once()
    assert not path.with_suffix(".evidence.json").exists()


@pytest.mark.parametrize("failure", ["nonzero", "exit"])
def test_guard_failure_fails_the_pytest_session(tmp_path, evidence_guard, failure):
    path = tmp_path / "report.xml"
    _report(path)
    if failure == "nonzero":
        evidence_guard.return_value = 1
    else:
        evidence_guard.side_effect = required_cases.live_pg_evidence_guard.GuardExit(
            "PostgreSQL probe unavailable", "PSQL_CATALOGUE_QUERY_FAILED"
        )
    session, writer = _session(path)

    _finish(session)

    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    evidence_guard.assert_called_once()
    writer.line.assert_called_once()


@pytest.mark.parametrize("original_failure", [True, False], ids=["pytest", "inner-hook"])
def test_existing_failure_is_preserved_without_certification(
    tmp_path, evidence_guard, original_failure
):
    path = tmp_path / "report.xml"
    _report(path)
    session, writer = _session(path, status=pytest.ExitCode.INTERRUPTED)

    _finish(
        session,
        exitstatus=pytest.ExitCode.INTERRUPTED if original_failure else pytest.ExitCode.OK,
    )

    assert session.exitstatus == pytest.ExitCode.INTERRUPTED
    evidence_guard.assert_not_called()
    writer.line.assert_not_called()


def test_unconfigured_junit_fails_closed(tmp_path, evidence_guard):
    session, writer = _session(tmp_path / "report.xml")
    session.config.option.xmlpath = None

    _finish(session)

    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    evidence_guard.assert_not_called()
    writer.line.assert_called_once()
