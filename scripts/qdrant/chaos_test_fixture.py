#!/usr/bin/env python3
"""Verify approved test snapshots and load them into the disposable CI Qdrant only."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

from snapshot_manager import Client, _multipart, sha256

FILES = {"legacy.snapshot", "profile.snapshot", "profile.json"}
LEGACY_COLLECTION = "sahool_agri_kb"


def verify(directory: Path, manifest_sha: str) -> str:
    control = directory / "fixture.json"
    if (
        control.is_symlink()
        or not 1 <= control.stat().st_size <= 16 * 1024
        or not re.fullmatch(r"[a-f0-9]{64}", manifest_sha)
        or sha256(control) != manifest_sha
    ):
        raise ValueError("unapproved fixture manifest")
    manifest = json.loads(control.read_text(encoding="utf-8"))
    hashes = manifest["sha256"]
    if manifest.get("scope") != "isolated_chaos_test" or set(hashes) != FILES:
        raise ValueError("incorrect fixture scope or layout")
    for name in sorted(FILES):
        item = directory / name
        limit = 1024**2 if name.endswith(".json") else 64 * 1024**2
        if (
            item.is_symlink()
            or not 1 <= item.stat().st_size <= limit
            or sha256(item) != hashes[name]
        ):
            raise ValueError(f"invalid fixture member: {name}")
    profile = json.loads((directory / "profile.json").read_text(encoding="utf-8"))
    collection = profile["target_collection"]
    if not re.fullmatch(r"sahool_rag_reindex_[A-Za-z0-9_-]+", collection):
        raise ValueError("invalid test profile target")
    return collection


def restore(directory: Path, profile_collection: str) -> None:
    if os.environ.get("SAHOOL_ENV") != "test" or not re.fullmatch(
        r"chaos-[0-9]+-[0-9]+", os.environ.get("CHAOS_PROJECT_NAME", "")
    ):
        raise ValueError("restore requires a disposable chaos stack")
    client = Client("http://sahool-qdrant:6333", os.environ["QDRANT_API_KEY"])
    listing, _ = client.call("GET", "/collections")
    existing = {row["name"] for row in listing["result"]["collections"]}
    if existing:
        raise ValueError("restore requires an empty Qdrant instance")
    for filename, collection in (
        ("legacy.snapshot", LEGACY_COLLECTION),
        ("profile.snapshot", profile_collection),
    ):
        body, boundary = _multipart(directory / filename)
        client.call(
            "POST",
            f"/collections/{collection}/snapshots/upload?priority=snapshot",
            body,
            {"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        info, _ = client.call("GET", f"/collections/{collection}")
        if (info["result"].get("points_count") or 0) <= 0:
            raise ValueError("restored test collection is empty")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["verify", "load"])
    parser.add_argument("directory", type=Path)
    parser.add_argument("manifest_sha")
    args = parser.parse_args()
    collection = verify(args.directory, args.manifest_sha)
    if args.command == "load":
        restore(args.directory, collection)
    print(collection)


if __name__ == "__main__":
    main()
