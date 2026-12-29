#!/usr/bin/env python3
"""Qdrant collection snapshot backup, offline verification, and safe restore drill."""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import re
import secrets
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib import error, parse, request

DRILL_PREFIX = "sahool_restore_drill_"


class QdrantError(RuntimeError):
    pass


class Client:
    def __init__(self, url: str, api_key: str, timeout: int = 60):
        self.url = url.rstrip("/")
        self.headers = {"api-key": api_key} if api_key else {}
        self.timeout = timeout

    def call(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[dict, bytes]:
        req = request.Request(
            self.url + path, data=body, method=method, headers={**self.headers, **(headers or {})}
        )
        try:
            with request.urlopen(req, timeout=self.timeout) as response:
                raw = response.read()
                content_type = response.headers.get("content-type", "")
        except error.HTTPError as exc:
            raise QdrantError(f"Qdrant {method} {path} failed: HTTP {exc.code}") from exc
        if "json" in content_type:
            payload = json.loads(raw or b"{}")
            if payload.get("status") not in (None, "ok"):
                raise QdrantError(f"Qdrant returned non-ok status for {path}")
            return payload, raw
        return {}, raw


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _shape(info: dict) -> dict:
    """What a restore must reproduce besides the point count: vectors and payload indexes."""
    result = info.get("result", {})
    return {
        "vectors": result.get("config", {}).get("params", {}).get("vectors"),
        "payload_indexes": sorted(result.get("payload_schema") or {}),
    }


def backup(client: Client, destination: Path) -> dict:
    destination.mkdir(parents=True, exist_ok=True)
    if any(destination.iterdir()):
        raise QdrantError("start each backup in an empty directory")
    payload, _ = client.call("GET", "/collections")
    names = sorted(row["name"] for row in payload.get("result", {}).get("collections", []))
    if not names:
        raise QdrantError("no Qdrant collections found; refusing to create an empty backup")
    rows = []
    for name in names:
        safe_name = parse.quote(name, safe="")
        created, _ = client.call("POST", f"/collections/{safe_name}/snapshots")
        snapshot_name = created["result"]["name"]
        _, content = client.call(
            "GET", f"/collections/{safe_name}/snapshots/{parse.quote(snapshot_name, safe='')}"
        )
        clean_snapshot_name = Path(snapshot_name).name
        if not clean_snapshot_name or clean_snapshot_name != snapshot_name:
            raise QdrantError("Qdrant returned an unsafe snapshot filename")
        collection_ref = hashlib.sha256(name.encode()).hexdigest()[:16]
        output = destination / f"{collection_ref}--{clean_snapshot_name}"
        with output.open("xb") as stream:
            stream.write(content)
        info, _ = client.call("GET", f"/collections/{safe_name}")
        rows.append(
            {
                "collection": name,
                "snapshot_file": output.name,
                "size_bytes": len(content),
                "sha256": sha256(output),
                "points_count": info.get("result", {}).get("points_count"),
                "shape": _shape(info),
            }
        )
    manifest = {
        "schema_version": 1,
        "created_at_utc": datetime.now(UTC).isoformat(),
        "qdrant_url_redacted": parse.urlsplit(client.url).hostname,
        "snapshots": rows,
    }
    (destination / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    )
    verify(destination)
    return manifest


def verify(directory: Path) -> dict:
    manifest_path = directory / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise QdrantError("snapshot manifest missing")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema_version", 1) != 1:
        raise QdrantError("unknown manifest format")
    rows = manifest.get("snapshots")
    if not isinstance(rows, list) or not rows:
        raise QdrantError("snapshot manifest is empty")
    files, collections = set(), set()
    for row in rows:
        if not isinstance(row, dict):
            raise QdrantError("invalid snapshot entry")
        name = row.get("snapshot_file")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[a-zA-Z0-9_.-]+", name)
            or name in (".", "..", "manifest.json")
        ):
            raise QdrantError("unsafe snapshot filename in manifest")
        path = directory / name
        collection = row.get("collection")
        if (
            not isinstance(collection, str)
            or not collection.strip()
            or collection in collections
            or name in files
        ):
            raise QdrantError("missing or duplicate collection or snapshot file")
        files.add(name)
        collections.add(collection)
        size = row.get("size_bytes")
        if (
            type(size) is not int
            or size <= 0
            or path.is_symlink()
            or not path.is_file()
            or path.stat().st_size != size
        ):
            raise QdrantError(f"snapshot size mismatch: {name}")
        if sha256(path) != row.get("sha256"):
            raise QdrantError(f"snapshot digest mismatch: {name}")
    return manifest


def _multipart(path: Path) -> tuple[bytes, str]:
    boundary = "----sahool-" + secrets.token_hex(16)
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="snapshot"; '
        f'filename="{path.name}"\r\nContent-Type: {content_type}\r\n\r\n'
    ).encode()
    return head + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode(), boundary


def restore_drill(
    client: Client,
    directory: Path,
    evidence_path: Path,
    *,
    check_points: Callable[[Client, str], None] | None = None,
) -> dict:
    manifest = verify(directory)
    if any(
        type(r.get("points_count")) is not int or r["points_count"] < 0
        for r in manifest["snapshots"]
    ):
        raise QdrantError("restore requires a reference point count for each collection")
    evidence_rows = []
    for row in manifest["snapshots"]:
        source = row["collection"]
        target = (
            DRILL_PREFIX
            + hashlib.sha256(source.encode()).hexdigest()[:12]
            + "_"
            + secrets.token_hex(4)
        )
        if not target.startswith(DRILL_PREFIX):
            raise QdrantError("unsafe restore drill target")
        body, boundary = _multipart(directory / row["snapshot_file"])
        target_path = parse.quote(target, safe="")
        created = False
        try:
            client.call(
                "POST",
                f"/collections/{target_path}/snapshots/upload?priority=snapshot",
                body,
                {"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
            created = True
            restored, _ = client.call("GET", f"/collections/{target_path}")
            restored_count = restored.get("result", {}).get("points_count")
            expected_count = row.get("points_count")
            if type(restored_count) is not int or restored_count != expected_count:
                raise QdrantError(f"restore count mismatch for {source}")
            # Manifests written before DATA-06 carry no shape; they are checked on count only.
            if row.get("shape") is not None and _shape(restored) != row["shape"]:
                raise QdrantError(f"restore shape mismatch for {source}")
            if check_points is not None:
                check_points(client, target)
            evidence_rows.append(
                {
                    "source_collection": source,
                    "drill_collection": target,
                    "snapshot_sha256": row["sha256"],
                    "points_count": restored_count,
                    "shape_verified": row.get("shape") is not None,
                    "status": "verified",
                }
            )
        finally:
            # Only a deterministic, reserved drill prefix may ever be deleted.
            if created and target.startswith(DRILL_PREFIX):
                client.call("DELETE", f"/collections/{target_path}")
    evidence = {
        "schema_version": 1,
        "status": "verified",
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "drill_mode": "temporary_collection_non_destructive",
        # The host the bytes were restored into; compare with the manifest's source host to
        # tell a drill inside the source from one on an independent instance.
        "restore_target_host": parse.urlsplit(client.url).hostname,
        "source_host": manifest.get("qdrant_url_redacted"),
        "collections": evidence_rows,
    }
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    evidence_path.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")
    return evidence


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("backup", "verify", "restore-drill"))
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--url", default=os.getenv("QDRANT_URL", ""))
    parser.add_argument("--api-key", default=os.getenv("QDRANT_API_KEY", ""))
    parser.add_argument(
        "--evidence",
        type=Path,
        default=Path("certification/evidence/qdrant_restore_drill_summary.json"),
    )
    args = parser.parse_args()
    try:
        if args.command == "verify":
            result = verify(args.directory)
        else:
            if not args.url or not args.api_key:
                raise QdrantError("QDRANT_URL and QDRANT_API_KEY are required")
            client = Client(args.url, args.api_key)
            result = (
                backup(client, args.directory)
                if args.command == "backup"
                else restore_drill(client, args.directory, args.evidence)
            )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except (QdrantError, OSError, ValueError, KeyError) as exc:
        print(f"qdrant snapshot manager: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
