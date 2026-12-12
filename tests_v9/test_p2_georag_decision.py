"""P2 (bounded) GeoRAG + unified-decision integration.

Pins: spatial scoping of retrieved annotations by tenant / field / geometry, provenance
required, fail closed on missing evidence, no execution authority, additive decision block,
and a real HTTP round trip through the retrieval annotation contract. No PG surface exists
in this slice (annotations are not persisted), so no live-PG test is claimed.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

pytestmark = pytest.mark.unit

_PLATFORM = os.path.join(os.path.dirname(__file__), "..", "services/sahool-platform")
if _PLATFORM not in sys.path:
    sys.path.insert(0, _PLATFORM)

from api.unified_decision import unified_decision  # noqa: E402
from core.rag.production_qdrant import KnowledgeChunk, RetrievedAnnotation  # noqa: E402

from shared.knowledge.georag_evidence import (  # noqa: E402
    fetch_annotations,
    scope_annotations,
)

T = "tenant-a"
FIELD = {
    "type": "Polygon",
    "coordinates": [[[44.0, 15.0], [44.01, 15.0], [44.01, 15.01], [44.0, 15.01], [44.0, 15.0]]],
}
INSIDE = {
    "type": "Polygon",
    "coordinates": [
        [[44.002, 15.002], [44.004, 15.002], [44.004, 15.004], [44.002, 15.004], [44.002, 15.002]]
    ],
}
FAR = {
    "type": "Polygon",
    "coordinates": [[[45.0, 16.0], [45.01, 16.0], [45.01, 16.01], [45.0, 16.01], [45.0, 16.0]]],
}


def _ann(cid="c1", *, tenant=T, scope=None, source_class="tenant_document", **over):
    a = {
        "type": "rag_annotation",
        "verified": False,
        "decision_authority": "none",
        "chunk_id": cid,
        "document_id": "d1",
        "tenant_id": tenant,
        "source_class": source_class,
        "source_uri": "s3://x/d1",
        "source_revision": "r1",
        "content_digest": hashlib.sha256(b"t").hexdigest(),
        "text": "t",
        "spatial_scope": scope,
    }
    a.update(over)
    return a


def _scope(anns, geom=FIELD, field_id="f1", tenant=T):
    return scope_annotations(
        anns, tenant_id=tenant, field_id=field_id, field_geometry=geom, zone_id=None
    )


def test_intersecting_geometry_admitted():
    r = _scope([_ann(scope={"geometry": INSIDE})])
    assert r["status"] == "evidence_available"
    assert [a["chunk_id"] for a in r["annotations"]] == ["c1"]
    assert r["direct_execution_permitted"] is False and r["decision_authority"] == "none"


def test_disjoint_geometry_rejected_and_fails_closed():
    r = _scope([_ann(scope={"geometry": FAR})])
    assert r["annotations"] == [] and r["status"] == "evidence_required"
    assert "geometry_disjoint" in r["rejected"][0]["reason"]


def test_other_field_id_rejected():
    r = _scope([_ann(scope={"field_id": "f2"})])
    assert r["annotations"] == [] and r["rejected"][0]["reason"] == "field_scope_mismatch"


def test_field_id_match_admitted():
    assert _scope([_ann(scope={"field_id": "f1"})])["annotations"]


def test_cross_tenant_rejected():
    r = _scope([_ann(tenant="tenant-b", scope={"field_id": "f1"})])
    assert r["annotations"] == [] and r["rejected"][0]["reason"] == "tenant_scope_mismatch"


def test_tenant_doc_without_spatial_scope_rejected():
    r = _scope([_ann(scope=None)])
    assert r["annotations"] == [] and r["rejected"][0]["reason"] == "spatial_scope_missing"


def test_global_reference_admitted_as_non_spatial():
    r = _scope([_ann(tenant="__global__", source_class="official_reference", publisher="p")])
    assert r["annotations"][0]["spatial_match"] == "general_reference"


@pytest.mark.parametrize("missing", ["source_uri", "source_revision", "content_digest"])
def test_missing_provenance_rejected(missing):
    r = _scope([_ann(scope={"field_id": "f1"}, **{missing: ""})])
    assert r["annotations"] == [] and r["rejected"][0]["reason"] == "provenance_incomplete"


def test_authority_claims_rejected():
    for over in ({"decision_authority": "approve"}, {"verified": True}):
        r = _scope([_ann(scope={"field_id": "f1"}, **over)])
        assert (
            r["annotations"] == [] and r["rejected"][0]["reason"] == "annotation_claims_authority"
        )


@pytest.mark.parametrize(
    "geom",
    [
        None,
        {"type": "Point", "coordinates": [0, 0]},
        {"type": "Polygon", "coordinates": []},
        {"type": "Polygon", "coordinates": [[[0, 0], [1, 1], [0, 1], [1, 0], [0, 0]]]},
    ],
)
def test_invalid_field_geometry_fails_closed_for_geometry_scoped(geom):
    r = _scope([_ann(scope={"geometry": INSIDE})], geom=geom)
    assert r["annotations"] == [] and "field_geometry_invalid" in r["reason_codes"]


def test_no_annotations_is_evidence_required():
    r = _scope([])
    assert r["status"] == "evidence_required" and "no_annotations" in r["reason_codes"]


def test_nan_geometry_rejected():
    bad = {
        "type": "Polygon",
        "coordinates": [[[float("nan"), 0], [1, 0], [1, 1], [float("nan"), 0]]],
    }
    r = _scope([_ann(scope={"geometry": bad})])
    assert r["annotations"] == []


def test_digest_deterministic():
    a = _scope([_ann(scope={"geometry": INSIDE})])
    b = _scope([_ann(scope={"geometry": INSIDE})])
    assert a["evidence_digest"] == b["evidence_digest"]


# ── decision integration ──────────────────────────────────────────────────
def _twin():
    return {
        "crop": "wheat",
        "crop_known": True,
        "phenology": {},
        "water": {"needs_irrigation": False},
        "nutrient": {"target_uptake_kg_ha": 0.0},
    }


def _decide(**kw):
    return unified_decision(_twin(), {"days": []}, {"confidence": "low"}, **kw)


def test_decision_without_georag_fails_closed():
    d = _decide()
    g = d["georag_evidence"]
    assert g["status"] == "evidence_required" and "georag_not_supplied" in g["reason_codes"]
    assert d["decision_scope"]["georag_grounded"] is False
    assert d["decision_scope"]["direct_execution_permitted"] is False


def test_decision_with_georag_carries_scope_and_no_authority():
    ev = scope_annotations(
        [_ann(scope={"geometry": INSIDE})],
        tenant_id=T,
        field_id="f1",
        field_geometry=FIELD,
        zone_id="z1",
    )
    d = _decide(georag_evidence=ev, field_geometry=FIELD, zone_id="z1", tenant_id=T, field_id="f1")
    assert d["georag_evidence"]["status"] == "evidence_available"
    s = d["decision_scope"]
    assert s["georag_grounded"] is True and s["zone_id"] == "z1" and s["geometry_digest"]
    assert s["direct_execution_permitted"] is False


def test_forged_georag_envelope_is_not_trusted():
    forged = {"status": "evidence_available", "annotations": [_ann()], "evidence_digest": "x"}
    d = _decide(georag_evidence=forged)
    assert d["georag_evidence"]["status"] == "evidence_required"
    assert "georag_envelope_invalid" in d["georag_evidence"]["reason_codes"]


# ── real HTTP round trip with the real annotation contract ────────────────
def _real_annotation():
    chunk = KnowledgeChunk(
        chunk_id="k1",
        tenant_id=T,
        text="wheat salinity note",
        source_type="tenant_document",
        document_id="d9",
        chunk_index=0,
        total_chunks=1,
        metadata={
            "evidence_level": "document",
            "source_class": "tenant_document",
            "source_uri": "s3://b/d9",
            "source_revision": "r2",
            "spatial_scope": {"geometry": INSIDE},
        },
    )
    return RetrievedAnnotation(chunk, 0.5, 0.5, 0.1).as_annotation()


class _H(BaseHTTPRequestHandler):
    seen: dict = {}

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _H.seen = {"body": body, "path": self.path, "auth": self.headers.get("X-Tenant-ID")}
        if body.get("query") == "boom":
            self.send_response(503)
            self.end_headers()
            return
        annotation = _real_annotation()
        if body.get("query") == "tampered":
            annotation["text"] = "synthetic alteration after retrieval"
        payload = json.dumps({"annotations": [annotation]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):
        pass


@pytest.fixture()
def server():
    s = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_port}"
    s.shutdown()


def test_http_round_trip_into_decision(server):
    anns, err = fetch_annotations(
        server, tenant_id=T, field_id="f1", query="salinity", crop="wheat", timeout_s=3
    )
    assert err is None and _H.seen["path"] == "/v1/search"
    assert _H.seen["body"]["tenant_id"] == T and _H.seen["body"]["field_id"] == "f1"
    ev = scope_annotations(anns, tenant_id=T, field_id="f1", field_geometry=FIELD, zone_id=None)
    d = _decide(georag_evidence=ev, field_geometry=FIELD, tenant_id=T, field_id="f1")
    assert d["decision_scope"]["georag_grounded"] is True
    assert d["georag_evidence"]["annotations"][0]["chunk_id"] == "k1"


def test_http_failure_fails_closed(server):
    anns, err = fetch_annotations(server, tenant_id=T, field_id="f1", query="boom", timeout_s=3)
    assert anns == [] and err == "georag_retrieval_unavailable"
    ev = scope_annotations(
        anns, tenant_id=T, field_id="f1", field_geometry=FIELD, zone_id=None, retrieval_error=err
    )
    assert ev["status"] == "evidence_required" and err in ev["reason_codes"]


def test_unreachable_service_fails_closed():
    anns, err = fetch_annotations(
        "http://127.0.0.1:9", tenant_id=T, field_id="f1", query="q", timeout_s=1
    )
    assert anns == [] and err == "georag_retrieval_unavailable"


@pytest.mark.parametrize("difference", ["field", "geometry", "tenant", "zone", "missing_geometry"])
def test_spatial_evidence_is_bound_to_the_decision_context(difference):
    ev = _scope([_ann(scope={"geometry": INSIDE})])
    context = {"field_id": "f1", "tenant_id": T, "field_geometry": FIELD, "zone_id": None}
    overrides = {
        "field": {"field_id": "f2"},
        "geometry": {"field_geometry": FAR},
        "tenant": {"tenant_id": "tenant-b"},
        "zone": {"zone_id": "different"},
        "missing_geometry": {"field_geometry": None},
    }
    assert _decide(georag_evidence=ev, **context)["decision_scope"]["georag_grounded"]
    decision = _decide(georag_evidence=ev, **(context | overrides[difference]))
    assert not decision["decision_scope"]["georag_grounded"]
    assert not decision["georag_evidence"]["annotations"]


def test_general_reference_alone_does_not_ground_a_field_decision():
    ev = _scope([_ann(tenant="__global__", source_class="official_reference", publisher="p")])
    assert ev["annotations"][0]["spatial_match"] == "general_reference"
    assert ev["status"] == "evidence_required"


def test_touching_field_boundary_does_not_ground_the_neighbor():
    adjacent = {
        "type": "Polygon",
        "coordinates": [[[44.01, 15], [44.02, 15], [44.02, 15.01], [44.01, 15.01], [44.01, 15]]],
    }
    assert _scope([_ann(scope={"geometry": adjacent})])["status"] == "evidence_required"


@pytest.mark.parametrize(
    "scope_zone,decision_zone,admitted",
    [
        ("z1", "z2", False),
        ("z1", None, False),
        ("z1", "z1", True),
        ("", "z1", False),
        ([], "z1", False),
        (None, "z1", True),
    ],
)
@pytest.mark.parametrize("scope_key", ["field_id", "geometry"])
def test_zone_scope(scope_zone, decision_zone, admitted, scope_key):
    scope = {scope_key: "f1" if scope_key == "field_id" else INSIDE, "zone_id": scope_zone}
    result = scope_annotations(
        [_ann(scope=scope)], tenant_id=T, field_id="f1", field_geometry=FIELD, zone_id=decision_zone
    )
    assert bool(result["annotations"]) is admitted
    assert result["status"] == ("evidence_available" if admitted else "evidence_required")
    if not admitted:
        assert result["rejected"][0]["reason"] == "zone_scope_mismatch"
    assert result["direct_execution_permitted"] is False


def test_geometry_only_retrieval_reaches_decision(monkeypatch):
    from core.rag.production_qdrant import matches_scope_filters

    from shared.knowledge import georag_evidence as geo

    chunk = KnowledgeChunk(
        chunk_id="geometry-only",
        tenant_id=T,
        text="wheat salinity note",
        source_type="tenant_document",
        document_id="d9",
        chunk_index=0,
        total_chunks=1,
        metadata={
            "evidence_level": "document",
            "source_class": "tenant_document",
            "source_uri": "s3://b/d9",
            "source_revision": "r2",
            "spatial_scope": {"geometry": INSIDE},
        },
    )
    annotation = RetrievedAnnotation(chunk, 0.5, 0.5, 0.1).as_annotation()
    calls = []

    def retrieve(**kwargs):
        calls.append((kwargs["tenant_id"], kwargs["field_id"], kwargs["headers"]))
        filters = {"field_id": kwargs["field_id"]}
        return ([annotation] if matches_scope_filters(chunk, filters) else []), None

    monkeypatch.setattr(geo, "fetch_annotations", retrieve)
    evidence = geo.fetch_scoped_annotations(
        tenant_id=T,
        field_id="f1",
        field_geometry=FIELD,
        query="salinity",
        headers={"token": "test"},
    )
    assert calls == [(T, "f1", {"token": "test"}), (T, None, {"token": "test"})]
    assert evidence["status"] == "evidence_available"
    assert evidence["annotations"][0]["chunk_id"] == "geometry-only"
    decision = _decide(georag_evidence=evidence, field_geometry=FIELD, tenant_id=T, field_id="f1")
    assert decision["decision_scope"]["georag_grounded"] is True
    assert decision["decision_scope"]["direct_execution_permitted"] is False


@pytest.mark.parametrize(
    "annotation",
    [
        _ann(field_id="f2", scope={"geometry": INSIDE}),
        _ann(field_id=None, tenant="tenant-b", scope={"geometry": INSIDE}),
        _ann(field_id=None, scope={"geometry": FAR}),
        _ann(field_id=None, scope={"geometry": INSIDE, "field_id": "f2"}),
        _ann(scope={"geometry": INSIDE}),  # legacy producer: indexed identity unknown
        _ann(field_id=None, scope={"field_id": "f1"}),  # not geometry-only
    ],
)
def test_geometry_fallback_rejects_unbound_candidates(monkeypatch, annotation):
    from shared.knowledge import georag_evidence as geo

    monkeypatch.setattr(
        geo,
        "fetch_annotations",
        lambda **kwargs: ([annotation] if kwargs["field_id"] is None else [], None),
    )
    evidence = geo.fetch_scoped_annotations(
        tenant_id=T, field_id="f1", field_geometry=FIELD, query="salinity"
    )
    assert evidence["status"] == "evidence_required"
    assert evidence["annotations"] == []
    assert evidence["direct_execution_permitted"] is False


@pytest.mark.parametrize("error", [None, "georag_retrieval_unavailable"])
def test_geometry_fallback_not_called_for_grounded_or_failed_exact_search(monkeypatch, error):
    from shared.knowledge import georag_evidence as geo

    calls = []

    def retrieve(**kwargs):
        calls.append(kwargs["field_id"])
        return ([] if error else [_ann(scope={"field_id": "f1"})]), error

    monkeypatch.setattr(geo, "fetch_annotations", retrieve)
    evidence = geo.fetch_scoped_annotations(
        tenant_id=T, field_id="f1", field_geometry=FIELD, query="salinity"
    )
    assert calls == ["f1"]
    assert evidence["status"] == ("evidence_required" if error else "evidence_available")


def test_indexed_field_cannot_be_overridden_by_geometry_scope():
    evidence = _scope([_ann(field_id="f2", scope={"geometry": INSIDE})])
    assert evidence["status"] == "evidence_required"
    assert evidence["rejected"][0]["reason"] == "field_scope_mismatch"


def test_a_global_chunk_returned_by_both_searches_is_scoped_once(monkeypatch):
    """Global references pass the exact field filter, so the fallback can return them again."""
    from core.rag.production_qdrant import matches_scope_filters

    from shared.knowledge import georag_evidence as geo

    def chunk(cid, tenant, geometry, source_class, **provenance):
        return KnowledgeChunk(
            chunk_id=cid,
            tenant_id=tenant,
            text="salinity reference",
            source_type=source_class,
            document_id=f"doc-{cid}",
            chunk_index=0,
            total_chunks=1,
            metadata={
                "evidence_level": "document",
                "source_class": source_class,
                "source_uri": f"s3://b/{cid}",
                "source_revision": "r1",
                "field_id": None,
                "spatial_scope": {"geometry": geometry},
                **provenance,
            },
        )

    corpus = [
        chunk(
            "global-far",
            "__global__",
            FAR,
            "external_reference",
            publisher="FAO",
            license="CC-BY-4.0",
        ),
        chunk("local", T, INSIDE, "tenant_document"),
    ]

    def retrieve(**kwargs):
        filters = {"field_id": kwargs["field_id"]}
        hits = [c for c in corpus if matches_scope_filters(c, filters)]
        return [RetrievedAnnotation(c, 0.5, 0.5, 0.1).as_annotation() for c in hits], None

    monkeypatch.setattr(geo, "fetch_annotations", retrieve)
    evidence = geo.fetch_scoped_annotations(
        tenant_id=T, field_id="f1", field_geometry=FIELD, query="salinity"
    )
    assert evidence["status"] == "evidence_available"
    assert [a["chunk_id"] for a in evidence["annotations"]] == ["local"]
    # The global chunk came back from both searches but is one piece of evidence.
    assert evidence["rejected"] == [{"chunk_id": "global-far", "reason": "geometry_disjoint"}]


@pytest.mark.parametrize("empty_field", ["", [], None])
def test_a_global_chunk_with_an_empty_field_id_stays_a_general_reference(empty_field):
    """Global references may store the absent field dimension as "" or []; that is no field."""
    chunk = KnowledgeChunk(
        chunk_id="global-ref",
        tenant_id="__global__",
        text="general salinity guidance",
        source_type="external_reference",
        document_id="fao-1",
        chunk_index=0,
        total_chunks=1,
        metadata={
            "evidence_level": "document",
            "source_class": "external_reference",
            "source_uri": "https://example.org/fao-1",
            "source_revision": "r1",
            "publisher": "FAO",
            "license": "CC-BY-4.0",
            "field_id": empty_field,
        },
    )
    annotation = RetrievedAnnotation(chunk, 0.5, 0.5, 0.1).as_annotation()
    assert annotation["field_id"] is None
    assert annotation["spatial_scope"] is None
    evidence = _scope([annotation])
    assert evidence["rejected"] == []
    assert [a["spatial_match"] for a in evidence["annotations"]] == ["general_reference"]


@pytest.mark.parametrize("identity", [None, "", "  ", [], {}])
@pytest.mark.parametrize("key", ["chunk_id", "document_id"])
def test_source_identity_required_before_grounding(key, identity):
    ann = _ann(scope={"geometry": INSIDE}, **{key: identity})
    evidence = _scope([ann])
    decision = _decide(georag_evidence=evidence, field_geometry=FIELD, tenant_id=T, field_id="f1")
    assert decision["decision_scope"]["georag_grounded"] is False
    assert evidence["rejected"][0]["reason"] == "annotation_identity_invalid"
    assert decision["decision_scope"]["direct_execution_permitted"] is False


def test_http_changed_text_cannot_ground_decision(server):
    anns, err = fetch_annotations(server, tenant_id=T, field_id="f1", query="tampered")
    assert err is None and _H.seen["body"]["query"] == "tampered"
    evidence = _scope(anns)
    decision = _decide(georag_evidence=evidence, field_geometry=FIELD, tenant_id=T, field_id="f1")
    assert not decision["decision_scope"]["georag_grounded"]
    assert evidence["rejected"] == [
        {"chunk_id": "k1", "reason": "annotation_content_digest_mismatch"}
    ]


def test_malformed_exact_identity_does_not_abort_valid_geometry_fallback(monkeypatch):
    from shared.knowledge import georag_evidence as geo

    malformed = _ann(chunk_id=["unhashable"], scope={"geometry": FAR})
    valid = _real_annotation()

    def retrieve(**kwargs):
        return ([malformed] if kwargs["field_id"] is not None else [valid]), None

    monkeypatch.setattr(geo, "fetch_annotations", retrieve)
    evidence = geo.fetch_scoped_annotations(
        tenant_id=T, field_id="f1", field_geometry=FIELD, query="salinity"
    )
    assert evidence["rejected"] == [{"chunk_id": None, "reason": "annotation_identity_invalid"}]
    assert [a["chunk_id"] for a in evidence["annotations"]] == ["k1"]
    assert evidence["status"] == "evidence_available"


@pytest.mark.parametrize("text", [None, "", "  ", [], {}, "\ud800"])
def test_invalid_annotation_content_is_not_grounding_evidence(text):
    ann = _ann(scope={"geometry": INSIDE}, text=text)
    evidence = _scope([ann])
    assert evidence["status"] == "evidence_required"
    assert evidence["rejected"][0]["reason"] == "annotation_content_invalid"


@pytest.mark.parametrize(
    "corruption", ["empty", "foreign", "content", "global", "status", "annotation_only"]
)
def test_rehashed_envelope_does_not_make_invalid_annotations_grounded(corruption):
    ev = _scope([_ann(scope={"geometry": INSIDE})])
    if corruption == "empty":
        ev["annotations"] = []
    elif corruption == "foreign":
        ev["annotations"][0]["tenant_id"] = "tenant-b"
    elif corruption == "content":
        ev["annotations"][0]["text"] = "changed content"
    elif corruption == "global":
        ev["annotations"][0].update(tenant_id="__global__", spatial_scope=None)
    elif corruption == "status":
        del ev["status"]
    elif corruption == "annotation_only":
        ev["annotation_only"] = False
    body = {key: value for key, value in ev.items() if key != "evidence_digest"}
    ev["evidence_digest"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()
    result = _decide(georag_evidence=ev, field_geometry=FIELD, tenant_id=T, field_id="f1")
    assert result["decision_scope"]["georag_grounded"] is False
    assert result["georag_evidence"]["annotations"] == []
    assert result["decision_scope"]["direct_execution_permitted"] is False


def test_decision_keeps_valid_spatial_evidence_required_on_retrieval_error():
    ev = scope_annotations(
        [_ann(scope={"geometry": INSIDE})],
        tenant_id=T,
        field_id="f1",
        field_geometry=FIELD,
        retrieval_error="georag_retrieval_unavailable",
    )
    result = _decide(georag_evidence=ev, field_geometry=FIELD, tenant_id=T, field_id="f1")
    assert result["decision_scope"]["georag_grounded"] is False
    assert result["georag_evidence"] == ev
