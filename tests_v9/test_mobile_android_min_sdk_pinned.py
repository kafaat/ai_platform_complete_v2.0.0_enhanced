"""
tests_v9/test_mobile_android_min_sdk_pinned.py

The Android app pins ``minSdk = 24`` (decision of 2026-12-13 in
``sahool-brain/decisions/ledger.md``). Flutter 3.38.9's migrator rewrites a
literal minSdk of 16-23 in place during a build, so a lower literal makes the
build change the tracked source. ``BUILDING.md`` states the same floor; this
test keeps the two from drifting apart.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
GRADLE = ROOT / "mobile" / "sahool_app" / "android" / "app" / "build.gradle"
BUILDING = ROOT / "mobile" / "sahool_app" / "BUILDING.md"

PINNED = 24
MIGRATOR_REWRITES = range(16, 24)

MIN_SDK = re.compile(r"^\s*minSdk(?:Version)?\s*=?\s*(\S+?)\s*(?://.*)?$", re.MULTILINE)
DOC_MIN_SDK = re.compile(r"\bminSdk\s+(\d+)\b")


def _gradle_min_sdk(text: str) -> list[str]:
    return MIN_SDK.findall(text)


def test_build_gradle_pins_min_sdk_24_as_a_literal():
    values = _gradle_min_sdk(GRADLE.read_text(encoding="utf-8"))
    assert values == [str(PINNED)], (
        f"{GRADLE.relative_to(ROOT)} must set minSdk exactly once to the literal {PINNED}; found {values}"
    )


def test_building_md_states_the_same_min_sdk():
    stated = DOC_MIN_SDK.findall(BUILDING.read_text(encoding="utf-8"))
    assert stated == [str(PINNED)], (
        f"{BUILDING.relative_to(ROOT)} must state minSdk {PINNED} once; found {stated}"
    )


@pytest.mark.parametrize("value", [str(v) for v in MIGRATOR_REWRITES] + ["flutter.minSdkVersion"])
def test_a_value_the_migrator_rewrites_or_an_unpinned_reference_is_refused(value):
    text = GRADLE.read_text(encoding="utf-8").replace(f"minSdk = {PINNED}", f"minSdk = {value}", 1)
    assert _gradle_min_sdk(text) != [str(PINNED)]
