"""Synthetic fixtures only. No field validation or evidence of predictive quality."""

import json

import pytest

from scripts.farmland.planting_outcomes import evaluate, main

pytestmark = pytest.mark.unit
SCOPE = dict(tenant="synthetic", crop="test", zone="z", cutoff="2024-01-01")


def row(field="f1", year=2023, **changes):
    record = dict(
        tenant_id="synthetic",
        country_code="YE",
        crop="test",
        zone_id="z",
        variety_id="variant",
        field_id=field,
        season_id=str(year),
        source="verified_harvest",
        harvest_digest=f"synthetic-{field}-{year}",
        approved=True,
        approval_ref="test-only",
        issued_on=f"{year}-01-01",
        predicted_harvest_date=f"{year}-05-10",
        harvest_date=f"{year}-05-12",
        predicted_yield_t_ha=2,
        actual_yield_t_ha=3,
    )
    return record | changes


def test_cutoff_and_field_isolation_across_varieties():
    data = [
        row(),
        row("f1", 2024, variety_id="other"),
        row("f2", 2024, actual_yield_t_ha=4),
        row("f3", 2024, issued_on="2023-12-01"),
    ]
    report = evaluate(data, **SCOPE)
    assert report == evaluate(list(reversed(data)), **SCOPE)
    assert report["excluded"] == {"crossing_cutoff": 1, "seen_field": 1}
    assert not report["approved"] and not report["applied"]
    (comparison,) = report["comparison"]
    assert comparison["train_n"] == comparison["check_n"] == 1
    assert comparison["baseline"] == {"yield_mae_t_ha": 2, "harvest_mae_days": 2}
    assert comparison["candidate"] == {"yield_mae_t_ha": 1, "harvest_mae_days": 0}
    assert comparison["offset"] == {"yield_t_ha": 1, "harvest_days": 2}


def test_check_outcomes_cannot_improve_fit_and_zero_yield_counts():
    train = [row(), row("f2", actual_yield_t_ha=3), row("f3", actual_yield_t_ha=20)]
    report = evaluate(train + [row("new", 2024, actual_yield_t_ha=0)], **SCOPE)
    result = report["comparison"][0]
    assert result["baseline"]["yield_mae_t_ha"] == 2
    assert result["candidate"]["yield_mae_t_ha"] == 3
    assert result["offset"]["yield_t_ha"] == 1


@pytest.mark.parametrize(
    "change",
    [
        {"approved": 1},
        {"approved": False},
        {"approval_ref": ""},
        {"country_code": "XX"},
        {"source": "unverified"},
        {"tenant_id": "other"},
        {"zone_id": "other"},
        {"crop": "other"},
        {"variety_id": " "},
        {"season_id": None},
        {"field_id": " f1"},
        {"harvest_digest": ""},
        {"actual_yield_t_ha": float("nan")},
        {"predicted_yield_t_ha": float("inf")},
        {"actual_yield_t_ha": True},
        {"actual_yield_t_ha": -1},
        {"issued_on": "2024-07-12"},
        {"predicted_harvest_date": "2022-10-12"},
        {"harvest_date": "2023-02-29"},
    ],
)
def test_bad_row_invalidates_entire_export(change):
    with pytest.raises(ValueError):
        evaluate([row(), row("f2", 2024, **change)], **SCOPE)


@pytest.mark.parametrize(
    "other",
    [row(variety_id="x", harvest_digest="new"), row("f2", harvest_digest="synthetic-f1-2023")],
)
def test_replays(other):
    with pytest.raises(ValueError, match="duplicate"):
        evaluate([row(), other], **SCOPE)


@pytest.mark.parametrize(
    "data", [[], [row()], [row("new", 2024)], [row(), row("new", 2024, variety_id="other")]]
)
def test_no_borrowing_or_approval_for_missing_data(data):
    report = evaluate(data, **SCOPE)
    assert report["status"] == "INSUFFICIENT_DATA"
    assert not report["approved"] and not report["comparison"]


def test_blind_three_variety_cli(tmp_path, capsys):
    path = tmp_path / "test.json"
    args = [
        str(path),
        "--tenant",
        "synthetic",
        "--crop",
        "test",
        "--zone",
        "z",
        "--cutoff",
        "2024-01-01",
        "--blind",
    ]
    data = [
        row(f"{code}{year}", year, variety_id="hidden" + code, blind_code=code, actual_yield_t_ha=i)
        for i, code in enumerate("ABC")
        for year in (2023, 2024)
    ]
    raw = json.dumps(data)
    path.write_text(raw, encoding="utf-8")
    assert main(args) == 0
    out = capsys.readouterr().out
    assert "hidden" not in out and "synthetic-A" not in out
    results = json.loads(out)["comparison"]
    assert [r["blind_code"] for r in results] == list("ABC")
    assert [r["offset"]["yield_t_ha"] for r in results] == [-2, -1, 0]
    assert path.read_text(encoding="utf-8") == raw
    path.write_text(json.dumps(data[:-1]), encoding="utf-8")
    assert main(args) != 0
    assert not json.loads(capsys.readouterr().out)["comparison"]
    path.write_text(json.dumps(data[:-1] + [data[-1] | {"blind_code": "B"}]), encoding="utf-8")
    with pytest.raises(SystemExit):
        main(args)


def test_duplicate_approval_keys_cannot_override_rejection(tmp_path, capsys):
    path = tmp_path / "duplicate.json"
    raw = json.dumps([row(), row("new", 2024)]).replace(
        '"approved": true', '"approved": false, "approved": true'
    )
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(
            [
                str(path),
                "--tenant",
                "synthetic",
                "--crop",
                "test",
                "--zone",
                "z",
                "--cutoff",
                "2024-01-01",
            ]
        )
    assert exc.value.code == 2 and "duplicate" in capsys.readouterr().err
