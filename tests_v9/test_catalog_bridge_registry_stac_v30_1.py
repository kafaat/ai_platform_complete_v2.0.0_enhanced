"""حارس: جسر الكتالوج raster_assets→raster_registry (FINDING-008) + استمرار STAC (FINDING-009).

كلا الجدولَين (raster_registry/stac_item_registry، v114) كانا يفتقدان كاتباً من الأنبوب
فيبقى كتالوج GIS فارغاً. يؤكّد وجود دالّتَي الإدراج بـON CONFLICT الصحيح + ضبط المستأجِر،
تحويل درجة الجودة إلى int[0,100]، وربط الجسر في مسار الأصل وbackfill.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[1]
DB_PERSIST = REPO / "services" / "raster-service" / "db_persist.py"
RASTER_MAIN = REPO / "services" / "raster-service" / "main.py"
# التفكيك (phase-4): جسر الكتالوج في مسار الأصل انتقل من main.py إلى
# raster_asset_persistence.py (main يعيد تصدير persist_raster_asset فقط).
RASTER_PERSIST = REPO / "services" / "raster-service" / "raster_asset_persistence.py"
FIELDS = REPO / "services" / "raster-service" / "routers" / "fields.py"


@pytest.fixture
def isolated_raster_imports():
    """Do not leave generic service module names in the shared unit-test interpreter."""
    previous = dict(sys.modules)
    yield
    raster_root = str(FIELDS.parent.parent) + "/"
    for name, module in tuple(sys.modules.items()):
        if name not in previous and str(getattr(module, "__file__", "")).startswith(raster_root):
            sys.modules.pop(name, None)


def _load_db_persist():
    sys.modules.setdefault("asyncpg", types.ModuleType("asyncpg"))
    spec = importlib.util.spec_from_file_location("raster_db_persist_cat", DB_PERSIST)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_bridge_functions_exist_with_conflict_and_tenant() -> None:
    src = DB_PERSIST.read_text(encoding="utf-8")
    assert "async def insert_raster_registry_entry" in src
    assert "async def insert_stac_item" in src
    # ON CONFLICT على المفاتيح الفريدة الصحيحة (v114).
    assert "ON CONFLICT (tenant_id, field_id, product_date, index_type, cog_url)" in src
    assert 'imagery = import_module("services.sahool-platform.api.raster_service_client")' in src
    owner = (REPO / "services/sahool-platform/api/raster_service_client.py").read_text(
        encoding="utf-8"
    )
    record = owner.split("async def record_scene(", 1)[1].split("\nasync def ", 1)[0]
    assert "INSERT INTO stac_item_registry" in record
    assert "ON CONFLICT (tenant_id, scene_id)" in record
    # Both entry points must set the tenant on the connection used for the write.
    stac = src.split("async def insert_stac_item(", 1)[1].split("\nasync def ", 1)[0]
    registry = src.split("async def upsert_raster_registry_entry(", 1)[1].split("\nasync def ", 1)[
        0
    ]
    assert "set_config('app.current_tenant'" in registry
    assert stac.index("set_config('app.current_tenant'") < stac.index("await imagery.record_scene(")
    assert "await imagery.record_scene( conn, str(tenant_id), scene_id," in " ".join(stac.split())


def test_quality_score_clamped_to_0_100() -> None:
    mod = _load_db_persist()
    assert mod._clamp_score_0_100(0.72) == 72, "0..1 يُضرب في 100"
    assert mod._clamp_score_0_100(85) == 85, "0..100 كما هي"
    assert mod._clamp_score_0_100(250) == 100, "يُقصَر أعلى 100"
    assert mod._clamp_score_0_100(-5) == 0, "يُقصَر أدنى 0"
    assert mod._clamp_score_0_100(None) is None, "None لا يُخترَع"


def test_registry_bridge_wired_in_asset_persist() -> None:
    src = (
        RASTER_MAIN.read_text(encoding="utf-8") + "\n" + RASTER_PERSIST.read_text(encoding="utf-8")
    )
    joined = " ".join(src.split())
    assert "db_persist.insert_raster_registry_entry(" in joined, "الجسر غير موصول بمسار الأصل"
    # لا نجسر أصلاً غير قابل للخدمة (file://).
    assert 'not str(cog_url).startswith("file://")' in joined


@pytest.mark.parametrize(
    "scene_collection, radiometry_collection, expected",
    [
        ("sentinel-2-c1-l2a", "sentinel-2-l2a", "sentinel-2-c1-l2a"),
        (None, "sentinel-2-c1-l2a", "sentinel-2-c1-l2a"),
        (None, None, "sentinel-2-l2a"),
    ],
)
def test_stac_persistence_wired_in_backfill(
    monkeypatch, isolated_raster_imports, scene_collection, radiometry_collection, expected
) -> None:
    src = FIELDS.read_text(encoding="utf-8")
    assert "async def _persist_selected_stac_scenes" in src
    assert "db_persist.insert_stac_item(" in src
    # يُجدوَل كمهمّة خلفيّة (لا يؤخّر ردّ backfill).
    joined = " ".join(src.split())
    assert "background_tasks.add_task( _persist_selected_stac_scenes" in joined, (
        "استمرار STAC يجب أن يُجدوَل كمهمّة خلفيّة"
    )
    # Persist the actual scene collection; do not relabel C1 or CDSE as a global default.
    import asyncio

    monkeypatch.syspath_prepend(str(FIELDS.parent.parent))
    import db_persist

    spec = importlib.util.spec_from_file_location("catalog_bridge_fields", FIELDS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    captured = []

    async def insert(**kwargs):
        captured.append(kwargs)
        return True

    monkeypatch.setattr(db_persist, "insert_stac_item", insert)
    scene = {
        "item_id": "scene-collection",
        "collection": scene_collection,
        "radiometry_context": {"collection": radiometry_collection},
    }
    asyncio.run(module._persist_selected_stac_scenes("tenant-collection", [scene, {}]))
    assert len(captured) == 1
    assert captured[0]["collection"] == expected
    assert captured[0]["tenant_id"] == "tenant-collection"
    assert captured[0]["scene_id"] == "scene-collection"
    assert captured[0]["raw_item"] == scene
