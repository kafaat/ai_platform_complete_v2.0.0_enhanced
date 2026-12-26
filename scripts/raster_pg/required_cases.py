"""Certify raster cases from the JUnit path selected by the pytest process."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from scripts.ci import live_pg_evidence_guard

CONTRACT_DIR = Path(__file__).resolve().parents[2] / "docs/architecture"
SCHEMA_CONTRACTS = {
    15: CONTRACT_DIR / "raster_live_pg_schema_contract.json",
    16: CONTRACT_DIR / "raster_live_pg16_schema_contract.json",
}

REQUIRED_CASES = {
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
        "test_prepared_figures_follow_the_owner_the_boundary_and_the_image",
    ),
    (
        "test_ndvi_batch_pg",
        "test_the_job_prepares_every_named_tenant_and_only_its_own_fields",
    ),
    (
        "test_ndvi_batch_pg",
        "test_the_catalogue_keeps_a_replaced_version_out_of_every_decision[corrupt]",
    ),
    (
        "test_ndvi_batch_pg",
        "test_the_catalogue_keeps_a_replaced_version_out_of_every_decision[missing]",
    ),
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
    ("test_raster_read_pool", "test_real_reuse_resets_tenant_and_isolated_from_other_loops"),
    ("test_raster_read_pool", "test_date_discovery_reuses_lease_without_leaking_tenant"),
}


def pytest_addoption(parser):
    parser.addoption(
        "--raster-pg-major",
        type=int,
        choices=(15, 16),
        default=15,
        help="Expected PostgreSQL server major for raster certification",
    )


def validate(report: Path) -> None:
    """Require each live case once and reject unsuccessful cases in the report."""
    with report.open(encoding="utf-8") as stream:
        cases = ET.parse(stream).findall(".//testcase")
    if not cases:
        raise ValueError("empty JUnit report: no test cases")
    observed = set()
    for case in cases:
        name = case.get("name", "")
        identity = (case.get("classname", "").split(".")[-1], name)
        if any(case.find(tag) is not None for tag in ("failure", "skipped", "error")):
            raise ValueError(f"mandatory suite contains an unsuccessful case: {name}")
        if identity in observed:
            raise ValueError(f"duplicate JUnit case: {identity}")
        observed.add(identity)
    missing = REQUIRED_CASES - observed
    if missing:
        raise ValueError(f"missing JUnit cases: {sorted(missing)}")


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_sessionfinish(session, exitstatus):
    # The inner JUnit hook writes its report; the lab shim can change xmlpath.
    yield
    if exitstatus != pytest.ExitCode.OK or session.exitstatus != pytest.ExitCode.OK:
        return
    try:
        report = Path(session.config.option.xmlpath)
        validate(report)
        result = live_pg_evidence_guard.main(
            [
                "--junit",
                str(report),
                "--min-executed",
                str(len(REQUIRED_CASES)),
                "--evidence",
                str(report.with_suffix(".evidence.json")),
                "--schema-contract",
                str(SCHEMA_CONTRACTS[session.config.option.raster_pg_major]),
            ]
        )
        if result != 0:
            raise ValueError(f"live PostgreSQL evidence guard returned {result}")
    except (OSError, ET.ParseError, ValueError, TypeError, SystemExit) as exc:
        session.config.get_terminal_writer().line(f"Raster PG certification failed: {exc}")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
