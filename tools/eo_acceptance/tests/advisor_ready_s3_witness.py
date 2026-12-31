"""Opt-in disposable lab witness: actual raster HTTP -> canonical advisor reads.

Called inside the real, same-row S3 READY/Zarr qualification while its fixture
is intact. No application is configured to consume Zarr; the independent
owner/manifest comparison binds the existing COG-backed reader to those bytes.
Production endpoints, credentials, data, workers and decisions are prohibited.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

READ_DSN = "postgresql://sahool_app_reader@127.0.0.1:5435/sahool"


def _need(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def _measure(value, expected):
    _need(type(value) in (int, float) and math.isfinite(value), "nonfinite_measurement")
    _need(abs(value - expected) <= 0.000050001, "source_pixel_mean_mismatch")


def _guard(bucket, prefix):
    _need(os.getenv("GEO_R17_ADVISOR_LIVE_REQUIRED") == "1", "explicit_lab_required")
    _need(os.getenv("SAHOOL_S3_ACCEPTANCE_DISPOSABLE") == "1", "disposable_minio_required")
    _need(
        os.getenv("RASTER_TEST_DATABASE_URL")
        in {
            "postgresql://sahool_app@localhost:5435/sahool",
            "postgresql://sahool_app@127.0.0.1:5435/sahool",
        },
        "disposable_pg_required",
    )
    _need(os.getenv("GEO_R17_ADVISOR_READ_DATABASE_URL") == READ_DSN, "readonly_pg_required")
    _need(re.fullmatch(r"geo-r(?:14|16|17)-[0-9a-f]{32}", bucket), "synthetic_bucket_required")
    _need(re.fullmatch(r"synthetic/[A-Za-z0-9_-]+", prefix), "synthetic_prefix_required")
    _need(bucket == os.getenv("S3_BUCKET"), "bucket_mismatch")
    port = os.environ["S3_TEST_HOST_PORT"]
    _need(port.isdigit() and 1 <= int(port) <= 65535, "loopback_port_required")
    endpoint = "http://127.0.0.1:" + port
    _need(endpoint == os.getenv("S3_ENDPOINT"), "endpoint_mismatch")
    _need(
        re.fullmatch(r"sahool-s3-acceptance-[0-9a-f]{8}", os.environ["S3_TEST_PROJECT"]),
        "disposable_project_required",
    )
    _need(
        re.fullmatch(r"sha256:[0-9a-f]{64}", os.environ["S3_TEST_IMAGE_ID"]),
        "pinned_image_required",
    )
    _need(
        os.getenv("S3_TEST_ROOT_USER") == os.getenv("S3_ACCESS_KEY")
        and os.getenv("S3_TEST_ROOT_PASSWORD") == os.getenv("S3_SECRET_KEY"),
        "fixture_provisioner_required",
    )
    return endpoint


async def _read_role_and_row(identity, uri):
    import asyncpg

    conn = await asyncpg.connect(READ_DSN, command_timeout=10, statement_cache_size=0)
    try:
        async with conn.transaction(readonly=True):
            role = await conn.fetchrow("""SELECT current_user='sahool_app_reader' AS expected,
                NOT (rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole) AS limited,
                row_security_active('raster_assets') AS rls_assets,
                row_security_active('fields') AS rls_fields,
                NOT has_table_privilege('raster_assets','INSERT,UPDATE,DELETE') AS no_asset_writes,
                NOT has_table_privilege('fields','INSERT,UPDATE,DELETE') AS no_field_writes,
                current_setting('transaction_read_only')='on' AS readonly,
                current_setting('default_transaction_read_only')='on' AS role_readonly,
                PostGIS_version() AS postgis FROM pg_roles WHERE rolname=current_user""")
            _need(role is not None and all(role.values()), "restricted_readonly_role_required")
            await conn.execute(
                "SELECT set_config('app.current_tenant',$1,false)", identity["tenant_id"]
            )
            row = await conn.fetchrow(
                """SELECT id, xmin::text AS version, cog_uri, scene_id,
                acquisition_date::text AS day, geometry_revision, algorithm_version, qa_mask_version,
                field_geometry_hash, asset_status, index_name FROM raster_assets
                WHERE id=$1 AND field_id=$2 AND tenant_id=$3::uuid""",
                identity["asset_id"],
                identity["field_id"],
                identity["tenant_id"],
            )
            _need(
                row is not None
                and row["cog_uri"] == uri
                and row["asset_status"] == "ready"
                and row["index_name"] == "ndvi",
                "owner_remote_ready_mismatch",
            )
            pairs = {
                "id": "asset_id",
                "version": "row_version",
                "day": "acquisition_date",
                "scene_id": "scene_id",
                "geometry_revision": "geometry_revision",
                "algorithm_version": "algorithm_version",
                "qa_mask_version": "qa_mask_version",
                "field_geometry_hash": "field_geometry_hash",
            }
            _need(
                all(row[k] == identity[v] for k, v in pairs.items()),
                "owner_row_version_or_lineage_changed",
            )
            await conn.execute("SELECT set_config('app.current_tenant',$1,false)", str(uuid4()))
            _need(
                not await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM raster_assets WHERE id=$1)", identity["asset_id"]
                ),
                "cross_tenant_row_visible",
            )
            return True
    finally:
        await conn.close()


@contextmanager
def _readonly_s3(repo, bucket, marker):
    # Existing pinned container includes mc (the compose healthcheck uses it).
    # Add one fixture-scoped read-only credential, then remove it and policy.
    project = os.environ["S3_TEST_PROJECT"]
    compose = [
        "docker",
        "compose",
        "-p",
        project,
        "-f",
        str(repo / "tests/integration/s3_minio_gdal.compose.yml"),
    ]
    cid = subprocess.check_output([*compose, "ps", "-q", "s3-acceptance-minio"], text=True).strip()
    _need(bool(re.fullmatch(r"[0-9a-f]{64}", cid)), "lab_container_required")
    image = subprocess.check_output(
        ["docker", "inspect", "--format", "{{.Image}}", cid], text=True
    ).strip()
    _need(image == os.environ["S3_TEST_IMAGE_ID"], "lab_container_image_changed")
    name = "geo-reader-" + secrets.token_hex(8)
    # Keep the disposable mc argument unambiguous even if the random token starts with "-".
    password = "g" + secrets.token_urlsafe(28)
    env = dict(
        os.environ,
        GEO_LAB_RO_USER=name,
        GEO_LAB_RO_SECRET=password,
        MC_HOST_geoqa=(
            f"http://{quote(os.environ['S3_TEST_ROOT_USER'], safe='')}:"
            f"{quote(os.environ['S3_TEST_ROOT_PASSWORD'], safe='')}@127.0.0.1:9000"
        ),
    )
    policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": ["s3:GetBucketLocation", "s3:ListBucket"],
                "Resource": [f"arn:aws:s3:::{bucket}"],
            },
            {
                "Effect": "Allow",
                "Action": ["s3:GetObject"],
                "Resource": [
                    f"arn:aws:s3:::{bucket}/synthetic/*",
                    f"arn:aws:s3:::{bucket}/{marker}",
                ],
            },
        ],
    }

    # Do not print admin commands, secrets, or the admin response.
    def mc(command, data=None):
        subprocess.run(
            [
                *compose,
                "exec",
                "-T",
                "-e",
                "GEO_LAB_RO_USER",
                "-e",
                "GEO_LAB_RO_SECRET",
                "-e",
                "MC_HOST_geoqa",
                "s3-acceptance-minio",
                "sh",
                "-ec",
                command,
            ],
            env=env,
            input=data,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=20,
            check=True,
        )

    created_policy = created_user = False
    try:
        mc(
            'p="/tmp/${GEO_LAB_RO_USER}.json"; trap \'rm -f "$p"\' EXIT; cat > "$p"; mc admin policy create geoqa "$GEO_LAB_RO_USER" "$p"',
            json.dumps(policy),
        )
        created_policy = True
        mc('mc admin user add geoqa "$GEO_LAB_RO_USER" "$GEO_LAB_RO_SECRET"')
        created_user = True
        mc('mc admin policy attach geoqa "$GEO_LAB_RO_USER" --user "$GEO_LAB_RO_USER"')
        yield name, password
    finally:
        if created_user:
            mc('mc admin user remove geoqa "$GEO_LAB_RO_USER"')
        if created_policy:
            mc('mc admin policy remove geoqa "$GEO_LAB_RO_USER"')


def _owner_bytes(s3, bucket, key, sha):
    version = s3.head_object(Bucket=bucket, Key=key)["ETag"]
    with closing(s3.get_object(Bucket=bucket, Key=key, IfMatch=version)["Body"]) as stream:
        _need(hashlib.sha256(stream.read()).hexdigest() == sha, "owner_cog_sha_mismatch")
    _need(s3.head_object(Bucket=bucket, Key=key)["ETag"] == version, "owner_cog_version_changed")
    return version


def run_witness(*, catalogue, bucket, prefix, output, anchor, exercise_faults, raster):
    """Called by isolated fixture after remote equality and before chunk mutation."""
    endpoint = _guard(bucket, prefix)
    import boto3
    import numpy as np
    import xarray as xr
    from botocore.config import Config

    from tools.eo_acceptance import qualify_raster_zarr as bridge
    from tools.eo_acceptance.tests.test_qualify_raster_zarr_s3 import _open_remote, _remote_receipt

    repo = Path(__file__).resolve().parents[3]
    platform_python = Path(os.environ["GEO_R17_ADVISOR_PYTHON"])
    _need(
        platform_python.is_absolute() and platform_python.is_file(),
        "separate_platform_environment_required",
    )
    output = Path(output)
    manifest = bridge.verify_bundle(output, anchor)
    identity = manifest["identity"]
    _need(
        identity["tenant_id"] == catalogue.tenant
        and identity["field_id"] == catalogue.field
        and identity["indicator"] == "ndvi",
        "fixture_identity_mismatch",
    )
    _need(all(identity.values()), "complete_synthetic_lineage_required")
    key = "synthetic/indicator.tif"
    uri = f"s3://{bucket}/{key}"
    _need(asyncio.run(_read_role_and_row(identity, uri)), "owner_before_mismatch")
    sums, valid = [], 0
    with xr.open_zarr(output / "data.zarr", consolidated=True, chunks=None) as ds:
        values = ds.indicator.values
        selected = values[np.isfinite(values)].astype("float64")
        sums.append(float(selected.sum()))
        valid += selected.size
    _need(valid == manifest["valid_pixels"] and valid > 0, "valid_count_mismatch")
    mean = math.fsum(sums) / valid
    # The lab COG and all remote Zarr chunks must remain exact across HTTP calls.
    with _readonly_s3(repo, bucket, raster.zarr_commit_key(identity)) as (user, password):
        s3 = boto3.client(
            "s3",
            endpoint_url=endpoint,
            region_name="us-east-1",
            aws_access_key_id=user,
            aws_secret_access_key=password,
            config=Config(s3={"addressing_style": "path"}),
        )
        _need(prefix == "synthetic/" + anchor, "unbound_generation_prefix")
        raster.require_zarr_generation(s3, identity, anchor)
        before = _remote_receipt(s3, bucket, prefix, anchor)
        # Resolve the committed generation again using only the reader role.
        with _open_remote(bucket, prefix, endpoint, user, password) as remote:
            data = remote.indicator.compute(scheduler="threads", num_workers=2).values
            _need(np.array_equal(data, values, equal_nan=True), "remote_generation_mismatch")
            mean = float(np.nanmean(data, dtype="float64"))
            # Synthetic read-only comparison on the same open session. Alternate
            # order to avoid assigning the first read to the same backend.
            from time import perf_counter

            import dask

            rows, cols = data.shape
            windows = [
                (slice(i * 13 % rows, i * 13 % rows + 16), slice(i * 17 % cols, i * 17 % cols + 16))
                for i in range(100)
            ]
            reads = [remote.indicator.data[r, c] for r, c in windows]
            timings = {"serial_ms": [], "batch_ms": []}
            with dask.config.set(scheduler="threads", num_workers=2):
                for trial in range(6):
                    for batch in (bool(trial % 2), not bool(trial % 2)):
                        start = perf_counter()
                        results = dask.compute(*reads) if batch else [x.compute() for x in reads]
                        timings["batch_ms" if batch else "serial_ms"].append(
                            round((perf_counter() - start) * 1000, 3)
                        )
                        for actual, (r, c) in zip(results, windows, strict=True):
                            _need(
                                np.array_equal(actual, values[r, c], equal_nan=True),
                                "window_mismatch",
                            )
        raster.require_zarr_generation(s3, identity, anchor)
        _need(_remote_receipt(s3, bucket, prefix, anchor) == before, "changed_during_read")
        version = _owner_bytes(s3, bucket, key, manifest["source_cog_sha256"])
        # Child processes use an allow-list environment rather than inheriting any
        # production service config, provider secrets or worker settings.
        env = {
            k: os.environ[k]
            for k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "PGPASSWORD")
            if k in os.environ
        }
        env.update(
            {
                "DATABASE_URL": READ_DSN,
                "RASTER_READ_POOL_SIZE": "0",
                "SAHOOL_ENV": "development",
                "RASTER_UPLOAD_DIR": str(output.parent / "raster-http-private"),
                "RASTER_FOLLOWUP_TENANTS": "",
                "RASTER_CDSE_RECOVERY_TENANTS": "",
                "RASTER_LAYER_EVICT_ENABLED": "false",
                "SAHOOL_AGENT_TOKEN": secrets.token_urlsafe(32),
                "S3_ENDPOINT": endpoint,
                "S3_BUCKET": bucket,
                "S3_ACCESS_KEY": user,
                "S3_SECRET_KEY": password,
                "S3_USE_SSL": "false",
                "S3_REGION": "us-east-1",
                "S3_ALLOW_PLAINTEXT_LOOPBACK": "true",
                "S3_ALLOW_FILE_FALLBACK": "false",
                "AWS_EC2_METADATA_DISABLED": "true",
                "NO_PROXY": "127.0.0.1",
                "no_proxy": "127.0.0.1",
                "PYTHONPATH": f"{repo}/services/raster-service:{repo}",
            }
        )
        log = output.parent / "raster-http.log"
        with socket.socket() as listener, log.open("wb") as stream:
            listener.bind(("127.0.0.1", 0))
            listener.listen(128)
            address = listener.getsockname()
            env["RASTER_SERVICE_URL"] = f"http://{address[0]}:{address[1]}"
            server = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "main:app",
                    "--fd",
                    str(listener.fileno()),
                    "--lifespan",
                    "on",
                    "--no-access-log",
                ],
                cwd=repo / "services/raster-service",
                env=env,
                stdout=stream,
                stderr=subprocess.STDOUT,
                pass_fds=(listener.fileno(),),
            )
            listener.close()
            try:
                import httpx

                for _ in range(80):
                    _need(server.poll() is None, "raster_service_exited")
                    try:
                        probe = httpx.get(
                            env["RASTER_SERVICE_URL"] + "/openapi.json",
                            timeout=1.0,
                            headers={
                                "X-Tenant-Id": identity["tenant_id"],
                                "X-Agent-Token": env["SAHOOL_AGENT_TOKEN"],
                            },
                        )
                        if probe.status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(0.25)
                else:
                    raise RuntimeError("raster_service_readiness_timeout")
                platform_env = dict(env, PYTHONPATH=f"{repo}/services/sahool-platform:{repo}")
                # Platform reads HTTP only; it needs neither DB nor S3 credentials.
                for k in ("DATABASE_URL", "PGPASSWORD", "S3_ACCESS_KEY", "S3_SECRET_KEY"):
                    platform_env.pop(k, None)

                def consume(mode):
                    result = subprocess.run(
                        [
                            str(platform_python),
                            str(Path(__file__).resolve()),
                            "--platform-consumer",
                            str(mean),
                            uri,
                            json.dumps(identity),
                            mode,
                        ],
                        cwd=repo,
                        env=platform_env,
                        capture_output=True,
                        text=True,
                        timeout=100,
                        check=False,
                    )
                    if result.returncode:
                        # Exception class/line information remains available in isolated
                        # driver logs; abort without exposing the credential-bearing env.
                        raise RuntimeError(
                            "canonical_adviser_consumer_failed: " + result.stderr[-3000:]
                        )
                    return json.loads(result.stdout.strip().splitlines()[-1])

                evidence = consume("healthy")
                _need(
                    _owner_bytes(s3, bucket, key, manifest["source_cog_sha256"]) == version,
                    "owner_cog_version_changed",
                )
                _need(_remote_receipt(s3, bucket, prefix, anchor) == before, "zarr_objects_changed")
                _need(asyncio.run(_read_role_and_row(identity, uri)), "owner_after_mismatch")
                faults = exercise_faults(consume)
                _need(set(faults) == {"stale", "corrupt"}, "incomplete_fault_probes")
                evidence["refusals"] = faults
                _need(
                    consume("healthy") == {k: v for k, v in evidence.items() if k != "refusals"},
                    "recovery_mismatch",
                )
                evidence["http_recovered"] = True
            finally:
                server.terminate()
                try:
                    server.wait(10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(5)
        _need(
            _owner_bytes(s3, bucket, key, manifest["source_cog_sha256"]) == version,
            "owner_cog_version_changed",
        )
        _need(_remote_receipt(s3, bucket, prefix, anchor) == before, "zarr_objects_changed")
    evidence.update(
        result="PASS_SCOPED",
        synthetic_100_windows=timings,
        committed_remote_zarr_reference=True,
        readonly_pg=True,
        readonly_s3=True,
        exact_row_before_after=True,
        same_cog_sha256=manifest["source_cog_sha256"],
        manifest_sha256=anchor,
        zarr_is_adviser_runtime_input=False,
        production_activation=False,
    )
    Path(os.environ["GEO_R17_ADVISOR_REPORT"]).write_text(json.dumps(evidence, indent=2) + "\n")
    return evidence


async def _platform_consumer(mean, uri, identity, mode):
    from api import raster_service_client as client
    from api.canonical_spectral_state import resolve_canonical_spectral_state
    from api.routers.decision_confidence import _satellite_component
    from core.canonical_field_state import compose_canonical_field_state
    from fastapi import HTTPException

    from services.ai_agronomist.field_measurements import measurements_ar
    from shared.ai.structured_advisory import fact_catalog

    field, tenant = identity["field_id"], identity["tenant_id"]
    day = identity["acquisition_date"]
    lineage = ("scene_id", "geometry_revision", "algorithm_version", "qa_mask_version")
    if mode in ("stale", "corrupt"):
        try:
            await client.get_indicator_grid(
                field, tenant_id=tenant, index="ndvi", date="latest", grid=16, timeout_s=20
            )
        except HTTPException as exc:
            _need(exc.status_code == 424, f"unexpected_http_{exc.status_code}")
            status = exc.status_code
            detail = exc.detail.get("detail", exc.detail)
            code = detail.get("code")
            expected = (
                "RASTER_INDICATOR_PRODUCT_UNAVAILABLE"
                if mode == "stale"
                else "RASTER_GRID_READ_FAILED"
            )
            _need(
                code == expected
                and detail.get("field_id") == field
                and detail.get("index") == "ndvi",
                f"unexpected_refusal_{code}",
            )
        else:
            raise RuntimeError("grid_not_refused")
        state = await resolve_canonical_spectral_state(tenant_id=tenant, field_id=field)
        _need(state is None, "refused_scene_in_canonical_state")
        now = datetime.now(UTC)
        snapshot = compose_canonical_field_state(
            tenant_id=tenant,
            field_id=field,
            season_id=None,
            as_of_time=now.isoformat(),
            spectral=state,
        ).to_dict()
        _need(
            "/spectral/indices/ndvi" not in fact_catalog(snapshot, field_id=field),
            "refused_fact_visible",
        )
        shown = measurements_ar(snapshot, field_id=field, permitted={"spectral"}, now=now)
        _need("NDVI" not in (shown or ""), "refused_measurement_rendered")
        return {
            "grid_http": status,
            "code": code,
            "canonical_absent": True,
            "fact_absent": True,
            "measurement_withheld": True,
        }
    grid = await client.get_indicator_grid(
        field, tenant_id=tenant, index="ndvi", date="latest", grid=16, timeout_s=20
    )
    _need(
        client.observed_indicator_product(grid, field_id=field, index="ndvi"), "owner_grid_refused"
    )
    provenance = grid["indicator_product"]["provenance"]
    _need(
        grid.get("date") == day and grid.get("stats_basis") == "source_pixels",
        "grid_acquisition_or_basis_mismatch",
    )
    _need(
        provenance.get("source_uri") == uri and provenance.get("acquisition_datetime") == day,
        "grid_source_lineage_mismatch",
    )
    _need(
        all(
            provenance.get(k) == identity[k]
            for k in ("scene_id", "algorithm_version", "qa_mask_version")
        ),
        "grid_provenance_mismatch",
    )
    _need(
        grid["grid_identity"]["geometry_revision"] == identity["geometry_revision"],
        "grid_geometry_mismatch",
    )
    _measure(grid["stats"]["mean"], mean)
    canonical = await resolve_canonical_spectral_state(tenant_id=tenant, field_id=field)
    _need(
        canonical is not None
        and canonical.get("source_authority") == "raster-service"
        and canonical.get("quality_status") == "validated",
        "canonical_state_refused",
    )
    record = canonical["index_provenance"]["ndvi"]
    _need(
        record.get("quality_basis") == "raster_quality_gate"
        and record.get("acquisition_date") == day,
        "canonical_evidence_mismatch",
    )
    _need(all(record.get(k) == identity[k] for k in lineage), "canonical_lineage_mismatch")
    _need(
        not record.get("asset_id") and not record.get("source_uri"),
        "canonical_unattested_asset_or_uri",
    )
    _measure(record.get("value"), mean)
    _measure(canonical["indices"]["ndvi"], mean)
    now = datetime.now(UTC)
    snapshot = compose_canonical_field_state(
        tenant_id=tenant,
        field_id=field,
        season_id=None,
        as_of_time=now.isoformat(),
        spectral=canonical,
    ).to_dict()
    _need(
        snapshot.get("operational_eligible") is False, "incomplete_state_cannot_authorize_decision"
    )
    fact = fact_catalog(snapshot, field_id=field).get("/spectral/indices/ndvi")
    _need(fact is not None, "adviser_fact_withheld")
    _measure(fact.get("value"), mean)
    rendered = measurements_ar(snapshot, field_id=field, permitted={"spectral"}, now=now)
    _need("NDVI" in rendered and day in rendered, "adviser_reading_not_rendered")
    # Mirror only an already validated observation in a separate lab snapshot.
    # Never let the shadow supply missing lineage or rescue a refused COG.
    shadow = {
        **canonical,
        "indices": {**canonical["indices"], "ndvi": mean},
        "index_provenance": {
            **canonical["index_provenance"],
            "ndvi": {**record, "value": mean},
        },
    }
    comparison = compose_canonical_field_state(
        tenant_id=tenant,
        field_id=field,
        season_id=None,
        as_of_time=now.isoformat(),
        spectral=shadow,
    ).to_dict()
    _need(comparison.get("operational_eligible") is False, "shadow_decision")
    shadow_fact = fact_catalog(comparison, field_id=field)["/spectral/indices/ndvi"]
    _measure(shadow_fact.get("value"), mean)
    _need(
        measurements_ar(comparison, field_id=field, permitted={"spectral"}, now=now) == rendered,
        "shadow_render_mismatch",
    )
    # A matching render alone would also pass if the renderer ignored the input.
    # Change only this in-memory lab copy, never the validated owner observation.
    control_value = 0.52 if mean < 0.47 else 0.42
    shadow["indices"]["ndvi"] = control_value
    shadow["index_provenance"]["ndvi"]["value"] = control_value
    control = compose_canonical_field_state(
        tenant_id=tenant,
        field_id=field,
        season_id=None,
        as_of_time=now.isoformat(),
        spectral=shadow,
    ).to_dict()
    _need(control.get("operational_eligible") is False, "control_decision")
    control_fact = fact_catalog(control, field_id=field)["/spectral/indices/ndvi"]
    _measure(control_fact["value"], control_value)
    changed = measurements_ar(control, field_id=field, permitted={"spectral"}, now=now)
    _need(
        f"NDVI {control_value}" in (changed or "") and changed != rendered, "ignored_shadow_value"
    )
    points = await client.latest_index_points(field, tenant_id=tenant, index="ndvi", count=1)
    _need(isinstance(points, list) and len(points) == 1, "latest_point_missing")
    point = points[0]
    _need(
        point.get("datetime") == day
        and point.get("source_uri") == uri
        and all(point.get(k) == identity[k] for k in lineage),
        "latest_point_lineage_mismatch",
    )
    _measure(point.get("mean"), mean)
    score, _ = _satellite_component(points, now.date())
    _need(
        score == 1.0 and 0 <= (now.date() - date.fromisoformat(day)).days <= 5, "freshness_mismatch"
    )
    return {
        "zarr_shadow_render_equal": True,
        "shadow_control_changed_render": True,
        "actual_http": True,
        "canonical_value_confirmed": True,
        "typed_adviser_renderer_confirmed": True,
        "latest_point_confirmed": True,
        "freshness_component": score,
        "decision_authorized": False,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform-consumer", action="store_true", required=True)
    parser.add_argument("mean", type=float)
    parser.add_argument("uri")
    parser.add_argument("identity", type=json.loads)
    parser.add_argument("mode", choices=("healthy", "stale", "corrupt"))
    args = parser.parse_args()
    print(
        json.dumps(
            asyncio.run(_platform_consumer(args.mean, args.uri, args.identity, args.mode)),
            sort_keys=True,
        )
    )
