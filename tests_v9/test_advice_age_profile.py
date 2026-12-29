"""Owner-approved R3.6 durations at the existing signed receipt boundary."""

import os
from datetime import UTC, datetime, timedelta
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from shared.ai import advice_audit_receipt as receipt

pytestmark = pytest.mark.unit

AGE = "ADVICE_RECEIPT_MAX_AGE_SECONDS"

CASES = [
    ({"decision_type": "irrigation_plan"}, 24),
    ({"decision_type": "recommendation", "operation_type": "Fertigation"}, 24),
    ({"decision_type": "soil_execution", "action_type": "fertigation_pulse"}, 24),
    ({"operation_type": "fertilizer_application"}, 48),
    ({"operation_type": "crop_protection"}, 48),
    ({"decision_type": "other"}, 72),
    ({"decision_type": "recommendation", "category": "planning"}, 72),
    ({"decision_type": "weather_operation_plan"}, 168),
    ({"operation_type": "planning"}, 168),
    ({"stored": {"decision_type": "weather_operation_plan"}, "sent": {"action_type": "spray"}}, 48),
    ({"operation_type": "planning", "beside": {"action_type": "irrigation"}}, 24),
    ({"operation_type": "unknown"}, 24),
    ({}, 24),
]


def signed(now, age):
    stamp = receipt.signed_stamp(
        event_id=str(uuid4()),
        tenant_id=str(uuid4()),
        field_id="f",
        payload_hash="c" * 64,
        occurred_at=(now - age).isoformat(),
        advisory_validation_status="verified",
    )
    return {receipt.RECEIPT_ID_KEY: stamp["event_id"], receipt.RECEIPT_KEY: stamp}


def check(carrier, source):
    return receipt.check_stamped_receipt(
        carrier, tenant_id=carrier[receipt.RECEIPT_KEY]["tenant_id"], field_id="f", beside=source
    )


class ReceiptProfileTest(TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {AGE: "r3.6"})
        env.start()
        self.addCleanup(env.stop)
        key = Ed25519PrivateKey.generate()
        os.environ["ADVICE_RECEIPT_SIGNING_PRIVATE_KEY"] = key.private_bytes_raw().hex()
        os.environ["ADVICE_RECEIPT_VERIFY_PUBLIC_KEY"] = key.public_key().public_bytes_raw().hex()
        now = self.now = datetime.now(UTC)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        clock = patch.object(receipt, "datetime", Clock)
        clock.start()
        self.addCleanup(clock.stop)

    def test_signed_boundary(self):
        for source, hours in CASES:
            with self.subTest(source=source, hours=hours):
                age = timedelta(hours=hours)
                self.assertTrue(check(signed(self.now, age), source).cited)
                with self.assertRaisesRegex(receipt.AdviceReceiptRefused, "receipt_expired"):
                    check(signed(self.now, age + timedelta(seconds=1)), source)

    def test_profile_off_and_custom_limits_unchanged(self):
        del os.environ[AGE]
        self.assertEqual(receipt._age_limits(), {})
        os.environ[AGE] = "soil=101,irrigation=79,other=555"
        limits = receipt._age_limits()
        self.assertEqual(receipt._age_limit(limits, {"operation_type": "soil_execution"}), 101)
        self.assertEqual(receipt._age_limit(limits, {"operation_type": "fertigation"}), 79)
        self.assertEqual(
            receipt._age_limit(limits, {"decision_type": "weather_operation_plan"}), 555
        )
        os.environ[AGE] = "r3.6,other=555"
        with self.assertRaisesRegex(
            receipt.AdviceReceiptRefused, "receipt_age_configuration_unavailable"
        ):
            receipt._age_limits()

    def test_custom_fertigation_uses_the_shortest_applicable_limit(self):
        source = {"operation_type": "fertigation"}
        for configured, seconds in (
            ("soil=101,irrigation=79,other=555", 79),
            ("soil=79,irrigation=101,other=555", 79),
            ("soil=101,irrigation=79,fertigation=45,other=555", 45),
            ("soil=101,irrigation=79,fertigation=120,other=30", 79),
        ):
            with self.subTest(configured=configured):
                os.environ[AGE] = configured
                age = timedelta(seconds=seconds)
                self.assertTrue(check(signed(self.now, age), source).cited)
                with self.assertRaisesRegex(receipt.AdviceReceiptRefused, "receipt_expired"):
                    check(signed(self.now, age + timedelta(seconds=1)), source)
