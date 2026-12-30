"""Keep each runtime's deploy trigger in step with the owner commands its image embeds.

Railway watches services/<runtime>/** and shared/**, while owner code lives under
another service. Regenerate and commit the affected runtime's owner_sources.sha256
when editing those files: python scripts/ci/embedded_writer_sources.py --write
This command has no network or deployment side effects.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = "docs/architecture/embedded_writer_commands.json"
FILENAME = "owner_sources.sha256"


def manifests(root: Path = ROOT) -> dict[Path, str]:
    by_runtime: dict[str, set[Path]] = defaultdict(set)
    for record in json.loads((root / CONTRACT).read_text(encoding="utf-8"))["records"]:
        runtime = record["runtime"]
        if not re.fullmatch(r"[a-z0-9_-]+", runtime):
            raise ValueError(f"Invalid service name {runtime!r}")
        for name in record["commands"]:
            path = (root / name).resolve()
            if (
                not path.is_relative_to(root / "services")
                or path.suffix != ".py"
                or not path.is_file()
            ):
                raise ValueError(f"Missing or invalid owner command {name!r}")
            by_runtime[runtime].add(path)
            # Packages are copied as a unit, including initializers and helpers
            # without their own SQL. Namespace folders contain separate files.
            if (path.parent / "__init__.py").is_file():
                by_runtime[runtime].update(path.parent.rglob("*.py"))
    return {
        root / "services" / runtime / FILENAME: "".join(
            f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.relative_to(root).as_posix()}\n"
            for path in sorted(paths)
        )
        for runtime, paths in sorted(by_runtime.items())
    }


def stale(root: Path = ROOT, *, write: bool = False) -> list[str]:
    expected = manifests(root)
    changes = []
    for path, contents in expected.items():
        if not path.is_file() or path.read_text(encoding="utf-8") != contents:
            if write:
                path.write_text(contents, encoding="utf-8")
            else:
                changes.append(path.relative_to(root).as_posix())
    for path in sorted((root / "services").glob(f"*/{FILENAME}")):
        if path not in expected:
            changes.append(f"obsolete: {path.relative_to(root).as_posix()}")
    return changes


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write", action="store_true", help="Refresh per-service command checksums"
    )
    errors = stale(write=parser.parse_args().write)
    for error in errors:
        print(error)
    if errors:
        raise SystemExit("Refresh owner_sources.sha256 with --write and remove any obsolete files")
