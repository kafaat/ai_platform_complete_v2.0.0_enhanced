"""ADV-06: local-ai-rag owns a deadline for model generation.

Before, ``query_rag`` awaited ``asyncio.to_thread(llm.invoke, prompt)`` with no deadline, so a
stalled Ollama held the request open indefinitely. The shipped ``_generate_with_deadline`` is
compiled from the service source and driven with stand-in models, so the test measures the
real code path; the model client timeout in ``init_llm`` is pinned from the source too.
"""

from __future__ import annotations

import ast
import asyncio
import logging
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
        "HTTPException": HTTPException,
        "logger": logging.getLogger("t"),
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(MAIN), "exec"), ns)  # noqa: S102
    return ns[name]


class _Model:
    def __init__(self, delay: float = 0.0, error: Exception | None = None):
        self.delay, self.error = delay, error

    def invoke(self, prompt: str):
        time.sleep(self.delay)
        if self.error:
            raise self.error
        return f"answer:{prompt}"


def test_a_model_that_answers_in_time_returns_its_answer():
    gen = _fn("_generate_with_deadline")
    assert asyncio.run(gen(_Model(0.0), "q", 2.0)) == "answer:q"


def test_a_stalled_model_is_a_504_within_the_deadline():
    gen = _fn("_generate_with_deadline")

    async def call():
        started = time.monotonic()
        try:
            await gen(_Model(1.5), "q", 0.2)
        except HTTPException as exc:
            return exc.status_code, time.monotonic() - started
        return None, time.monotonic() - started

    status, waited = asyncio.run(call())
    assert status == 504
    assert waited < 1.0, (
        "the caller must get its answer at the deadline, not when the model finishes"
    )


def test_a_provider_failure_is_a_503_not_an_answer():
    gen = _fn("_generate_with_deadline")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(gen(_Model(error=ConnectionError("down")), "q", 2.0))
    assert exc.value.status_code == 503


def test_query_rag_generates_only_through_the_deadline_helper():
    src = MAIN.read_text(encoding="utf-8")
    tree = ast.parse(src)
    query = next(
        n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "query_rag"
    )
    body = ast.get_source_segment(src, query) or ""
    assert "_generate_with_deadline(llm, prompt, GENERATION_TIMEOUT_S)" in body, (
        "query_rag must use the deadline"
    )
    assert "to_thread(llm.invoke" not in body, "a bare model call has no deadline"


def test_the_model_client_carries_the_same_timeout():
    src = MAIN.read_text(encoding="utf-8")
    tree = ast.parse(src)
    init = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "init_llm")
    assert 'client_kwargs={"timeout": GENERATION_TIMEOUT_S}' in (
        ast.get_source_segment(src, init) or ""
    )
