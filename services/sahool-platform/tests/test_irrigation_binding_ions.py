"""Synthetic source sample-to-blend contract checks; no invented observations."""
import asyncio
import math
from datetime import datetime, timezone
from decimal import Decimal
import pytest

from api.irrigation_source_binding import resolve_active_bindings, summarize_blend_water_quality

NOW = datetime(2026, 12, 19, tzinfo=timezone.utc)

class Samples:
    def __init__(self, rows):
        self.rows = rows
    async def fetch(self, sql, *args):
        return self.rows

def row(source, ratio, ec, na, ca, mg, quality="certified"):
    return dict(water_source_id=source, priority=1, mixing_ratio=Decimal(ratio),
                maximum_allowed_ec_ds_m=Decimal("3"), ec_ds_m=Decimal(ec),
                sodium_meq_l=na, calcium_meq_l=ca, magnesium_meq_l=mg,
                sampled_at=NOW, quality=quality, non_decision_grade_sample_present=False)

def resolve(rows):
    return asyncio.run(resolve_active_bindings(Samples(rows), "synthetic-field", now=NOW))

def test_complete_sample_ions_reach_blend():
    bindings = resolve([row("A","0.5","1",Decimal("2"),Decimal("1"),Decimal("1")),
                        row("B","0.5","3",Decimal("8"),Decimal("2"),Decimal("1"))])
    assert bindings[0]["water_quality"]["sodium_meq_l"] == 2
    r = summarize_blend_water_quality(bindings)
    assert r["ec_ds_m"]["value"] == pytest.approx(2)
    assert r["sar"]["value"] == pytest.approx(5 / math.sqrt(1.25), abs=.01)
    assert r["gate_effect"] == "advisory_worst_source_gate_unchanged"

@pytest.mark.parametrize("bad",[None,Decimal("NaN"),Decimal("Infinity"),
                                Decimal("-1"),Decimal("1e1000")])
def test_unusable_ion_remains_unknown(bad):
    q = resolve([row("A","1","1",Decimal("2"),Decimal("1"),bad)])
    assert q[0]["water_quality"]["magnesium_meq_l"] is None
    r = summarize_blend_water_quality(q)
    assert r["sar"]["value"] is None and r["ec_ds_m"]["value"] == 1

def test_zero_ion_observation_is_not_missing():
    q = resolve([row("A","1","1",Decimal("0"),Decimal("1"),Decimal("1"))])
    assert summarize_blend_water_quality(q)["sar"]["value"] == 0

def test_no_decision_grade_row_has_no_sample():
    q = resolve([row("A","1","1",Decimal("2"),Decimal("1"),Decimal("1"),quality=None)])
    assert q[0]["water_quality"] is None
