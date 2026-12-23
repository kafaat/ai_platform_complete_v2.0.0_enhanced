"""The CVE-2026-137940 waiver holds only while no code uses Pillow's ImageMath.

The advisory is in ``PIL.ImageMath`` (expression evaluation). The waiver in
``config/security_exceptions.json`` is acceptable because nothing in this tree imports it. This
test fails the day any Python file in the tree (frontend/ and mobile/ included; installed packages
excluded) reaches ImageMath (import, attribute, dynamic import by name), so the waiver cannot
silently outlive its reason. A name assembled at run time ('Image' + 'Math') is not seen (lab
receipt 1997-v2, stated limit).
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__"}
WAIVER = "CVE-2026-137940"


def _python_files():
    for path in ROOT.rglob("*.py"):
        if not SKIP_DIRS.intersection(path.relative_to(ROOT).parts):
            yield path


# The operators themselves, whatever the import (from the bridge session's draft of this test).
_OPERATORS = re.compile(r"\b_imagingmath\b|\blambda_eval\b|\bunsafe_eval\b")


def _uses_imagemath(source: str) -> bool:
    if _OPERATORS.search(source):
        return True
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return "ImageMath" in source
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("PIL"):
            if node.module == "PIL.ImageMath" or any(a.name == "ImageMath" for a in node.names):
                return True
        if isinstance(node, ast.Import) and any(
            a.name.startswith("PIL.ImageMath") for a in node.names
        ):
            return True
        if isinstance(node, ast.Attribute) and node.attr == "ImageMath":
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if "PIL.ImageMath" in node.value or node.value == "ImageMath":
                return True
    return False


def _waiver_active() -> bool:
    data = json.loads((ROOT / "config/security_exceptions.json").read_text(encoding="utf-8"))
    items = (
        data if isinstance(data, list) else next(v for v in data.values() if isinstance(v, list))
    )
    return any(item.get("id") == WAIVER for item in items)


def test_no_python_file_uses_pillow_imagemath_while_the_waiver_stands():
    if not _waiver_active():
        pytest.skip("waiver removed: the ImageMath restriction no longer applies")
    this = Path(__file__).resolve()
    users = [
        str(p.relative_to(ROOT))
        for p in _python_files()
        if p.resolve() != this and _uses_imagemath(p.read_text(encoding="utf-8", errors="ignore"))
    ]
    assert not users, f"{WAIVER} is waived only while ImageMath is unused; used in: {users}"


@pytest.mark.parametrize(
    "source",
    [
        "from PIL import ImageMath",
        "from PIL import Image, ImageMath as M",
        "import PIL.ImageMath",
        "from PIL.ImageMath import lambda_eval",
        "import PIL\nPIL.ImageMath.eval('a+b', a=1, b=2)",
        "import importlib\nimportlib.import_module('PIL.ImageMath')",
        "from PIL import _imagingmath",
        "lambda_eval(f, x=i)",
        "M.unsafe_eval('a / b', a=i, b=j)",
    ],
)
def test_the_detector_sees_each_way_of_reaching_imagemath(source):
    assert _uses_imagemath(source)


def test_the_detector_ignores_other_pillow_modules():
    assert not _uses_imagemath("from PIL import Image, ImageOps\nImage.open('x').convert('L')")
    assert not _uses_imagemath("imagemath_notes = 1\nMyImageMathHelper()")
