"""Read one historical decision + optional original ledger JSON per line from stdin.

No transport, publisher, device connection, queue access or database credentials.
The report never contains the historical command, recipients, or farm identifiers.
"""

import json
import sys
from pathlib import Path


def audit(item: dict) -> list[str]:
    from core.actuator_command import canonical_duration_payload
    from core.dispatch_executor import ExecutionStatus
    from core.dispatch_lifecycle import is_terminal, is_valid_exec_status
    from core.dispatch_notification import normalize_channel
    from core.execution_ledger_entry import compute_ledger_hash

    decision = item["decision"]
    status = decision["exec_status"]
    problems = []
    if not is_valid_exec_status(status):
        return ["invalid_status"]
    status = status.strip().lower()
    if not is_terminal(status):
        problems.append("unresolved_at_retirement")
    command = decision.get("command")
    if status == ExecutionStatus.NOT_EXECUTED.value and command:
        problems.append("unexpected_command")
    if command:
        try:
            canonical_duration_payload(command.get("payload"))
        except ValueError:
            problems.append("duration_conflict")
    entry = item.get("ledger")
    if entry is None:
        if status == "executed":
            problems.append("missing_receipt")
        return problems
    if (
        entry["decision_id"] != decision["decision_id"]
        or entry["outcome"] != status
        or status not in ("executed", "failed")
        or entry.get("tenant_id") != decision.get("tenant_id")
    ):
        problems.append("receipt_mismatch")
    channel = entry.get("channel")
    if channel and normalize_channel(channel) != channel:
        problems.append("unrecognized_channel")
    digest = compute_ledger_hash(
        entry["decision_id"], entry["outcome"], entry["recorded_at"], entry.get("detail")
    )
    if digest != entry.get("content_hash"):
        problems.append("receipt_digest_mismatch")
    return problems


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(root / "services/sahool-platform"), str(root)]
    count = failed = 0
    for count, line in enumerate(sys.stdin, start=1):
        try:
            problems = audit(json.loads(line))
        except (AttributeError, TypeError, KeyError, ValueError, OverflowError):
            problems = ["invalid_record"]
        if problems:
            failed += 1
            print(json.dumps({"line": count, "findings": problems}))
    print(json.dumps({"rows": count, "flagged": failed}))
    return int(bool(failed) or not count)


if __name__ == "__main__":
    raise SystemExit(main())
