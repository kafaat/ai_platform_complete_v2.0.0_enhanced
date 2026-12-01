"""Readiness-gate regression tests; these do not run a GPU or a model."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.unit

_PATH = Path(__file__).resolve().parents[1] / "scripts/e2e/sam2_live_gpu_gate.py"
_SPEC = importlib.util.spec_from_file_location("sam2_live_gpu_gate_under_test", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
gate = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(gate)

DIGEST = "ab" * 32


class TestSAM2LiveGPUReadinessGate(unittest.TestCase):
    def setUp(self) -> None:
        self.ready = {
            "status": "ready",
            "service": "sam2-inference",
            "implemented_runtime": True,
            "model_loaded": True,
            "artifact_digest_verified": True,
            "artifact_digest": DIGEST,
        }
        self.health = {"status": "alive", "service": "sam2-inference"}

    def run_gate(
        self,
        *,
        ready_body: str | None = None,
        health_body: str | None = None,
        ready_status: int = 200,
        health_status: int = 200,
        expected_digest: str | None = DIGEST,
    ):
        responses = {
            "/healthz": (
                health_status,
                json.dumps(self.health) if health_body is None else health_body,
            ),
            "/readyz": (
                ready_status,
                json.dumps(self.ready) if ready_body is None else ready_body,
            ),
        }
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.dict(os.environ, {}, clear=False),
            patch.object(gate, "get", side_effect=responses.__getitem__) as get,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            if expected_digest is None:
                os.environ.pop("SAM2_CHECKPOINT_SHA256", None)
            else:
                os.environ["SAM2_CHECKPOINT_SHA256"] = expected_digest
            result = gate.main()
        return result, stdout.getvalue(), stderr.getvalue(), get.call_args_list

    def assert_rejected(self, **kwargs):
        result, stdout, stderr, calls = self.run_gate(**kwargs)
        self.assertEqual(result, 1)
        self.assertNotIn("PASS", stdout)
        self.assertIn("FAIL", stderr)
        return stdout, stderr, calls

    def test_accepts_verified_loaded_runtime_once_per_endpoint(self):
        result, stdout, stderr, calls = self.run_gate()
        self.assertEqual(result, 0)
        self.assertIn("PASS (readiness only)", stdout)
        self.assertEqual(stderr, "")
        self.assertEqual([call.args for call in calls], [("/healthz",), ("/readyz",)])

    def test_rejects_malformed_and_nonobject_json(self):
        for body in ("not-json", "", "{", "[]", "null", "true", '"ready"', "1"):
            for endpoint in ("ready_body", "health_body"):
                with self.subTest(body=body, endpoint=endpoint):
                    self.assert_rejected(**{endpoint: body})

    def test_rejects_non_200_status_even_with_valid_json(self):
        for status in (0, 204, 301, 401, 503):
            for endpoint in ("ready_status", "health_status"):
                with self.subTest(status=status, endpoint=endpoint):
                    self.assert_rejected(**{endpoint: status})

    def test_rejects_missing_or_wrong_service(self):
        for endpoint, valid in (("ready_body", self.ready), ("health_body", self.health)):
            for service in (None, "sam3-inference", "field-segmentation", True):
                payload = dict(valid)
                payload["service"] = service
                with self.subTest(endpoint=endpoint, service=service):
                    self.assert_rejected(**{endpoint: json.dumps(payload)})
            payload = dict(valid)
            del payload["service"]
            with self.subTest(endpoint=endpoint, missing=True):
                self.assert_rejected(**{endpoint: json.dumps(payload)})

    def test_requires_explicit_ready_and_alive_status(self):
        for endpoint, valid in (("ready_body", self.ready), ("health_body", self.health)):
            for status in (None, "degraded", "ok", True):
                payload = dict(valid)
                payload["status"] = status
                with self.subTest(endpoint=endpoint, status=status):
                    self.assert_rejected(**{endpoint: json.dumps(payload)})

    def test_requires_strict_true_for_each_readiness_flag(self):
        for field in ("implemented_runtime", "model_loaded", "artifact_digest_verified"):
            for value in (False, None, 1, 0, "true", "false", [], {}):
                payload = {**self.ready, field: value}
                with self.subTest(field=field, value=value):
                    self.assert_rejected(ready_body=json.dumps(payload))
            payload = dict(self.ready)
            del payload[field]
            with self.subTest(field=field, missing=True):
                self.assert_rejected(ready_body=json.dumps(payload))

    def test_requires_valid_trusted_digest_before_network(self):
        for digest in (None, "", " ", "a" * 63, "a" * 65, "g" * 64, "sha256:" + DIGEST):
            with self.subTest(digest=digest):
                _, _, calls = self.assert_rejected(expected_digest=digest)
                self.assertEqual(calls, [])

    def test_rejects_missing_malformed_or_wrong_artifact_digest(self):
        for digest in (None, "", True, "a" * 63, "g" * 64, "cd" * 32, " " + DIGEST):
            with self.subTest(digest=digest):
                self.assert_rejected(
                    ready_body=json.dumps({**self.ready, "artifact_digest": digest})
                )
        payload = dict(self.ready)
        del payload["artifact_digest"]
        self.assert_rejected(ready_body=json.dumps(payload))

    def test_accepts_hex_case_and_normalizes_expected_digest(self):
        result, _, _, _ = self.run_gate(
            expected_digest=" " + DIGEST.upper() + "\n",
            ready_body=json.dumps({**self.ready, "artifact_digest": DIGEST.upper()}),
        )
        self.assertEqual(result, 0)

    def test_does_not_echo_response_bodies(self):
        private_reason = "private-diagnostic-value"
        for ready_status in (200, 503):
            with self.subTest(ready_status=ready_status):
                _, stdout, stderr, _ = self.run_gate(
                    ready_status=ready_status,
                    ready_body=json.dumps({**self.ready, "reason": private_reason}),
                )
                self.assertNotIn(private_reason, stdout + stderr)

    def test_does_not_echo_url_or_transport_exception_details(self):
        private_url = "http://user:private-password@localhost:8080"
        private_detail = "private-transport-diagnostic"
        stderr = io.StringIO()
        with (
            patch.object(gate, "BASE", private_url),
            patch.object(
                gate.urllib.request,
                "urlopen",
                side_effect=urllib.error.URLError(private_detail),
            ),
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(gate.get("/readyz"), (0, ""))
        output = stderr.getvalue()
        self.assertNotIn(private_url, output)
        self.assertNotIn("private-password", output)
        self.assertNotIn(private_detail, output)
        self.assertIn("URLError", output)

    def test_keeps_the_http_status_of_an_error_response(self):
        private_url = "http://user:private-password@localhost:8080"
        stderr = io.StringIO()
        error = urllib.error.HTTPError(private_url + "/readyz", 503, "private-msg", {}, None)
        with (
            patch.object(gate, "BASE", private_url),
            patch.object(gate.urllib.request, "urlopen", side_effect=error),
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(gate.get("/readyz"), (503, ""))
        output = stderr.getvalue()
        self.assertIn("HTTP 503", output)
        self.assertNotIn("private-password", output)
        self.assertNotIn("private-msg", output)


if __name__ == "__main__":
    unittest.main()
