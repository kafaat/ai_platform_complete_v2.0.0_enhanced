"""Portable hydraulic review of explicit, co-located evidence.

Values and absolute error bounds are decimal strings in the quantity's named unit.
The caller supplies authoritative identities and coverage policy. Digests bind
inputs for replay and do not authenticate a meter, model, or operator.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Context, Decimal, localcontext

_FLOW = "flow_m3_h"
_PRESSURE = "pressure_kpa"
_HEAD = "groundwater_head_m"
_EC = "salinity_ds_m"
_QUANTUM = Decimal("0.000001")


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}", value):
        raise ValueError("invalid scope, revision or evidence identifier")
    return value


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("aware time required")
    try:
        return value.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("time outside UTC range") from exc


def _number(value: str) -> Decimal:
    if not isinstance(value, str) or not re.fullmatch(
        r"-?(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,6})?", value
    ):
        raise ValueError("finite fixed-point value required")
    return Decimal(value)


@dataclass(frozen=True)
class Scope:
    tenant: str
    field: str
    resource: str

    def __post_init__(self):
        for value in (self.tenant, self.field, self.resource):
            _identifier(value)


@dataclass(frozen=True)
class Reading:
    """One interval mean. A model version identifies modeled records.

    Measured revisions identify a fixed measurement method and reference datum.
    A missing or unsuitable record must never enter the calculation as zero.
    """

    scope: Scope
    channel: str
    quantity: str
    start: datetime
    end: datetime
    revision: str
    evidence: str
    quality: str
    value: str | None
    uncertainty: str | None

    def __post_init__(self):
        if not isinstance(self.scope, Scope):
            raise ValueError("scope required")
        for value in (self.channel, self.revision, self.evidence):
            _identifier(value)
        if self.quantity not in (_FLOW, _PRESSURE, _HEAD, _EC):
            raise ValueError("unsupported quantity")
        if _utc(self.end) <= _utc(self.start):
            raise ValueError("empty window")
        if self.quality not in ("measured", "modeled", "suspect", "missing", "synthetic"):
            raise ValueError("unknown quality")
        if self.value is not None and _number(self.value) < 0 and self.quantity != _HEAD:
            raise ValueError("negative physical value")
        if self.uncertainty is not None and _number(self.uncertainty) < 0:
            raise ValueError("negative uncertainty")
        if self.quality == "missing" and self.value is not None:
            raise ValueError("missing reading has a value")

    @property
    def eligible(self):
        return (
            self.quality == "measured" and self.value is not None and self.uncertainty is not None
        )

    def interval(self):
        if not self.eligible:
            raise ValueError("unqualified evidence")
        with localcontext(Context(prec=50)):
            x, u = Decimal(self.value), Decimal(self.uncertainty)
            return (x - u if self.quantity == _HEAD else max(Decimal(0), x - u)), x + u

    @property
    def window(self):
        return _utc(self.start), _utc(self.end)


def _snapshot(rows):
    if not isinstance(rows, (list, tuple)) or len(rows) > 10000:
        raise ValueError("bounded evidence sequence required")
    return tuple(rows)


def _receipt(kind, scope, as_of, rows, policy):
    if not isinstance(scope, Scope):
        raise ValueError("scope required")
    cutoff = _utc(as_of)
    seen = set()
    for row in rows:
        if not isinstance(row, Reading) or row.scope != scope:
            raise ValueError("evidence outside scope")
        if row.window[1] > cutoff or row.evidence in seen:
            raise ValueError("future or duplicate evidence")
        seen.add(row.evidence)
    payload = dict(
        schema=f"water.{kind}.v1",
        scope=asdict(scope),
        as_of=cutoff.isoformat(),
        policy=policy,
        rows=[asdict(r) for r in sorted(rows, key=lambda a: a.evidence)],
    )
    data = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=lambda t: _utc(t).isoformat()
    )
    return dict(
        schema=payload["schema"],
        policy=policy,
        as_of=payload["as_of"],
        input_digest=hashlib.sha256(data.encode()).hexdigest(),
        records=len(rows),
        window_start=min(r.window[0] for r in rows).isoformat() if rows else None,
        window_end=max(r.window[1] for r in rows).isoformat() if rows else None,
        status="insufficient_evidence",
        production_accepted=False,
        direct_execution_permitted=False,
    )


def _mean(values, rounding):
    return str((sum(values) / len(values)).quantize(_QUANTUM, rounding=rounding))


def review_calibration(
    scope: Scope, rows: list[Reading], *, as_of: datetime, before: str, after: str
):
    """Compare two deterministic model revisions against identical pressure and flow windows.

    Pairs are strict. No imputation, unit pooling, version mixing or promotion.
    Each MAE bound is rounded outwards at six decimal places.
    """
    if _identifier(before) == _identifier(after):
        raise ValueError("distinct model versions required")
    rows = _snapshot(rows)
    out = _receipt("calibration", scope, as_of, rows, dict(before=before, after=after))
    groups = {}
    for row in rows:
        if row.quantity not in (_FLOW, _PRESSURE):
            raise ValueError("pressure or flow required")
        if row.quality == "modeled":
            if row.revision not in (before, after) or row.uncertainty is not None:
                raise ValueError("deterministic predictions of declared versions required")
            role = "before" if row.revision == before else "after"
        else:
            role = "observation"
        group = groups.setdefault((row.quantity, row.channel, row.window), {})
        if role in group:
            raise ValueError("duplicate observation or prediction")
        group[role] = row
    previous = {}
    for (quantity, channel, window), group in sorted(groups.items()):
        if "observation" not in group:
            return out
        key = quantity, channel
        revision = group["observation"].revision
        if key in previous:
            prior_end, method = previous[key]
            if prior_end > window[0] or method != revision:
                return out
        previous[key] = (window[1], revision)
    metrics = {}
    with localcontext(Context(prec=50)):
        for quantity in (_FLOW, _PRESSURE):
            pairs = [g for (q, _, _), g in groups.items() if q == quantity]
            if not pairs or any(len(g) != 3 or not g["observation"].eligible for g in pairs):
                return out
            score = {}
            for role in ("before", "after"):
                errors, lower, upper = [], [], []
                for g in pairs:
                    if g[role].value is None:
                        return out
                    target = Decimal(g[role].value)
                    obs = g["observation"]
                    lo, hi = obs.interval()
                    errors.append(abs(target - Decimal(obs.value)))
                    lower.append(max(lo - target, target - hi, Decimal(0)))
                    upper.append(max(abs(lo - target), abs(hi - target)))
                score[role] = dict(
                    mae=_mean(errors, ROUND_HALF_EVEN),
                    lower=_mean(lower, ROUND_FLOOR),
                    upper=_mean(upper, ROUND_CEILING),
                )
            metrics[quantity] = dict(
                pairs=len(pairs),
                **score,
                improvement_supported=Decimal(score["after"]["upper"])
                < Decimal(score["before"]["lower"]),
            )
    return dict(out, status="compared", metrics=metrics)


def review_steady_balance(
    scope: Scope, rows: list[Reading], *, as_of: datetime, inlet: str, outlets: list[str]
):
    """Single inlet, all destinations metered and no storage change during the window.

    A positive unexplained balance motivates inspection, never a confirmed leak.
    """
    if not isinstance(outlets, (list, tuple)) or not 1 <= len(outlets) <= 9999:
        raise ValueError("outlet inventory required")
    outlets = tuple(outlets)
    channels = [_identifier(inlet), *map(_identifier, outlets)]
    if len(set(channels)) != len(channels):
        raise ValueError("ambiguous channel inventory")
    rows = _snapshot(rows)
    out = _receipt(
        "steady_balance",
        scope,
        as_of,
        rows,
        dict(inlet=inlet, outlets=sorted(outlets), storage_change="zero_assumed"),
    )
    by_channel = {r.channel: r for r in rows}
    if len(by_channel) != len(rows) or set(by_channel) - set(channels):
        raise ValueError("unexpected or repeated channel")
    if any(r.quantity != _FLOW for r in rows):
        raise ValueError("flow required")
    if len(by_channel) != len(channels) or any(not r.eligible for r in rows):
        return out
    if len({r.window for r in rows}) != 1:
        return out
    with localcontext(Context(prec=50)):
        low, high = by_channel[inlet].interval()
        for channel in outlets:
            lo, hi = by_channel[channel].interval()
            low -= hi
            high -= lo
        status = (
            "possible_loss" if low > 0 else "inconsistent_balance" if high < 0 else "indeterminate"
        )
        return dict(out, status=status, lower_m3_h=str(low), upper_m3_h=str(high))


def review_resource(
    scope: Scope, rows: list[Reading], *, as_of: datetime, min_span_days: int, max_gap_days: int
):
    """Descriptive trend only. Head decline or salinity rise may indicate degradation.

    Three or more comparable, nonoverlapping samples are required. The policy
    limits the time between sample ends and the age of the last sample.
    """
    if any(type(n) is not int or not 1 <= n <= 365000 for n in (min_span_days, max_gap_days)):
        raise ValueError("explicit positive coverage policy required")
    rows = _snapshot(rows)
    out = _receipt(
        "resource", scope, as_of, rows, dict(min_span_days=min_span_days, max_gap_days=max_gap_days)
    )
    if any(r.quantity not in (_HEAD, _EC) for r in rows):
        raise ValueError("groundwater head or salinity required")
    if len(rows) < 3 or not all(r.eligible for r in rows):
        return out
    if len({(r.channel, r.quantity, r.revision, r.window[1] - r.window[0]) for r in rows}) != 1:
        return out
    history = sorted(rows, key=lambda r: r.window[1])
    first, last = history[0], history[-1]
    gap = timedelta(days=max_gap_days)
    if (
        last.window[1] - first.window[1] < timedelta(days=min_span_days)
        or _utc(as_of) - last.window[1] > gap
    ):
        return out
    with localcontext(Context(prec=50)):
        signs = []
        for a, b in zip(history, history[1:], strict=False):
            if a.window[1] > b.window[0] or b.window[1] - a.window[1] > gap:
                return out
            x, y = a.interval()
            lo, hi = b.interval()
            signs.append(1 if lo > y else -1 if hi < x else 0)
        adverse = -1 if first.quantity == _HEAD else 1
        status = "indeterminate"
        if all(s == adverse for s in signs):
            status = "observed_deterioration"
        elif all(s == -adverse for s in signs):
            status = "observed_improvement"
        lo, hi = first.interval()
        x, y = last.interval()
        return dict(
            out,
            status=status,
            quantity=first.quantity,
            change_lower=str(x - hi),
            change_upper=str(y - lo),
            first_end=first.window[1].isoformat(),
            last_end=last.window[1].isoformat(),
            forecast=None,
        )
