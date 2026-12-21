"""EO-02 crop-classification sample query on the real schema, as the restricted role.

``GET /api/v1/market/crop-classification-readiness`` reads one candidate row per field from
the SQL in ``api/routers/market.py``. Its unit tests stub that query out, so two clauses had
no witness (lab receipt c10-1961-v1, mutants Y05 and Y06):

* ``ST_Equals(f.geom, b.geom)``: a field whose drawn geometry differs from its scored
  boundary is not a sample, because the boundary score no longer describes it;
* ``ORDER BY ... s.sowing_date DESC``: a field contributes its latest season, not its oldest,
  whatever the seasons' status (one field's latest season is closed and the other's active, so
  a sort on ``status`` ahead of ``sowing_date`` is caught in either direction);
* ``revision IS NOT NULL``: a field with no geometry-history revision is not a sample;
* each remaining filter has a field that fails only it: an inactive boundary, a season sown
  in the future, a ``planned`` season, a ``closed`` season with no end, and a season with
  two crops (review of #1963);
* ``confidence_score BETWEEN $3 AND 1``: both ends are inside. A boundary scored exactly at
  the review threshold or exactly 1 is a sample; one step below the threshold, or above 1,
  is not (lab receipt 1963-v2, mutant Y10: every field used to carry 0.9, so the bound
  could move without a failure). A step is 0.001, the column's own scale;
* ``review_status IN ('approved','unreviewed')``: an unreviewed boundary is a sample, a
  rejected one and one awaiting an edit are not (lab receipt 1963-v3, mutant Y16);
* the four coordinate bounds: a boundary a thousandth of a degree outside the longitude or
  the latitude range, on either side, is not a sample, and one with an edge exactly on the
  bound is (mutant Y17; hospital verdict on carrier C11 for the inclusive edge). Each such
  field matches its own boundary exactly, so only its bound decides.

The test runs the router's own query text, read from the source with ``ast``, never a copy,
with the router's own confidence threshold, read the same way from ``boundary_confidence.py``.
Everything happens in one transaction that is rolled back: rows are seeded by the owner,
then the query runs under ``SET LOCAL ROLE`` as the NOBYPASSRLS application role with the
tenant context ``tenant_connection`` sets. ``field_geometry_history`` is append-only, so a
rollback is the only clean way to leave nothing behind.

The query also filters the tenant itself (``f.tenant_id=$2``), a second line behind RLS. Under
the application role RLS alone hides the other tenant, so a second run as the owner, who
bypasses RLS, is what shows that filter at work (lab receipt 1963-v1, mutant Y07b).

Runs in "Live PG Proofs" (``SAHOOL_REQUIRE_LIVE_PG=1``: absent database = failure, not skip).
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import uuid
from datetime import date, timedelta
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.slow]

ROOT = Path(__file__).resolve().parents[1]
MARKET = ROOT / "services/sahool-platform/api/routers/market.py"
CONFIDENCE = ROOT / "services/sahool-platform/api/boundary_confidence.py"
_REQUIRE = os.environ.get("SAHOOL_REQUIRE_LIVE_PG") == "1"
_TENANT = "c0ffee00-0e02-4000-8000-00000000000a"
_OTHER = "c0ffee00-0e02-4000-8000-00000000000b"
_SQUARE = "POLYGON((44 15,44.01 15,44.01 15.01,44 15.01,44 15))"
_SHIFTED = "POLYGON((44.002 15,44.012 15,44.012 15.01,44.002 15.01,44.002 15))"
# field_boundaries.confidence_score is numeric(4,3): the smallest step it can store.
_STEP = 0.001


def _rect(west: str, south: str, east: str, north: str) -> str:
    return f"POLYGON(({west} {south},{east} {south},{east} {north},{west} {north},{west} {south}))"


# Small rectangles with one edge a thousandth of a degree past a bound of the query, and
# their twins with that edge exactly on the bound. Written as text so no float sum moves
# an edge off the bound.
_OUT_OF_RANGE = {
    "west-of-range": _rect("-180.001", "15", "-179.99", "15.01"),
    "east-of-range": _rect("179.99", "15", "180.001", "15.01"),
    "south-of-range": _rect("44", "-90.001", "44.01", "-89.99"),
    "north-of-range": _rect("44", "89.99", "44.01", "90.001"),
}
_ON_THE_BOUND = {
    "on-west-bound": _rect("-180", "15", "-179.99", "15.01"),
    "on-east-bound": _rect("179.99", "15", "180", "15.01"),
    "on-south-bound": _rect("44", "-90", "44.01", "-89.99"),
    "on-north-bound": _rect("44", "89.99", "44.01", "90"),
}


def _query() -> str:
    """The first argument of the one ``conn.fetch`` in the readiness endpoint."""
    tree = ast.parse(MARKET.read_text(encoding="utf-8"))
    endpoint = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "crop_classification_readiness_endpoint"
    )
    fetches = [
        node
        for node in ast.walk(endpoint)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "fetch"
    ]
    assert len(fetches) == 1, "the readiness endpoint must keep one sample query"
    first = fetches[0].args[0]
    assert isinstance(first, ast.Constant) and isinstance(first.value, str)
    return first.value


def _threshold() -> float:
    """``CONFIDENCE_REVIEW_THRESHOLD``, the third argument the router passes."""
    tree = ast.parse(CONFIDENCE.read_text(encoding="utf-8"))
    values = [
        node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(getattr(t, "id", None) == "CONFIDENCE_REVIEW_THRESHOLD" for t in node.targets)
        and isinstance(node.value, ast.Constant)
    ]
    assert len(values) == 1, "CONFIDENCE_REVIEW_THRESHOLD must be one module-level constant"
    return float(values[0])


def _dsn() -> dict:
    return {
        "host": os.environ.get("SAHOOL_TEST_PGHOST", "/var/run/postgresql"),
        "port": int(os.environ.get("SAHOOL_TEST_PGPORT", "5432")),
        "database": os.environ.get("SAHOOL_TEST_PGDATABASE", "sahool"),
        "user": os.environ.get("SAHOOL_TEST_PGOWNER", "sahool_user"),
        "password": os.environ.get("PGPASSWORD"),
    }


async def _seed_field(
    conn,
    tenant,
    field_id,
    zone,
    field_geom,
    boundary_geom,
    seasons,
    *,
    history=True,
    boundary_active=True,
    confidence=0.9,
    review_status="approved",
):
    await conn.execute(
        # fields.geom is derived from the GeoJSON column by trg_fields_sync_geom.
        "INSERT INTO fields (field_id, name, tenant_id, zone_key, geometry) "
        "VALUES ($1, $1, $2::uuid, $3, ST_AsGeoJSON(ST_GeomFromText($4, 4326))::jsonb)",
        field_id,
        tenant,
        zone,
        field_geom,
    )
    await conn.execute(
        "INSERT INTO field_boundaries (field_id, field_name, tenant_id, geom, active, "
        "review_status, confidence_score) "
        "VALUES ($1, $1, $2::uuid, ST_GeomFromText($3, 4326), $4, $6, "
        "$5::double precision)",
        field_id,
        tenant,
        boundary_geom,
        boundary_active,
        confidence,
        review_status,
    )
    # Inserting a field creates no history row; the query requires one.
    revisions = (
        None
        if not history
        else await conn.fetchval(
            "SELECT count(*) FROM field_geometry_history WHERE tenant_id=$1::uuid AND field_id=$2",
            tenant,
            field_id,
        )
    )
    if history and not revisions:
        await conn.execute(
            "INSERT INTO field_geometry_history (tenant_id, field_id, revision, geometry) "
            "VALUES ($1::uuid, $2, 1, $3::jsonb)",
            tenant,
            field_id,
            json.dumps({"type": "Polygon"}),
        )
    for season_id, sowing, end, status, crop in seasons:
        await conn.execute(
            "INSERT INTO seasons (season_id, tenant_id, field_id, crops, sowing_date, "
            "season_end, status) VALUES ($1, $2::uuid, $3, $4::jsonb, $5, $6, $7)",
            season_id,
            tenant,
            field_id,
            json.dumps(crop if isinstance(crop, list) else [crop]),
            sowing,
            end,
            status,
        )


async def _sample(app_role: str | None) -> list[dict]:
    """Seed, then run the query as ``app_role``, or as the RLS-bypassing owner if None."""
    import asyncpg

    tag = uuid.uuid4().hex[:8]
    zone = f"eo02-{tag}"
    conn = await asyncpg.connect(**_dsn(), timeout=10)
    try:
        tx = conn.transaction()
        await tx.start()
        try:
            # Two seasons: the latest must be the one sampled (Y06), even though it is
            # closed and the older one is still active.
            await _seed_field(
                conn,
                _TENANT,
                f"{tag}-latest",
                zone,
                _SQUARE,
                _SQUARE,
                [
                    (f"{tag}-s-old", date(2024, 3, 1), None, "active", "wheat"),
                    (f"{tag}-s-new", date(2025, 3, 1), date(2025, 8, 1), "closed", "barley"),
                ],
            )
            # Drawn geometry differs from the scored boundary: not a sample (Y05).
            await _seed_field(
                conn,
                _TENANT,
                f"{tag}-redrawn",
                zone,
                _SHIFTED,
                _SQUARE,
                [(f"{tag}-s-redrawn", date(2025, 3, 1), None, "active", "maize")],
            )
            # The opposite layout: the latest season is active, the older one closed.
            await _seed_field(
                conn,
                _TENANT,
                f"{tag}-latest-active",
                zone,
                _SQUARE,
                _SQUARE,
                [
                    (f"{tag}-s-old2", date(2024, 3, 1), date(2024, 8, 1), "closed", "wheat"),
                    (f"{tag}-s-new2", date(2025, 3, 1), None, "active", "oats"),
                ],
            )
            # Each of these fails exactly one filter of the query, so is not a sample.
            future = date.today() + timedelta(days=400)
            await _seed_field(
                conn,
                _TENANT,
                f"{tag}-inactive",
                zone,
                _SQUARE,
                _SQUARE,
                [(f"{tag}-s-inactive", date(2025, 3, 1), None, "active", "rice")],
                boundary_active=False,
            )
            for name, season in (
                ("future", (future, None, "active", "rye")),
                # An end date, so only ``status IN ('active','closed')`` drops it.
                ("planned", (date(2025, 3, 1), date(2025, 8, 1), "planned", "rye")),
                ("closed-open", (date(2025, 3, 1), None, "closed", "rye")),
                ("two-crops", (date(2025, 3, 1), None, "active", ["rye", "oats"])),
            ):
                await _seed_field(
                    conn,
                    _TENANT,
                    f"{tag}-{name}",
                    zone,
                    _SQUARE,
                    _SQUARE,
                    [(f"{tag}-s-{name}", *season)],
                )
            # The confidence bound, one field on each side of each end (Y10).
            for name, confidence in (
                ("below-threshold", _threshold() - _STEP),
                ("at-threshold", _threshold()),
                ("at-one", 1.0),
                ("above-one", 1.0 + _STEP),
            ):
                await _seed_field(
                    conn,
                    _TENANT,
                    f"{tag}-{name}",
                    zone,
                    _SQUARE,
                    _SQUARE,
                    [(f"{tag}-s-{name}", date(2025, 3, 1), None, "active", "teff")],
                    confidence=confidence,
                )
            # Review status: unreviewed is in, the two refusals are out (Y16).
            for status in ("unreviewed", "rejected", "needs_edit"):
                await _seed_field(
                    conn,
                    _TENANT,
                    f"{tag}-{status}",
                    zone,
                    _SQUARE,
                    _SQUARE,
                    [(f"{tag}-s-{status}", date(2025, 3, 1), None, "active", "flax")],
                    review_status=status,
                )
            # Just outside each coordinate bound and exactly on it, field and boundary alike
            # (Y17): the bound is inclusive and sits where the query says.
            for name, geom in (_OUT_OF_RANGE | _ON_THE_BOUND).items():
                await _seed_field(
                    conn,
                    _TENANT,
                    f"{tag}-{name}",
                    zone,
                    geom,
                    geom,
                    [(f"{tag}-s-{name}", date(2025, 3, 1), None, "active", "chia")],
                )
            # Matching geometry but no geometry-history revision: not a sample.
            await _seed_field(
                conn,
                _TENANT,
                f"{tag}-nohistory",
                zone,
                _SQUARE,
                _SQUARE,
                [(f"{tag}-s-nohistory", date(2025, 3, 1), None, "active", "millet")],
                history=False,
            )
            # Same zone, another tenant: never visible.
            await _seed_field(
                conn,
                _OTHER,
                f"{tag}-other",
                zone,
                _SQUARE,
                _SQUARE,
                [(f"{tag}-s-other", date(2025, 3, 1), None, "active", "sorghum")],
            )
            if app_role is not None:
                await conn.execute(f'SET LOCAL ROLE "{app_role}"')
            role = await conn.fetchrow(
                "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
            )
            assert role is not None
            bypasses = role["rolsuper"] or role["rolbypassrls"]
            assert bypasses is (app_role is None), dict(role)
            if app_role is None:
                # The other tenant's field is visible here, so only the query can drop it.
                visible = await conn.fetchval(
                    "SELECT count(*) FROM fields WHERE zone_key=$1 AND tenant_id=$2::uuid",
                    zone,
                    _OTHER,
                )
                assert visible == 1
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", _TENANT)
            rows = await conn.fetch(_query(), zone, _TENANT, _threshold())
            return [dict(row) | {"tag": tag} for row in rows]
        finally:
            await tx.rollback()
    finally:
        await conn.close()


def _db_reachable() -> bool:
    try:
        import asyncpg
    except ImportError:
        return False

    async def ping():
        conn = await asyncpg.connect(**_dsn(), timeout=5)
        await conn.close()

    try:
        asyncio.run(ping())
    except Exception:
        return False
    return True


def test_the_query_is_read_from_the_router():
    sql = _query()
    assert "ST_Equals(f.geom, b.geom)" in sql
    assert "s.sowing_date DESC" in sql
    assert "revision IS NOT NULL" in sql
    assert 0 < _threshold() <= 1


def test_sample_takes_the_latest_season_of_matching_fields_only():
    if not _db_reachable():
        if _REQUIRE:
            pytest.fail("SAHOOL_REQUIRE_LIVE_PG=1 but the database is unreachable")
        pytest.skip("no live Postgres (set SAHOOL_REQUIRE_LIVE_PG=1 to make this a failure)")
    _check_sample(asyncio.run(_sample(os.environ.get("SAHOOL_TEST_PGROLE", "sahool_app"))))


def test_the_query_filters_the_tenant_without_rls():
    if not _db_reachable():
        if _REQUIRE:
            pytest.fail("SAHOOL_REQUIRE_LIVE_PG=1 but the database is unreachable")
        pytest.skip("no live Postgres (set SAHOOL_REQUIRE_LIVE_PG=1 to make this a failure)")
    _check_sample(asyncio.run(_sample(None)))


def _check_sample(rows: list[dict]) -> None:
    tag = rows[0]["tag"] if rows else ""
    got = {row["field_id"]: (row["crop"], row["sowing_date"], row["season_end"]) for row in rows}
    assert got == {
        f"{tag}-latest": ("barley", date(2025, 3, 1), date(2025, 8, 1)),
        f"{tag}-latest-active": ("oats", date(2025, 3, 1), None),
        f"{tag}-at-threshold": ("teff", date(2025, 3, 1), None),
        f"{tag}-at-one": ("teff", date(2025, 3, 1), None),
        f"{tag}-unreviewed": ("flax", date(2025, 3, 1), None),
        **{f"{tag}-{name}": ("chia", date(2025, 3, 1), None) for name in _ON_THE_BOUND},
    }, rows
    assert all(row["revision"] is not None for row in rows)
