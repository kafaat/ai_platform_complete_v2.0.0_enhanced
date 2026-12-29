#!/usr/bin/env python3
"""Compatibility command. Reconciliation runs as the soil-service operator job."""

import asyncio
import sys
from importlib import import_module
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_owner = import_module("services.soil-service.historical_reconciliation")
main = _owner.main
reconcile_soil_readings = _owner.reconcile_soil_readings
reconcile_device_telemetry = _owner.reconcile_device_telemetry
live_bridge_idempotency_key = _owner.live_bridge_idempotency_key
Stats = _owner.Stats
_TELEMETRY_COLUMNS = _owner._TELEMETRY_COLUMNS
_process_telemetry_row = _owner._process_telemetry_row

if __name__ == "__main__":
    asyncio.run(main())
