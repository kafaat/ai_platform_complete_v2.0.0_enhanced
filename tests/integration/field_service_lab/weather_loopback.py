"""Local TCP server for BFF acceptance. No real provider, shared cache or tokens."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
HOST = "127.0.0.1"
PORT = 32798


def serve():
    import uvicorn
    from field_weather import synthetic_transport

    # Set this before importing weather-service. The cache and provider read the
    # environment at import time. Never put synthetic data in a shared Redis DB.
    os.environ.update(
        REDIS_URL="",
        WEATHER_REDIS_URL="",
        SAHOOL_AGENT_TOKEN="",
        OPEN_METEO_API_KEY="",
        OPEN_METEO_COMMERCIAL_MODE="0",
        OPEN_METEO_FORECAST_URL="https://api.open-meteo.com/v1/forecast",
        OPEN_METEO_ARCHIVE_URL="https://archive-api.open-meteo.com/v1/archive",
    )
    sys.path[:0] = [str(ROOT / "services" / "weather-service"), str(ROOT)]
    with synthetic_transport():
        from main import app

        uvicorn.run(
            app,
            host=HOST,
            port=PORT,
            access_log=False,
            proxy_headers=False,
            workers=1,
            headers=[("X-Sahool-Weather-Lab", "synthetic")],
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--serve",
        action="store_true",
        required=True,
        help=f"Start the synthetic weather service only on {HOST}:{PORT}",
    )
    parser.parse_args()
    serve()
