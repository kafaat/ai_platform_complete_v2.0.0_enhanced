"""A broken waiver file must never turn into an empty, passing governance check."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
TODAY = dt.date(2026, 12, 6)


@pytest.fixture
def guard():
    spec = importlib.util.spec_from_file_location(
        "_waiver_fail_closed", ROOT / "scripts/ci/waiver_expiry_guard.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("data", [None, True, {}, {"waivers": {}}, [None], {"waivers": ["bad"]}])
def test_invalid_waiver_document_cannot_be_an_empty_success(guard, data):
    with pytest.raises(ValueError, match="waiver"):
        list(guard._iter_waivers(data))


def test_valid_empty_waiver_document_is_explicit(guard):
    assert list(guard._iter_waivers({"waivers": []})) == []
    assert list(guard._iter_waivers([])) == []


def test_missing_expiry_requires_deliberate_permanent_flag(guard):
    problems = guard.check_waivers(
        [{"endpoint": "/ops", "owner": "ops", "reason": "internal"}], today=TODAY
    )
    assert any("permanent: true" in p for p in problems)


@pytest.mark.parametrize("field", ["owner", "reason"])
@pytest.mark.parametrize("value", [None, " ", [], True])
def test_permanent_waiver_requires_meaningful_accountability(guard, field, value):
    entry = {"endpoint": "/ops", "owner": "ops", "reason": "internal", "permanent": True}
    entry[field] = value
    assert any(field in p for p in guard.check_waivers([entry], today=TODAY))


@pytest.mark.parametrize("value", ["true", "false", 1, None])
def test_temporary_flag_must_be_boolean_when_present(guard, value):
    problems = guard.check_waivers(
        [{"endpoint": "/ops", "temporary": value, "expiry": "2026-12-30"}], today=TODAY
    )
    assert any("temporary must be boolean" in p for p in problems)


@pytest.mark.parametrize("expiry", ["20261230", "2026-W52-3", 20261230])
def test_expiry_requires_the_documented_calendar_format(guard, expiry):
    problems = guard.check_waivers([{"endpoint": "/ops", "expiry": expiry}], today=TODAY)
    assert any("malformed expiry" in p for p in problems)


def test_nondict_entry_is_reported_by_direct_checker(guard):
    assert guard.check_waivers(["bad"], today=TODAY)


@pytest.mark.parametrize("contents", [None, "{broken", json.dumps({"waivers": ["bad"]})])
def test_cli_returns_failure_for_missing_or_invalid_file(guard, tmp_path, capsys, contents):
    path = tmp_path / "waivers.json"
    if contents is not None:
        path.write_text(contents, encoding="utf-8")
    guard.ROOT = tmp_path
    guard.WAIVER_FILES = (path,)
    assert guard.main() == 1
    output = capsys.readouterr().out
    assert "waiver_expiry_guard_failed" in output
    assert "waivers.json" in output


def test_repository_waivers_use_explicit_permanence(guard):
    for path in guard.WAIVER_FILES:
        entries = list(guard._iter_waivers(json.loads(path.read_text(encoding="utf-8"))))
        for entry in entries:
            if not entry.get("expiry"):
                assert entry.get("permanent") is True
                assert str(entry.get("owner") or "").strip()
                assert str(entry.get("reason") or "").strip()
