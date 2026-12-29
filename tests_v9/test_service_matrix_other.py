"""The local matrix must distinguish refusals, unavailable dependencies and dispatch."""

from __future__ import annotations

from collections import Counter

import pytest

from scripts.staging import service_matrix_other as matrix

pytestmark = pytest.mark.unit


def test_preserve_duplicate_declarations_and_application_boundaries():
    rows = matrix.inventory()

    def key(row):
        return tuple(row[k] for k in ("service", "method", "path", "file", "line"))

    grouped = [r for group in matrix.grouped(rows).values() for r in group]
    assert Counter(map(key, rows)) == Counter(map(key, grouped))
    assert len(set(map(key, rows))) == len(rows)
    assert not ({r["service"] for r in rows} & matrix.EXCLUDED)
    for service in ("realtime-session", "mcp_servers"):
        assert len({matrix.application(r) for r in rows if r["service"] == service}) > 1


@pytest.mark.parametrize(
    "status,handler,expected",
    [
        (200, True, "success"),
        (401, False, "denied"),
        (403, True, "denied"),
        (422, True, "validation"),
        (424, True, "dependency"),
        (503, True, "dependency"),
        (404, True, "contract"),
        (404, False, "error"),
        (500, True, "error"),
    ],
)
def test_disposition(status, handler, expected):
    assert matrix.classify(status, handler, True) == expected


def test_incomplete_context_keeps_plan_and_refuses_action():
    sample = {"evidence_sufficient": False, "recommendation": None, "plan": {"best": "wheat"}}
    assert matrix.verified_shape("/v1/recommend", sample)
    for changes in [{"recommendation": "wheat"}, {"plan": {}}, {"evidence_sufficient": True}]:
        assert not matrix.verified_shape("/v1/recommend", sample | changes)


def test_no_production_socket_or_network_db(tmp_path):
    from argparse import Namespace

    with pytest.raises(ValueError, match="private test socket"):
        matrix.worker([], Namespace(pg_socket=tmp_path / "db", pg_port=5432, deps=None))


def test_immutable_identity_http_boundary(tmp_path, monkeypatch):
    fastapi = pytest.importorskip("fastapi")
    import json

    from shared.runtime_identity import BuildIdentityError, http_build_identity, load_build_identity

    path = tmp_path / "fixture.json"
    stamp = {"service": "matrix", "git_sha": "a" * 40, "build_id": "fixture-2026"}
    path.write_text(json.dumps(stamp), encoding="utf-8")
    assert http_build_identity("matrix", metadata_path=path) == load_build_identity("matrix", path)
    monkeypatch.setenv("GIT_SHA", "b" * 40)
    with pytest.raises(BuildIdentityError):
        load_build_identity("other", path)
    with pytest.raises(fastapi.HTTPException) as exc:
        http_build_identity("other", metadata_path=path)
    assert exc.value.status_code == 503
    assert exc.value.headers == {"Cache-Control": "no-store"}
    assert exc.value.detail == "immutable_build_identity_unavailable"
