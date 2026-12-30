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


def _files_copied_by_name(root: Path, runtime: str, package: Path) -> set[Path] | None:
    """The files of a package that the runtime's image takes one by one.

    None when it takes the package as a unit, or when a line can't be read with certainty:
    hashing too much costs a needless deployment, too little hides a changed owner command.
    """
    dockerfile = root / "services" / runtime / "Dockerfile"
    if not dockerfile.is_file():
        return None
    raw = dockerfile.read_text(encoding="utf-8-sig")
    if re.search(r"^\s*#\s*escape\s*=", raw, re.MULTILINE | re.IGNORECASE):
        return None
    text = re.sub(r"^\s*#.*\n?", "", raw, flags=re.MULTILINE)
    # Docker skips blank lines inside a continued instruction, and two backslashes continue nothing.
    text = re.sub(r"(?<!\\)\\[ \t]*\n(?:[ \t]*\n)*", "", text)
    for mount in re.findall(r"--mount=(\S*)", text, re.IGNORECASE):
        options = [option.partition("=")[::2] for option in mount.lower().split(",")]
        # Without a type it is a bind of the build context; ``from`` names another source of files.
        kinds = [value for key, value in options if key == "type"]
        if kinds not in (["cache"], ["secret"], ["ssh"], ["tmpfs"]) or "from" in dict(options):
            return None
    named = set()
    for line in re.findall(r"^\s*(?:COPY|ADD)\s+(.+)$", text, re.MULTILINE | re.IGNORECASE):
        if re.search(r"--from=|[][*?$\"'<\\]", line, re.IGNORECASE):
            return None
        words = [word for word in line.split() if not word.startswith("--")]
        for source in words[:-1]:
            path = (root / source.lstrip("/")).resolve()
            if path == package or path in package.parents:
                return None
            if path.is_relative_to(package):
                named.update(path.rglob("*.py") if path.is_dir() else {path})
    return named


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
            # A package copied as a unit brings its initializers and helpers without
            # their own SQL. Namespace folders, and files the image copies by name, don't.
            if (path.parent / "__init__.py").is_file():
                named = _files_copied_by_name(root, runtime, path.parent)
                if named is None or path not in named:
                    named = set(path.parent.rglob("*.py"))
                by_runtime[runtime].update(named)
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
