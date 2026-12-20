"""Reproducible, entirely synthetic, no project or infrastructure access."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, localcontext

import pytest

from shared.farmland_water import (
    Reading,
    Scope,
    review_calibration,
    review_resource,
    review_steady_balance,
)

pytestmark = pytest.mark.unit

SITE = Scope("tenant", "field", "network")
AT = datetime(2026, 1, 1, tzinfo=UTC)
FLOW = "flow_m3_h"
HEAD = "groundwater_head_m"
EC = "salinity_ds_m"
PRESSURE = "pressure_kpa"


def reading(key, value="10", uncertainty="1", *, channel=None, q=FLOW, days=0):
    end = AT - timedelta(days=days)
    return Reading(
        SITE,
        channel or key,
        q,
        end - timedelta(hours=1),
        end,
        "meter-v1",
        key,
        "measured",
        value,
        uncertainty,
    )


def triple(quantity, key, observed, prior, candidate, days=0):
    obs = reading(key, observed, q=quantity, channel=quantity, days=days)
    return [
        obs,
        *(
            replace(
                obs,
                evidence=key + revision,
                revision=revision,
                value=prediction,
                quality="modeled",
                uncertainty=None,
            )
            for revision, prediction in [("v1", prior), ("v2", candidate)]
        ),
    ]


def pairs():
    return triple(FLOW, "f", "10", "4", "10") + triple(PRESSURE, "p", "100", "103", "102")


def fit(rows):
    return review_calibration(SITE, rows, as_of=AT, before="v1", after="v2")


def flow(rows):
    return review_steady_balance(SITE, rows, as_of=AT, inlet="in", outlets=["a", "b"])


def network():
    return [reading("in", "20"), reading("a", "4"), reading("b", "6")]


def history():
    return [
        reading(str(i), str(h), channel="well", q=HEAD, days=365 * (2 - i))
        for i, h in enumerate([8, 3, -2])
    ]


def trend(rows):
    return review_resource(SITE, rows, as_of=AT, min_span_days=730, max_gap_days=365)


def test_separate_errors_and_conservative_support():
    r = fit(pairs())
    assert r["status"] == "compared"
    assert r["policy"] == dict(before="v1", after="v2")
    m = r["metrics"]
    assert m[FLOW]["before"] == dict(mae="6.000000", lower="5.000000", upper="7.000000")
    assert m[FLOW]["after"] == dict(mae="0.000000", lower="0.000000", upper="1.000000")
    assert m[FLOW]["improvement_supported"]
    assert m[PRESSURE]["before"]["mae"] == "3.000000"
    assert m[PRESSURE]["after"]["mae"] == "2.000000"
    assert not m[PRESSURE]["improvement_supported"]


def test_outward_rounding_multiple_pairs():
    r = fit(pairs() + triple(FLOW, "x", "10", "5", "10", 1) + triple(FLOW, "y", "10", "5", "10", 2))
    assert r["metrics"][FLOW]["before"] == dict(mae="5.333333", lower="4.333333", upper="6.333334")


@pytest.mark.parametrize("i", range(6))
def test_no_complete_case_bias(i):
    rows = pairs()
    rows.pop(i)
    assert fit(rows)["status"] == "insufficient_evidence"


@pytest.mark.parametrize(
    "bad", [dict(channel="other"), dict(start=AT - timedelta(minutes=1)), dict(value=None)]
)
def test_mismatched_comparisons(bad):
    rows = pairs()
    rows[2] = replace(rows[2], **bad)
    assert "metrics" not in fit(rows)


@pytest.mark.parametrize("bad", [dict(revision="wrong"), dict(uncertainty="1")])
def test_no_uncertain_or_undeclared_model(bad):
    rows = pairs()
    rows[1] = replace(rows[1], **bad)
    with pytest.raises(ValueError):
        fit(rows)


def test_no_duplicate_or_unversioned_calibration():
    rows = pairs()
    with pytest.raises(ValueError):
        fit(rows + [replace(rows[0], evidence="other")])
    with pytest.raises(ValueError):
        review_calibration(SITE, rows, as_of=AT, before="same", after="same")


def test_no_method_changes_or_overlapping_repeats():
    more = triple(FLOW, "x", "10", "4", "10", 1)
    more[0] = replace(more[0], revision="meter-v2")
    assert "metrics" not in fit(pairs() + more)
    overlap = [
        replace(r, start=r.start - timedelta(minutes=1)) for r in triple(FLOW, "x", "10", "4", "10")
    ]
    assert "metrics" not in fit(pairs() + overlap)


@pytest.mark.parametrize(
    "inlet,status,low,high",
    [
        ("20", "possible_loss", 7, 13),
        ("13", "indeterminate", 0, 6),
        ("7", "indeterminate", -6, 0),
        ("6", "inconsistent_balance", -7, -1),
    ],
)
def test_flow_residual_is_not_a_confirmed_leak(inlet, status, low, high):
    r = flow([reading("in", inlet), *network()[1:]])
    assert r["status"] == status
    assert (Decimal(r["lower_m3_h"]), Decimal(r["upper_m3_h"])) == (low, high)


def test_flow_missing_meter_or_offset_is_not_loss():
    assert flow(network()[:2])["status"] == "insufficient_evidence"
    assert flow([reading("in", days=1), *network()[1:]])["status"] == "insufficient_evidence"
    assert "lower_m3_h" not in flow(
        [replace(network()[0], value=None, quality="missing"), *network()[1:]]
    )


def test_ambiguous_network():
    for outlets in ([], ["in"], ["a", "a"]):
        with pytest.raises(ValueError):
            review_steady_balance(SITE, network(), as_of=AT, inlet="in", outlets=outlets)
    with pytest.raises(ValueError):
        flow(network() + [reading("new")])
    with pytest.raises(ValueError):
        flow(network() + [reading("new", channel="a")])


def test_head_and_salinity_have_opposite_adverse_signs():
    r = trend(history())
    assert r["status"] == "observed_deterioration"
    assert r["forecast"] is None
    assert (Decimal(r["change_lower"]), Decimal(r["change_upper"])) == (-12, -8)
    salinity = [
        replace(x, quantity=EC, value=v) for x, v in zip(history(), ["1", "4", "7"], strict=True)
    ]
    assert trend(salinity)["status"] == "observed_deterioration"
    assert trend([replace(x, quantity=HEAD) for x in salinity])["status"] == "observed_improvement"


@pytest.mark.parametrize("value", ["8", "6", "0", "12"])
def test_endpoint_change_alone_does_not_establish_a_trend(value):
    rows = history()
    rows[1] = replace(rows[1], value=value)
    assert trend(rows)["status"] == "indeterminate"


@pytest.mark.parametrize(
    "bad",
    [
        dict(channel="second"),
        dict(revision="datum-v2"),
        dict(quantity=EC),
        dict(start=AT - timedelta(days=365, hours=2)),
    ],
)
def test_datum_depth_channel_or_duration_conflict(bad):
    rows = history()
    rows[1] = replace(rows[1], **bad)
    assert trend(rows)["status"] == "insufficient_evidence"


@pytest.mark.parametrize("span,gap,age", [(731, 365, 0), (730, 364, 0), (730, 365, 366)])
def test_no_short_gapped_or_stale_projection(span, gap, age):
    r = review_resource(
        SITE, history(), as_of=AT + timedelta(days=age), min_span_days=span, max_gap_days=gap
    )
    assert r["status"] == "insufficient_evidence" and "change_lower" not in r


@pytest.mark.parametrize("bad", [-1, 0, 1.5, True, None])
def test_invalid_coverage_policy(bad):
    with pytest.raises(ValueError):
        review_resource(SITE, [], as_of=AT, min_span_days=bad, max_gap_days=365)


@pytest.mark.parametrize("call,factory", [(fit, pairs), (flow, network), (trend, history)])
def test_identity_provenance_and_replay(call, factory):
    rows = factory()
    expected = call(rows)
    assert not expected["production_accepted"] and not expected["direct_execution_permitted"]
    assert call(rows[::-1]) == expected
    zone = timezone(timedelta(hours=3))
    assert (
        call([replace(r, start=r.start.astimezone(zone), end=r.end.astimezone(zone)) for r in rows])
        == expected
    )
    assert (
        call([replace(rows[0], evidence="changed"), *rows[1:]])["input_digest"]
        != expected["input_digest"]
    )
    with pytest.raises(ValueError):
        call(rows + [rows[0]])
    with pytest.raises(ValueError):
        call([replace(rows[0], end=AT + timedelta(seconds=1)), *rows[1:]])
    for field in ("tenant", "field", "resource"):
        with pytest.raises(ValueError):
            call([replace(rows[0], scope=replace(SITE, **{field: "other"})), *rows[1:]])
    for bad in (dict(quality="synthetic"), dict(quality="suspect"), dict(uncertainty=None)):
        assert call([replace(rows[0], **bad), *rows[1:]])["status"] == "insufficient_evidence"


@pytest.mark.parametrize(
    "bad",
    [
        dict(value="NaN"),
        dict(value="Infinity"),
        dict(value="1e3"),
        dict(value="1.0000001"),
        dict(value="1000000000000"),
        dict(value=-1),
        dict(value=True),
        dict(value="-1"),
        dict(uncertainty="-0.1"),
        dict(quality="missing"),
        dict(quality="other"),
        dict(start=AT),
        dict(end=AT.replace(tzinfo=None)),
        dict(revision=""),
        dict(evidence=" "),
        dict(quantity="lps"),
    ],
)
def test_unbounded_or_ambiguous_values_rejected(bad):
    with pytest.raises(ValueError):
        replace(reading("m"), **bad)


def test_caller_precision_cannot_erase_residual():
    rows = [
        reading("in", "999999999999.000001", "0"),
        reading("a", "999999999998", "0"),
        reading("b", "1", "0"),
    ]
    with localcontext() as ctx:
        ctx.prec = 3
        assert flow(rows)["lower_m3_h"] == "0.000001"


def test_receipt_binds_coverage_and_no_extrapolation():
    rows = history()
    result = review_resource(
        SITE, rows, as_of=AT + timedelta(days=1), min_span_days=730, max_gap_days=365
    )
    switched = review_resource(
        SITE, rows, as_of=AT + timedelta(days=1), min_span_days=720, max_gap_days=365
    )
    assert result["input_digest"] != switched["input_digest"]
    assert result["last_end"] == result["window_end"] == AT.isoformat()
    assert result["last_end"] != result["as_of"]
    assert result["forecast"] is None


def test_repeated_resource_windows_are_not_independent_points():
    rows = history()
    assert (
        trend(rows + [replace(rows[1], evidence="repeated")])["status"] == "insufficient_evidence"
    )


def test_unit_mix_and_negative_head():
    assert history()[-1].interval() == (Decimal(-3), Decimal(-1))
    with pytest.raises(ValueError):
        trend(network())
    with pytest.raises(ValueError):
        flow([replace(network()[0], quantity=PRESSURE), *network()[1:]])
    with pytest.raises(ValueError):
        fit(history())


def test_calibration_under_large_measured_uncertainty():
    rows = pairs()
    rows[0] = replace(rows[0], uncertainty="20")
    result = fit(rows)["metrics"][FLOW]
    assert result["before"]["lower"] == "0.000000"
    assert result["before"]["upper"] == "26.000000"
    assert not result["improvement_supported"]


def test_excessive_or_ambiguous_evidence_is_not_a_comparison():
    with pytest.raises(ValueError, match="bounded evidence"):
        trend(history() * 3334)
    with pytest.raises(ValueError, match="bounded evidence"):
        flow(iter(network()))
    with pytest.raises(ValueError, match="outside UTC range"):
        replace(reading("m"), start=datetime.min.replace(tzinfo=timezone(timedelta(hours=3))))
