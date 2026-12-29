"""Restrict already-approved field references to measured pilot scopes.

Runs on the trusted release host with the exact approval manifest shipped to the
advisor. A reviewer controls the private input directory and publication. This
tool cannot authenticate a human, approve sources, enable generation or deploy.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.runtime.advisor_retrieval_quality import measure  # noqa: E402
from shared.ai import rag_rollout as gate  # noqa: E402
from shared.ai import reference_approvals as reviews  # noqa: E402
from shared.ai.structured_advisory import digest  # noqa: E402


def prepare(judgments, observations, transport, approvals, window, now):
    """Recompute eligibility and quality from private captures, never a green status flag alone."""
    if not approvals:
        raise ValueError("reviewed_approvals_required")
    scope = judgments["scope"]
    if set(scope) != set(gate.SCOPES) or any(v == "*" for v in scope.values()):
        raise ValueError("explicit_scope_required")
    measured = measure(judgments, observations, approvals, transport)
    if (
        measured["status"] != "MEASURED"
        or not measured["transport_matched"]
        or measured["citation_precision"] != 1
        or not measured["supported_citations"]
    ):
        raise ValueError("field_measurement_missing")
    when = transport["observed_at_unix"]
    if (
        type(when) is not int
        or type(window) is not int
        or not 1 <= window <= gate.MAX_SECONDS
        or not when <= now < when + window
        or transport["readiness"]["operational"] is not True
    ):
        raise ValueError("fresh_readiness_required")
    profiles = {
        check["evidence"]["profile_sha256"]
        for result in transport["transport"]
        for check in result["checks"]
        if check["name"] == "rag_hybrid_query"
    }
    if len(profiles) != 1 or not all(map(gate.sha, profiles)):
        raise ValueError("single_profile_required")
    profile = profiles.pop()
    accepted = set()
    end = when + window
    for capture in observations["queries"]:
        if capture["search"]["profile_sha256"] != profile:
            raise ValueError("profile_changed")
        observed = {gate.excerpt_id(row) for row in capture["search"]["annotations"]}
        for citation in capture["advisor"]["annotations"]["rag"]:
            ref = gate.excerpt_id(citation)
            if ref not in observed:
                raise ValueError("citation_provenance_changed")
            approval = approvals[citation["content_digest"], citation["source_revision"]]
            expiry = datetime.fromisoformat(approval["valid_until"]).replace(tzinfo=UTC)
            end = min(end, int(expiry.timestamp()) + 86400)
            accepted.add(ref)
    return digest(scope), {
        "profile": profile,
        "approvals": gate.approvals_id(approvals),
        "capture": digest([judgments, observations, transport]),
        "start": when,
        "end": end,
        "excerpts": sorted(accepted),
    }


def change(path, stage, prepared=None, *, reader_gid=None, withdraw_key=None):
    """Use one writer lock and atomic replace. Shadow doubles as emergency withdrawal."""
    path = Path(path)
    if reader_gid is not None and (
        type(reader_gid) is not int or reader_gid < 0 or stage != "shadow"
    ):
        raise ValueError("reader_group_requires_shadow")
    if (stage == "withdraw") != (withdraw_key is not None):
        raise ValueError("scope_digest_required_only_for_withdrawal")
    lock_path = path.with_suffix(path.suffix + ".lock")
    flags = os.O_WRONLY | os.O_NONBLOCK | os.O_CREAT | os.O_NOFOLLOW
    with os.fdopen(os.open(lock_path, flags, 0o600), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = {"schema": gate.SCHEMA, "stage": "shadow", "entries": {}}
        if path.is_symlink():
            raise ValueError("regular_ledger_required")
        if stage == "shadow" and path.exists():
            gate.read(path)  # Do not replace an unrelated config or evidence file.
        if stage == "withdraw":
            record = gate.read(path)
            if not gate.sha(withdraw_key) or withdraw_key not in record["entries"]:
                raise ValueError("unknown_field")
            del record["entries"][withdraw_key]
            remaining = len(record["entries"])
            record["stage"] = (
                "shadow" if not remaining else ("pilot" if remaining == 1 else "expanded")
            )
        elif stage != "shadow":
            record = gate.read(path)
            key, entry = prepared
            if not entry["start"] <= time.time() < entry["end"]:
                raise ValueError("expired_receipt")
            if stage == "pilot":
                if record["stage"] != "shadow":
                    raise ValueError("shadow_required")
            elif stage == "expanded":
                if record["stage"] == "shadow" or key in record["entries"]:
                    raise ValueError("independent_scope_required")
                for existing in record["entries"].values():
                    if (
                        any(existing[k] != entry[k] for k in ("profile", "approvals"))
                        or not existing["start"] <= time.time() < existing["end"]
                    ):
                        raise ValueError("pilot_stale_or_changed")
            else:
                raise ValueError("unknown_stage")
            record["entries"][key] = entry
            record["stage"] = stage
        encoded = json.dumps(gate.validate(record), sort_keys=True).encode()
        if len(encoded) > gate.MAX_BYTES:
            raise ValueError("too_many_entries")
        if path.exists() and reader_gid is None:
            previous = path.stat()
            if previous.st_mode & 0o040:
                reader_gid = previous.st_gid
        # NamedTemporaryFile defaults to 0600. Retain a deliberate reader group
        # across atomic updates, including an emergency withdrawal.
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp_path = Path(tmp.name)
            try:
                tmp.write(encoded)
                tmp.flush()
                if reader_gid is not None:
                    os.fchown(tmp.fileno(), -1, reader_gid)
                    os.fchmod(tmp.fileno(), 0o640)
                os.fsync(tmp.fileno())
                os.replace(tmp_path, path)
            finally:
                tmp_path.unlink(missing_ok=True)
        result = {
            "stage": record["stage"],
            "fields": len(record["entries"]),
            "sha256": gate.digest(record),
        }
        if stage in {"pilot", "expanded"}:
            result["scope_digest"] = key
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("shadow", "pilot", "expanded", "withdraw"))
    parser.add_argument("--ledger", required=True, type=Path)
    for name in ("judgments", "observations", "transport"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--window-hours", type=int, choices=range(1, 25), default=1)
    parser.add_argument(
        "--reader-gid", type=int, help="Dedicated read-only service group, set during shadow"
    )
    parser.add_argument(
        "--scope-digest", help="Opaque field scope returned at promotion, for selective withdrawal"
    )
    args = parser.parse_args(argv)
    try:
        prepared = None
        if args.stage in {"pilot", "expanded"}:
            inputs = [
                json.loads(path.read_bytes(), object_pairs_hook=gate.unique)
                for path in (args.judgments, args.observations, args.transport)
            ]
            prepared = prepare(
                *inputs, reviews.shipped_approvals(), args.window_hours * 3600, time.time()
            )
        result = change(
            args.ledger,
            args.stage,
            prepared,
            reader_gid=args.reader_gid,
            withdraw_key=args.scope_digest,
        )
    except (
        AttributeError,
        KeyError,
        IndexError,
        TypeError,
        OverflowError,
        RecursionError,
        OSError,
        ValueError,
    ):
        print(
            json.dumps(
                {"status": "HOLD", "reason": "unverified_release_inputs_or_invalid_transition"}
            )
        )
        return 3
    print(json.dumps({"status": "WRITTEN", "authority_promotion": False, **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
