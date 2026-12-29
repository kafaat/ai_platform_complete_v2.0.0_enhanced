"""Which names stand for the clock of a farm (ADR-0063)."""

from datetime import UTC

import pytest

from shared import farm_clock

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("name", "place"),
    [
        ("Asia/Aden", True),
        ("America/Argentina/Buenos_Aires", True),
        # Folders of rules beside the places. Which of them a server has differs, so none is asked.
        ("Etc/GMT-3", False),
        ("posix/Asia/Aden", False),
        ("right/Asia/Aden", False),
        ("SystemV/EST5", False),
        ("UTC", False),
        ("localtime", False),
        ("", False),
        (None, False),
        (3, False),
        (b"Asia/Aden", False),
        (["Asia", "/"], False),
    ],
)
def test_only_a_place_has_the_clock_of_a_farm(monkeypatch, name, place):
    asked = []
    monkeypatch.setattr(farm_clock, "ZoneInfo", lambda asked_for: asked.append(asked_for) or UTC)
    assert farm_clock.farm_zone(name) == (UTC if place else None)
    assert asked == ([name] if place else [])


@pytest.mark.parametrize("name", ["Asia/Nowhere", "../etc/passwd", "Asia/", "/etc/localtime"])
def test_a_name_without_a_zone_is_no_clock(name):
    assert farm_clock.farm_zone(name) is None
