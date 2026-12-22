"""ADV-06: local-ai-rag owns a deadline for model generation.

Before, ``query_rag`` awaited ``asyncio.to_thread(llm.invoke, prompt)`` with no deadline, so a
stalled Ollama held the request open indefinitely. The shipped ``_generate_with_deadline`` and
``_generation_timeout_from_env`` are compiled from the service source and driven with stand-in
models, so the tests measure the real code path.

What is proved here (A9-01/02): the caller gets 504 at the deadline, the model call itself is
cancelled (no worker thread or coroutine left running), later calls still succeed, and
concurrent stalled calls do not pile up. What is not proved: that Ollama stops generating
when its connection closes — that needs a live Ollama (see the evidence file).
"""

from __future__ import annotations

import ast
import asyncio
import logging
import math
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit

MAIN = Path(__file__).resolve().parents[1] / "services" / "local-ai-rag" / "main.py"


def _fn(name: str):
    tree = ast.parse(MAIN.read_text(encoding="utf-8"))
    node = next(
        n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
    )
    ns: dict = {
        "asyncio": asyncio,
        "math": math,
        "HTTPException": HTTPException,
        "logger": logging.getLogger("t"),
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(MAIN), "exec"), ns)  # noqa: S102
    return ns[name]


class _Model:
    """An async stand-in for ChatOllama that records whether its call was cancelled."""

    def __init__(self, delay: float = 0.0, error: Exception | None = None):
        self.delay, self.error = delay, error
        self.cancelled = 0
        self.finished = 0

    async def ainvoke(self, prompt: str):
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        if self.error:
            raise self.error
        self.finished += 1
        return f"answer:{prompt}"


async def _call(model, timeout):
    gen = _fn("_generate_with_deadline")
    started = time.monotonic()
    try:
        return await gen(model, "q", timeout), time.monotonic() - started
    except HTTPException as exc:
        return exc.status_code, time.monotonic() - started


def test_a_model_that_answers_in_time_returns_its_answer():
    assert asyncio.run(_call(_Model(0.0), 2.0))[0] == "answer:q"


def test_a_stalled_model_is_a_504_at_the_deadline_and_its_call_is_cancelled():
    model = _Model(5.0)
    started = time.monotonic()
    status, waited = asyncio.run(_call(model, 0.2))
    assert status == 504
    assert waited < 1.0, "the caller gets its answer at the deadline"
    assert model.cancelled == 1 and model.finished == 0, (
        "the model call was stopped, not left running"
    )
    assert time.monotonic() - started < 1.5, (
        "nothing kept running after the deadline (no lingering thread)"
    )


def test_later_calls_succeed_after_a_timeout():
    async def run():
        first = await _call(_Model(5.0), 0.1)
        second = await _call(_Model(0.0), 1.0)
        return first[0], second[0]

    assert asyncio.run(run()) == (504, "answer:q")


def test_concurrent_stalled_calls_all_end_at_the_deadline():
    models = [_Model(5.0) for _ in range(8)]

    async def run():
        return await asyncio.gather(*(_call(m, 0.2) for m in models))

    started = time.monotonic()
    results = asyncio.run(run())
    assert [r[0] for r in results] == [504] * 8
    assert time.monotonic() - started < 1.5
    assert all(m.cancelled == 1 and m.finished == 0 for m in models)


def test_a_provider_failure_is_a_503_not_an_answer():
    assert asyncio.run(_call(_Model(error=ConnectionError("down")), 2.0))[0] == 503


@pytest.mark.parametrize("raw,expected", [(None, 120.0), ("", 120.0), ("30", 30.0), (" 2.5 ", 2.5)])
def test_valid_timeout_settings(raw, expected):
    assert _fn("_generation_timeout_from_env")(raw) == expected


@pytest.mark.parametrize("raw", ["0", "-5", "abc", "nan", "inf", "-inf"])
def test_invalid_timeout_settings_refuse_to_start(raw):
    with pytest.raises(RuntimeError, match="RAG_GENERATION_TIMEOUT_S"):
        _fn("_generation_timeout_from_env")(raw)


def test_query_rag_generates_only_through_the_deadline_helper():
    src = MAIN.read_text(encoding="utf-8")
    tree = ast.parse(src)
    query = next(
        n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "query_rag"
    )
    body = ast.get_source_segment(src, query) or ""
    assert "_generate_with_deadline(llm, prompt, GENERATION_TIMEOUT_S)" in body
    assert "llm.invoke" not in body and "to_thread(llm" not in body, (
        "a bare model call has no deadline"
    )


def test_the_model_client_carries_a_backstop_timeout():
    src = MAIN.read_text(encoding="utf-8")
    tree = ast.parse(src)
    init = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "init_llm")
    assert 'client_kwargs={"timeout": GENERATION_TIMEOUT_S}' in (
        ast.get_source_segment(src, init) or ""
    )
