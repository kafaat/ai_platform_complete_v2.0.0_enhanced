"""Offline station calibration and irrigation rain-risk replay.

Run python scripts/eo08_weather.py < bundle.json. Each record contains
members (weather-service normalize_daily responses, one per ensemble
member), issued_at and date. The caller spatially matches station and
forecast location and provides available_at (first time
a complete local-day gauge total was available). Use a single tenant,
station, model set, prediction horizon and location per file. See
tests_v9/test_eo08_weather.py for a complete input. No actuator writes.
"""

import json
import math
import sys
from datetime import UTC, date, datetime, time, timedelta
from statistics import fmean
from zoneinfo import ZoneInfo


def _instant(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("timezone required")
    return stamp.astimezone(UTC)


def _amount(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("missing or invalid rainfall in mm")
    return value


def _probability(values, threshold):
    return fmean(v >= threshold for v in values)


def _scores(values, actual, threshold):
    # Empirical CRPS = E|X-y| - E|X-X'|/2, sorted to avoid a quadratic matrix.
    n = len(values)
    spread = sum((2 * i + 1 - n) * x for i, x in enumerate(sorted(values))) / (n * n)
    return {
        "brier": (_probability(values, threshold) - (actual >= threshold)) ** 2,
        "crps_mm": max(0.0, fmean(abs(x - actual) for x in values) - spread),
    }


def _extract(row):
    day = date.fromisoformat(row["date"])
    issued = _instant(row["issued_at"])
    signature = []
    values = []
    members = row["members"]
    if len(members) < 2:
        raise ValueError("ensemble required")
    zone = members[0]["timezone"]
    start = datetime.combine(day, time.min, ZoneInfo(zone))
    if issued >= start:
        raise ValueError("forecast must precede target day")
    location = members[0]["location"]
    for axis, limit in (("lat", 90), ("lon", 180)):
        coordinate = location.get(axis)
        if type(coordinate) not in (int, float) or not -limit <= coordinate <= limit:
            raise ValueError("invalid forecast location")
    for member in members:
        if member["timezone"] != zone or member["location"] != location:
            raise ValueError("mixed forecast grids or timezones")
        source, model = member["source"], member["model"]
        if not source or not model or "archive" in source.lower():
            raise ValueError("explicit forecast source and model required")
        signature.append((source, model, member.get("member_id")))
        matches = [d for d in member["days"] if d["date"] == row["date"]]
        if len(matches) != 1:
            raise ValueError("one forecast per member and target day required")
        values.append(_amount(matches[0]["precipitation_mm"]))
    if len(set(signature)) != len(signature):
        raise ValueError("duplicate ensemble member")
    key = (
        zone,
        location,
        frozenset(signature),
        start.astimezone(UTC) - issued,
    )
    return key, start, issued, values


def replay(bundle):
    """Compare raw and bias-adjusted ensemble on a chronological holdout."""
    threshold = _amount(bundle["rain_threshold_mm"])
    station = bundle["station_id"]
    if threshold == 0 or not station:
        raise ValueError("station and positive rain threshold required")
    target = bundle["target"]
    key, _, cutoff, values = _extract(target)
    split = _instant(bundle["holdout_from"])
    if split >= cutoff:
        raise ValueError("holdout must precede target issuance")
    train, test, seen = [], [], set()
    for row in bundle["history"]:
        history_key, start, issued, members = _extract(row)
        obs = row["observation"]
        available = _instant(obs["available_at"])
        if history_key != key or obs["station_id"] != station or obs["date"] != row["date"]:
            raise ValueError("station, day, ensemble or lead mismatch")
        if obs["timezone"] != key[0] or obs["quality"] != "verified":
            raise ValueError("incompatible or unverified station record")
        if start in seen or available < start + timedelta(days=1) or available > cutoff:
            raise ValueError("duplicate, incomplete or future station day")
        seen.add(start)
        pair = (members, _amount(obs["precipitation_mm"]))
        if available < split:
            train.append(pair)
        elif issued >= split:
            test.append(pair)
        # Forecast issued before split with late label is embargoed.
    report = {
        "station_id": station,
        "holdout_from": bundle["holdout_from"],
        "timezone": key[0],
        "lead_seconds": key[3].total_seconds(),
        "member_count": len(key[2]),
        "date": target["date"],
        "issued_at": target["issued_at"],
        "rain_threshold_mm": threshold,
        "train_days": len(train),
        "test_days": len(test),
        "embargoed_days": len(seen) - len(train) - len(test),
        "raw_probability": _probability(values, threshold),
        "dispatch_allowed": False,
    }
    # Minimum windows are screening defaults, not operational approval.
    if len(train) < 30 or len(test) < 10:
        return dict(report, status="insufficient_history")
    predicted = sum(fmean(x) for x, _ in train)
    observed = sum(y for _, y in train)
    if not predicted or not observed:
        return dict(report, status="insufficient_wet_history")
    ratio = _amount(observed / predicted)

    def evaluate(scale):
        scores = [_scores([_amount(x * scale) for x in xs], y, threshold) for xs, y in test]
        return {k: fmean(s[k] for s in scores) for k in scores[0]}

    raw, adjusted = evaluate(1), evaluate(ratio)
    # A two-sided event sample is needed to evaluate irrigation rain risk.
    both = len({y >= threshold for _, y in test}) == 2
    improved = both and adjusted["brier"] < raw["brier"] and adjusted["crps_mm"] < raw["crps_mm"]
    probability = _probability([_amount(v * ratio) for v in values], threshold)
    return dict(
        report,
        status="research_candidate" if improved else "retain_baseline",
        rain_scale=ratio,
        raw_scores=raw,
        adjusted_scores=adjusted,
        adjusted_probability=probability,
        # Gross rain only. Runoff, soil state and crop demand remain MPC inputs.
        rain_shortfall_probability=1 - (probability if improved else report["raw_probability"]),
    )


if __name__ == "__main__":
    print(json.dumps(replay(json.load(sys.stdin)), allow_nan=False))
