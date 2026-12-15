#!/usr/bin/env python3
"""Compatibility entry point for the canonical service/route inventory generator.

The former docs/backend snapshot is retired. All options, including the read-only
--check and --write-registry, are delegated to scripts/ci/generate_service_inventory.py.
This command no longer writes an independent inventory or classifies services.
"""

import runpy
from pathlib import Path

if __name__ == "__main__":
    runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "scripts/ci/generate_service_inventory.py"),
        run_name="__main__",
    )
