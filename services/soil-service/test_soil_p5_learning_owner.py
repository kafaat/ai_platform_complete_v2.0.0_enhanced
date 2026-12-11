"""P5 datasets consume owner P4 attributions, not submitted learning labels."""

import asyncio
from unittest.mock import AsyncMock

import main
import p4_store
import pytest
from fastapi import HTTPException
from routers.p5_certification import create_learning_dataset

from shared.contracts.soil.p4 import SoilLearningAttribution

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "case,expected",
    [
        ("id_only", 201),
        ("exact", 201),
        ("duplicate", 201),
        ("missing", 404),
        ("edited", 409),
        ("foreign", 403),
        ("unknown_field", 403),
        ("broken", 503),
        ("malformed", 422),
        ("no_db", 503),
    ],
)
def test_learning_dataset_owner(monkeypatch, case, expected):
    record = SoilLearningAttribution(
        learning_id="learning-a",
        tenant_id="tenant-a",
        field_id="pivot-a",
        outcome_id="outcome-a",
        execution_id="execution-a",
        source_profile_hash="profile-a",
        action_type="gypsum_rate",
        eligible_for_training=True,
    ).model_dump(mode="json")
    reference = dict(record) if case in ("exact", "edited") else {"learning_id": "learning-a"}
    if case == "edited":
        reference["eligible_for_training"] = False
    elif case == "foreign":
        reference["tenant_id"] = "tenant-b"
    elif case == "malformed":
        reference = {"field_id": "pivot-a"}
    refs = [reference, reference] if case == "duplicate" else [reference]
    read = AsyncMock(return_value=None if case == "missing" else record)
    if case == "broken":
        read.side_effect = p4_store.LearningSourceMismatch("invalid lineage")
    owner = AsyncMock(return_value=None if case == "unknown_field" else "tenant-a")
    write = AsyncMock(side_effect=lambda *args, **kwargs: kwargs["payload"])
    monkeypatch.setattr(main, "AGENT_TOKEN", "synthetic-token")
    monkeypatch.setattr(main, "_pool", None if case == "no_db" else object())
    monkeypatch.setattr(main, "_require_field_tenant", owner)
    monkeypatch.setattr(p4_store, "get_learning_attribution", read)
    monkeypatch.setattr(p4_store, "save", write)
    token = main._REQ_TENANT.set("tenant-a")
    try:
        command = create_learning_dataset(
            {
                "name": "synthetic-180ha",
                "version": "season-2",
                "feature_schema_version": "f1",
                "target_schema_version": "t1",
                "learning_rows": refs,
            },
            "synthetic-token",
        )
        if expected == 201:
            result = asyncio.run(command)
            assert result["source_learning_ids"] == ["learning-a"] * len(refs)
            assert not result["eligible_for_training"]
            if case == "duplicate":
                assert "leakage_checks_failed" in result["exclusion_reasons"]
            write.assert_awaited_once()
            owner.assert_awaited()
        else:
            with pytest.raises(HTTPException) as exc:
                asyncio.run(command)
            assert exc.value.status_code == expected
            write.assert_not_awaited()
    finally:
        main._REQ_TENANT.reset(token)
