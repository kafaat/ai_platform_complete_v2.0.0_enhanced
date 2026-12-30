"""The application log must not publish the storage SDK's wire trace."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("http_level", ["DEBUG", "WARNING"])
def test_storage_debug_is_private_to_the_sdk_handler(http_level):
    # Running the actual setup in a subprocess keeps pytest's own root handlers intact.
    probe = """
import io
import logging
from shared.logging_config import setup_logging

wire = logging.getLogger("botocore.endpoint")
separate = io.StringIO()
wire.addHandler(logging.StreamHandler(separate))
before = wire.level
app = setup_logging("raster-service", "DEBUG")
wire.debug("Authorization: %s", "synthetic-private")
logging.getLogger("botocore.parsers").debug("Response body: %r", b"synthetic-private")
logging.getLogger("s3transfer.tasks").debug("request %s", "synthetic-private")
logging.getLogger("boto3").debug("arguments %s", "synthetic-private")
wire.info("endpoint status")
wire.warning("retry budget exhausted")
logging.getLogger("botocore_metrics").debug("application metric")
app.debug("application debug")
assert wire.level == before
assert "synthetic-private" in separate.getvalue()
"""
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root), "HTTPX_LOG_LEVEL": http_level},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    assert "synthetic-private" not in result.stdout + result.stderr
    for visible in (
        "endpoint status",
        "retry budget exhausted",
        "application metric",
        "application debug",
    ):
        assert visible in result.stdout
