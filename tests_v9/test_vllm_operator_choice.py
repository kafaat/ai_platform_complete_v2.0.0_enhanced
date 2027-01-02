"""Check both resolver boundaries without contacting a model server."""

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

from services.ai_agronomist import ai_generation as gen

pytestmark = pytest.mark.unit


@pytest.fixture
def platform(monkeypatch):
    path = (
        Path(__file__).resolve().parents[1] / "services/sahool-platform/api/ai_provider_config.py"
    )
    spec = importlib.util.spec_from_file_location("vllm_operator_platform", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    for key in ("AI_MODEL", "VLLM_MODEL", "AI_MODELS", "VLLM_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AI_PROVIDER", "vllm")
    monkeypatch.setenv("AI_GENERATION_ENABLED", "true")
    return module


@pytest.mark.parametrize("key", ["VLLM_MODEL", "AI_MODEL"])
def test_unlisted_operator_choice_blocks_even_an_allowed_request(platform, monkeypatch, key):
    monkeypatch.setenv(key, "unknown")
    for request in (None, "jais-natural-farmer"):
        assert gen.resolve_generation(request) is None
        cfg = platform.resolve_ai_provider(request)
        assert not cfg.available and not cfg.model
    assert gen.public_provider_snapshot()["configuration_issue"] == "vllm_model_outside_catalog"
    assert asyncio.run(gen.preload_local_generation())["reason"] == "vllm_model_unresolved"


def test_stale_global_does_not_force_first_entry(platform, monkeypatch):
    monkeypatch.setenv("AI_MODEL", "stale")
    monkeypatch.setenv("AI_MODELS", "first,second")
    monkeypatch.setenv("VLLM_MODEL", "second")
    assert gen.resolve_generation().model == platform.resolve_ai_provider().model == "second"


def test_unlisted_server_model_not_hidden_by_global(platform, monkeypatch):
    monkeypatch.setenv("AI_MODEL", "jais-natural-farmer")
    monkeypatch.setenv("VLLM_MODEL", "missing")
    assert gen.resolve_generation() is None
    assert not platform.resolve_ai_provider().available


def test_allowed_request_and_implicit_default(platform, monkeypatch):
    monkeypatch.setenv("AI_MODELS", "first,second")
    for request, expected in (
        (None, "first"),
        ("second", "second"),
        ("missing", "first"),
    ):
        assert (
            gen.resolve_generation(request).model
            == platform.resolve_ai_provider(request).model
            == expected
        )
