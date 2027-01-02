"""The advisor must preserve the first review and score only comparable outcomes."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from services.ai_agronomist.feedback_repository import (
    FeedbackRecord,
    FeedbackRepository,
    InMemoryFeedbackRepository,
    new_feedback_id,
)

pytestmark = pytest.mark.unit


def test_durable_and_memory_metrics_use_the_same_samples(tmp_path, monkeypatch):
    path = tmp_path / "advisor.sqlite"
    monkeypatch.setenv("SAHOOL_ADVISOR_FEEDBACK_DB", str(path))
    accepted = FeedbackRecord(
        new_feedback_id(), "rec-1", "t1", "field-a", True, actual_yield=5, predicted_yield=2
    )
    declined = FeedbackRecord(
        new_feedback_id(), "rec-2", "t1", "field-b", False, actual_yield=0, predicted_yield=4
    )
    pending = FeedbackRecord(new_feedback_id(), "rec-3", "t1", "field-a", actual_yield=40)
    foreign = replace(accepted, tenant_id="t2", predicted_yield=100)

    store = FeedbackRepository("t1")
    memory = InMemoryFeedbackRepository()
    for row in (accepted, declined, pending):
        store.add(row)
        memory.add(row)
    FeedbackRepository("t2").add(foreign)
    memory.add(foreign)

    reopened = FeedbackRepository("t1", path=path)
    assert reopened.list(field_id="field-a") == memory.list("t1", "field-a") == [accepted, pending]
    assert (
        reopened.metrics()
        == memory.metrics("t1")
        == {
            "count": 3,
            "acceptance_rate": 0.5,
            "yield_rmse": pytest.approx((25 / 2) ** 0.5),
        }
    )
    assert FeedbackRepository("t2").list() == [foreign]
    with pytest.raises(ValueError, match="tenant mismatch"):
        reopened.metrics("t2")
    with pytest.raises(ValueError, match="identity mismatch"):
        reopened.add(foreign)


def test_two_writers_cannot_replace_an_accepted_or_declined_review(tmp_path):
    path = tmp_path / "reviews.sqlite"
    first = FeedbackRecord(new_feedback_id(), "rec", "tenant", "field", accepted=True)
    other = replace(first, accepted=False)
    ready = Barrier(2)

    def save(record):
        repo = FeedbackRepository("tenant", path=path)
        ready.wait(timeout=10)
        return repo.add(record)

    with ThreadPoolExecutor(max_workers=2) as pool:
        writes = [pool.submit(save, row) for row in (first, other)]
    saved = [future.result() for future in writes if future.exception() is None]
    errors = [future.exception() for future in writes if future.exception() is not None]
    assert len(saved) == len(errors) == 1
    assert isinstance(errors[0], ValueError) and "already bound" in str(errors[0])
    repo = FeedbackRepository("tenant", path=path)
    assert repo.add(saved[0]) == saved[0]
    assert repo.list() == saved


@pytest.mark.parametrize(
    "bad",
    [
        {"feedback_id": " "},
        {"field_id": ""},
        {"recommendation_id": "  "},
        {"accepted": 1},
        {"actual_yield": -1},
        {"predicted_yield": float("inf")},
        {"actual_cost": True},
        {"standard_cost": float("nan")},
        {"actual_water": -0.01},
        {"standard_water": "10"},
    ],
)
def test_invalid_feedback_cannot_enter_metrics(tmp_path, bad):
    repo = FeedbackRepository("tenant", path=tmp_path / "reviews.sqlite")
    record = FeedbackRecord(new_feedback_id(), "rec", "tenant", "field")
    with pytest.raises(ValueError):
        repo.add(replace(record, **bad))
    assert repo.metrics() == {"count": 0, "acceptance_rate": None, "yield_rmse": None}


def test_feedback_never_falls_back_to_memory_or_the_working_directory(tmp_path, monkeypatch):
    monkeypatch.delenv("SAHOOL_ADVISOR_FEEDBACK_DB", raising=False)
    with pytest.raises(ValueError, match="absolute path"):
        FeedbackRepository("tenant")
    with pytest.raises(ValueError, match="tenant required"):
        FeedbackRepository(" ", path=tmp_path / "store.sqlite")
    with pytest.raises(FileNotFoundError):
        FeedbackRepository("tenant", path=tmp_path / "absent" / "store.sqlite")
