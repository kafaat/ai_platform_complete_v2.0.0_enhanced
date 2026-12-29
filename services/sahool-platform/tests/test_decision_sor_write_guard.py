"""DECISION-SOR-CUTOVER-WIRING-01 slice 1 — the decision-SoR write guard.

Verifies (a) the guard is a strict no-op while the platform is the authoritative
writer (default `platform_sor` and `shadow`), (b) it fails closed once the platform
is demoted to `decision_service_sor`, and (c) the guard is actually WIRED before the
platform's decision-SoR-row-creation writes in the HTTP router paths — so the
contract is no longer orphaned.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from api.decision_sor_mode import (
    DECISION_SOR_TABLES,
    PlatformDecisionWriteForbidden,
    assert_platform_may_write_decision_sor,
    get_platform_decision_sor_mode,
)

ROOT = Path(__file__).resolve().parents[3]
ROUTERS = ROOT / "services/sahool-platform/api/routers"

_CUTOVER_GATES = (
    "DECISION_SERVICE_SOR_ENABLED",
    "DECISION_SERVICE_MIGRATIONS_VERIFIED",
    "DECISION_SERVICE_BACKFILL_VERIFIED",
    "DECISION_SERVICE_TENANT_ISOLATION_VERIFIED",
    "DECISION_SERVICE_OUTBOX_VERIFIED",
    "DECISION_SERVICE_STAGING_CUTOVER_APPROVED",
    "DECISION_SERVICE_PRODUCTION_CUTOVER_APPROVED",
)


def _clear_mode_env(monkeypatch) -> None:
    monkeypatch.delenv("SAHOOL_DECISION_WRITE_MODE", raising=False)
    for gate in _CUTOVER_GATES:
        monkeypatch.delenv(gate, raising=False)


def test_guard_is_noop_in_default_platform_sor(monkeypatch):
    _clear_mode_env(monkeypatch)
    # Default (no env) → platform_sor → platform is authoritative → no raise.
    assert assert_platform_may_write_decision_sor("decision_record") is None


def test_guard_is_noop_in_shadow_mode(monkeypatch):
    _clear_mode_env(monkeypatch)
    monkeypatch.setenv("SAHOOL_DECISION_WRITE_MODE", "shadow")
    # Shadow still requires platform writes (+ mirror) → no raise.
    assert assert_platform_may_write_decision_sor("outcome_record") is None


def test_guard_fails_closed_once_platform_is_demoted(monkeypatch):
    _clear_mode_env(monkeypatch)
    monkeypatch.setenv("SAHOOL_DECISION_WRITE_MODE", "decision_service_sor")
    for gate in _CUTOVER_GATES:
        monkeypatch.setenv(gate, "true")
    with pytest.raises(PlatformDecisionWriteForbidden) as exc:
        assert_platform_may_write_decision_sor("decision_record")
    assert exc.value.table == "decision_record"
    assert exc.value.effective_mode == "decision_service_sor"


def test_demotion_needs_all_gates_so_a_missing_gate_keeps_the_guard_open(monkeypatch):
    _clear_mode_env(monkeypatch)
    monkeypatch.setenv("SAHOOL_DECISION_WRITE_MODE", "decision_service_sor")
    for gate in _CUTOVER_GATES[:-1]:  # one gate missing
        monkeypatch.setenv(gate, "true")
    # Incomplete cutover → falls back to platform_sor → guard stays a no-op.
    assert assert_platform_may_write_decision_sor("decision_record") is None


@pytest.mark.parametrize("missing_gate", _CUTOVER_GATES)
def test_platform_keeps_authority_until_every_cutover_gate_passes(monkeypatch, missing_gate):
    monkeypatch.setenv("SAHOOL_DECISION_WRITE_MODE", "decision_service_sor")
    for gate in _CUTOVER_GATES:
        monkeypatch.setenv(gate, "false" if gate == missing_gate else "true")

    mode = get_platform_decision_sor_mode()
    assert mode.platform_writes_required
    assert mode.effective_mode == "platform_sor"
    assert mode.missing_gates == (missing_gate,)


def test_sor_table_set_matches_decision_service_cutover_contract():
    cutover = (ROOT / "services/decision-service/cutover.py").read_text(encoding="utf-8")
    for table in DECISION_SOR_TABLES:
        assert f'"{table}"' in cutover, f"{table} missing from decision-service cutover contract"


# --- Wiring: every platform decision-SoR write must be preceded by the guard. ---
# Paths are relative to services/sahool-platform. Counts are the number of guard
# calls for that table that must appear in the file (slice 1: SoR-row creation in
# the HTTP routers; slice 2: the online_learning_updates
# worker write). decision_outbox_events is NOT platform-written (decision-service
# owns its own outbox), so there is nothing to guard for it here.
_GUARDED_SOR_WRITES = {
    "api/routers/decision_record.py": [("decision_record", 2), ("outcome_record", 1)],
    "api/routers/recommendations.py": [("recommendation_outcomes", 1)],
    "api/routers/weather.py": [("decision_record", 1)],
    "api/phase_runtime_store.py": [("online_learning_updates", 1)],
}

_PLATFORM = ROOT / "services/sahool-platform"


@pytest.mark.parametrize("relpath,expected", sorted(_GUARDED_SOR_WRITES.items()))
def test_platform_sor_writes_are_preceded_by_the_guard(relpath, expected):
    src = (_PLATFORM / relpath).read_text(encoding="utf-8")
    for table, count in expected:
        assert src.count(f'assert_platform_may_write_decision_sor("{table}")') >= count


@pytest.mark.parametrize("table", ["dispatch_decisions", "execution_ledger"])
def test_dispatch_history_is_read_only_in_every_platform_mode(table):
    src = (ROUTERS / "decision_dispatch.py").read_text(encoding="utf-8")
    assert re.search(rf"SELECT\s+.+?\s+FROM\s+{table}\b", src, re.IGNORECASE)
    # The queue and its ledger cannot be written even before the ownership cutover.
    writes = (
        rf"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|TRUNCATE(?:\s+TABLE)?)\s+(?:public\.)?{table}\b"
    )
    assert not re.search(writes, src, re.IGNORECASE)
