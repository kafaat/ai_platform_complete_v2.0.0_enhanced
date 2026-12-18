import runpy
import sys
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

pytestmark = pytest.mark.unit

MODULE = Path(__file__).resolve().parents[1] / "services/sahool-platform/api/weather_automation.py"
weather = runpy.run_path(str(MODULE))
A = (15.12311, 44.45612)
B = (15.12286, 44.45576)
CELL = (15.123, 44.456)


class SharedCellPrivacy(unittest.IsolatedAsyncioTestCase):
    def check_cell(self, service):
        for point in (A, B):
            entry = service.get_cached(*point)
            response = entry.to_dict()
            self.assertEqual((response["lat"], response["lon"]), CELL)
            self.assertEqual(response["data"]["temperature_c"], 27)
            self.assertNotIn("field_id", response["data"])
        self.assertIsNone(service.get_cached(15.125, 44.456))

    async def test_refresh_in_either_registration_order(self):
        reading = SimpleNamespace(
            temperature_c=27,
            humidity_pct=40,
            wind_speed_ms=2,
            precipitation_mm=0,
            cloud_cover_pct=10,
            weather_code=0,
            timestamp=None,
        )
        client = SimpleNamespace(
            current_reading=AsyncMock(return_value=reading), describe_weather_ar=str
        )
        with patch.dict(sys.modules, {"api.weather_service_client": client}):
            for points in ((A, B), (B, A)):
                service = weather["WeatherAutomation"]()
                for index, point in enumerate(points):
                    service.register_location(*point, field_id=f"field-{index}")
                self.assertEqual((await service.refresh_all())["refreshed"], 1)
                self.check_cell(service)

    async def test_reload_with_either_selected_registration(self):
        for lat, lon in (A, B):
            row = dict(
                lat=lat,
                lon=lon,
                field_id="private",
                fetched_epoch=100,
                data_json={"temperature_c": 27, "field_id": "legacy"},
            )

            @asynccontextmanager
            async def acquire(row=row):
                yield SimpleNamespace(fetch=AsyncMock(return_value=[row]))

            service = weather["WeatherAutomation"]()
            service.set_pool(SimpleNamespace(acquire=acquire))
            await service.load_from_db()
            self.check_cell(service)
