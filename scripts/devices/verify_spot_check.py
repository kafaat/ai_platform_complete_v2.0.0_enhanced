"""Cross-check a downloaded spot check against the current signed owner fact.

Uses a read-only, authenticated workspace GET and pinned certificate files.
No device key or DB credentials, no write, no approval, no actuation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.devices.field_probe import NoRedirect, trusted_origin  # noqa: E402


class Hold(ValueError):
    """Fixed non-sensitive reason."""


def require(value, reason):
    if not value:
        raise Hold(reason)


def unique(pairs):
    data = {}
    for k, v in pairs:
        require(k not in data, "duplicate_key")
        data[k] = v
    return data


def stamp(value):
    require(isinstance(value, str) and "T" in value, "invalid_time")
    at = datetime.fromisoformat(value)
    require(at.tzinfo is not None, "utc_offset_required")
    return at.astimezone(UTC)


def number(value):
    require(type(value) in (int, float) and math.isfinite(value), "finite_number_required")
    return value


def fingerprint(path):
    with path.open("rb") as f:
        require(os.fstat(f.fileno()).st_size > 0, "empty_certificate")
        return hashlib.file_digest(f, "sha256").hexdigest()


def read_owner(origin, token, field_id):
    require(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", field_id), "invalid_field_id")
    url = (
        trusted_origin(origin, token) + f"/api/v1/fields/{field_id}/workspace?section=measurements"
    )
    request = urllib.request.Request(
        url, headers={"Authorization": "Bearer " + token, "Cache-Control": "no-cache"}
    )
    with urllib.request.build_opener(NoRedirect).open(request, timeout=15) as response:
        require(response.status == 200, "workspace_unavailable")
        raw = response.read(4_194_305)
        require(len(raw) <= 4_194_304, "workspace_too_large")
        return json.loads(raw, object_pairs_hook=unique)


def evaluate(receipt, owner, register, sensor_digest, standard_digest, now):
    """The independent operator's register is trusted input, never supplied by the UI."""
    require(
        receipt["schema"] == "field_spot_check.v1" and receipt["authority"] == "none",
        "unknown_schema",
    )
    require(register["schema"] == "spot_check_register.v1", "invalid_register")
    require(
        all(
            receipt[k] and receipt[k] == owner[k] == register[k]
            for k in ("tenant_id", "field_id", "season_id")
        ),
        "scope_mismatch",
    )
    require(
        owner["can_configure"] is True or owner["can_review"] is True, "inspection_not_permitted"
    )
    code = receipt["code"]
    require(code == register["code"], "channel_mismatch")
    fact, binding = owner["facts"][code], owner["bindings"][code]
    profile = binding["profile"]
    require(
        binding["status"] == "approved"
        and binding["key_ready"] is True
        and profile["kind"] == "signed"
        and fact["mode"] == "auto"
        and fact["source"] == "auto"
        and fact["status"] == "available",
        "current_signed_sample_required",
    )
    require(
        receipt["binding_id"] == binding["id"] == fact["binding_id"] == register["binding_id"]
        and receipt["device_id"]
        == profile["device_id"]
        == fact["bound_device_id"]
        == register["device_id"]
        and receipt["certificate"]
        == profile["certificate"]
        == fact["bound_certificate"]
        == register["certificate"]
        and register["channel"] == profile["channel"],
        "binding_changed",
    )
    require(
        receipt["unit"] == register["unit"]
        and [d["unit"] for d in owner["catalog"] if d["code"] == code] == [receipt["unit"]],
        "unit_mismatch",
    )
    require(
        receipt["sample_ref"]
        == fact["source_ref"]
        == "probe:" + str(UUID(receipt["sample_ref"].removeprefix("probe:"))),
        "sample_replaced",
    )
    actual = stamp(fact["observed_at"])
    # The web client exports JS Dates with millisecond precision.
    require(
        actual == stamp(binding["sampled_at"])
        and actual.replace(microsecond=actual.microsecond // 1000 * 1000)
        == stamp(receipt["observed_at"]),
        "sample_time_mismatch",
    )
    at = stamp(receipt["reference_at"])
    require(
        abs((at - actual).total_seconds()) <= 60
        and at <= now
        and stamp(profile["valid_from"])
        <= actual
        <= now
        < min(
            stamp(profile["valid_until"]),
            actual + timedelta(minutes=number(profile["max_minutes"])),
        ),
        "sample_or_certificate_expired",
    )
    require(
        register["instrument"] == receipt["instrument"]
        and register["instrument"].strip()
        and register["instrument"].strip().casefold() != profile["device_id"].strip().casefold()
        and register["reference_certificate"].strip()
        and register["reference_certificate"] != profile["certificate"]
        and stamp(register["reference_valid_from"])
        <= at
        < stamp(register["reference_valid_until"]),
        "independent_standard_required",
    )
    require(
        sensor_digest == register["certificate_sha256"]
        and standard_digest == register["reference_sha256"]
        and sensor_digest != standard_digest
        and all(re.fullmatch("[a-f0-9]{64}", v) for v in (sensor_digest, standard_digest)),
        "certificate_digest_mismatch",
    )
    c = profile["calibration"]
    measured = number(fact["values"]["value"])
    reference = number(receipt["reference"])
    tolerance = number(c["tolerance"])
    require(
        measured == number(receipt["measured"])
        and number(c["standard_low"]) <= reference <= number(c["standard_high"])
        and 0 < tolerance == number(receipt["tolerance"]) == number(register["tolerance"]),
        "measurement_mismatch",
    )
    error = abs(measured - reference)
    require(
        error == number(receipt["absolute_error"])
        and receipt["within_tolerance"] is (error <= tolerance),
        "result_changed",
    )
    return {
        "status": "MATCHED" if error <= tolerance else "HOLD",
        "reason": None if error <= tolerance else "outside_tolerance",
        "code": code,
        "absolute_error": error,
        "unit": receipt["unit"],
        "tolerance": tolerance,
        "sample_verified": True,
        "reference_entry": "operator_supplied",
        "authority": "none",
        "calibration_approved": False,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("receipt", "register", "sensor_certificate", "reference_certificate"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args(argv)
    result = {"status": "HOLD", "authority": "none", "calibration_approved": False}
    try:
        raw = [p.read_bytes() for p in (args.receipt, args.register)]
        receipt, register = [
            json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique) for data in raw
        ]
        owner = read_owner(
            os.environ["FIELD_PROBE_ORIGIN"], os.environ["FIELD_REVIEW_TOKEN"], register["field_id"]
        )
        result = evaluate(
            receipt,
            owner,
            register,
            fingerprint(args.sensor_certificate),
            fingerprint(args.reference_certificate),
            datetime.now(UTC),
        )
        result["receipt_sha256"] = hashlib.sha256(raw[0]).hexdigest()
        result["register_sha256"] = hashlib.sha256(raw[1]).hexdigest()
    except Hold as exc:
        result["reason"] = str(exc)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OverflowError,
        RecursionError,
    ):
        result["reason"] = "invalid_input_or_workspace_unavailable"
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0 if result["status"] == "MATCHED" else 3


if __name__ == "__main__":
    raise SystemExit(main())
