"""Stage C — توجيه التوصيات عبر الحالة القانونيّة الموحّدة (Canonical Field State).

يثبّت أنّ نقطة /api/v1/fields/{id}/recommendations تمرّر قرارها عبر field_state:
تستدعي recompute_field_state وتُرفِق field_state + requires_review بالاستجابة
(مصدر حقيقة واحد يحكم: تلقائيّ أم مراجعة بشريّة). فحص تعاقُد على المصدر + تسجيل
النقطة — متّسق مع نمط اختبارات المنصّة؛ سلوك حساب الحالة يغطّيه اختبار الإسقاط.
"""

from __future__ import annotations

import ast
import os
import re
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit  # CI يشغّل -m unit؛ بلا الوسم لا يُنفَّذ

ROOT = os.path.join(os.path.dirname(__file__), "..")
CORE = os.path.join(ROOT, "services/sahool-platform")
MAIN = os.path.join(CORE, "api", "main.py")
ROUTERS = os.path.join(CORE, "api", "routers")


@pytest.fixture(scope="module")
def core_on_path():
    if CORE not in sys.path:
        sys.path.insert(0, CORE)
    pytest.importorskip("fastapi")


def _field_recommendations_src() -> str:
    # المعالِج قد يكون في main.py أو في وحدة routers بعد تفكيك monolith (P0).
    # نبحث في main.py أوّلاً ثمّ في كلّ ملفّات routers — يبقى فحص التعاقُد صحيحاً
    # أينما استقرّ المعالِج.
    sources = [MAIN]
    if os.path.isdir(ROUTERS):
        sources += [
            os.path.join(ROUTERS, f) for f in sorted(os.listdir(ROUTERS)) if f.endswith(".py")
        ]
    needle = "async def field_recommendations("
    for path in sources:
        with open(path, encoding="utf-8") as f:
            src = f.read()
        start = src.find(needle)
        if start == -1:
            continue
        # نهاية الجسم = أوّل تعريف مستوى-أعلى تالٍ بلا إزاحة: أيّ decorator (@…) أو
        # def/async def/class. (@\w أعمّ من @app. — يلتقط أيّ مزخرِف يُضاف لاحقاً.)
        nxt = re.search(r"\n(?:@\w|async def |def |class )", src[start + 1 :])
        end = (start + 1 + nxt.start()) if nxt else len(src)
        return src[start:end]
    raise AssertionError("لم يُعثر على المعالِج `field_recommendations` في main.py ولا في routers/")


def test_recommendations_route_through_canonical_state():
    body = _field_recommendations_src()
    # تمرّ عبر الحالة: تستدعي recompute_field_state وتُرفِق field_state + requires_review
    assert "recompute_field_state" in body, "التوصيات لا تستدعي recompute_field_state"
    assert '"field_state"' in body, "الاستجابة لا تُرفِق كتلة field_state"
    # نتحقّق من الربط في الاستجابة نفسها ومن بوّابة المراجعة في الدالة المستدعاة.
    handler = ast.parse(body).body[0]
    assert "from api.farm_recommendation_checks import field_review" in body
    response = handler.body[-1]
    assert isinstance(response, ast.Return) and isinstance(response.value, ast.Dict)
    # لا يجوز نسخ النتيجة ثم تجاوزها بمفتاح آخر أو توسعة قاموس آخر.
    expanded = []
    for key, value in zip(response.value.keys, response.value.values, strict=True):
        if key is None:
            expanded.append(ast.unparse(value))
        else:
            assert isinstance(key, ast.Constant)
            assert key.value not in {"requires_review", "farm_checks"}
    assert expanded == ["await field_review(user, field_id, field_state)"]

    source = (Path(CORE) / "api/farm_recommendation_checks.py").read_text(encoding="utf-8")
    review = next(
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "field_review"
    )
    result = review.body[-1]
    assert isinstance(result, ast.Return) and isinstance(result.value, ast.Dict)
    gates = [
        value
        for key, value in zip(result.value.keys, result.value.values, strict=True)
        if isinstance(key, ast.Constant) and key.value == "requires_review"
    ]
    assert len(gates) == 1
    expected = ast.parse(
        'field_state["execution_mode"] != "auto" or checks["requires_review"]', mode="eval"
    )
    assert ast.dump(gates[0]) == ast.dump(expected.body)


def test_recommendations_endpoint_registered(core_on_path):
    import api.main as m

    from conftest import registered_paths

    assert "/api/v1/fields/{field_id}/recommendations" in registered_paths(m.app)
