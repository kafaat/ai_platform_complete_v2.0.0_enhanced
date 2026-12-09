#!/usr/bin/env python3
"""Validate producer-owned PATH-3 transport data before writing in a signer job.

This checks archive structure and internal checksum consistency. It does not
establish measurement authenticity or replace independent image/attestation
verification. Archive contents are never executed or passed to shell tools.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import stat
import sys
import tarfile
import zlib
from contextlib import ExitStack
from pathlib import Path

MAX_ENTRIES = 128
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_TOTAL_BYTES = 100 * 1024 * 1024
# Bound decompression and metadata/padding as well as exposed regular files.
MAX_ARCHIVE_BYTES = MAX_TOTAL_BYTES + 2 * 1024 * 1024
EVIDENCE_PREFIX = "runtime-verification/functional_evidence/"
CHECKSUMS = EVIDENCE_PREFIX + "FUNCTIONAL_EVIDENCE_CHECKSUMS.sha256"
DEPLOYMENT = "runtime-verification/generated/functional_deployment_manifest.json"
IMAGES = "runtime-verification/transport/runtime-image-manifest.json"
REQUIRED_FILES = {CHECKSUMS, DEPLOYMENT, IMAGES}
DIRECTORIES = {
    "runtime-verification",
    "runtime-verification/functional_evidence",
    "runtime-verification/generated",
    "runtime-verification/transport",
}
EVIDENCE_NAME = re.compile(
    r"runtime-verification/functional_evidence/[A-Za-z0-9][A-Za-z0-9_.-]*\.json\Z"
)
CHECKSUM_LINE = re.compile(r"([0-9a-f]{64}) [ *](.+)\Z")
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class BundleError(ValueError):
    """A bounded, non-sensitive diagnostic safe to print in workflow logs."""


def _member_name(member: tarfile.TarInfo) -> str:
    name = member.name
    if not name or "\\" in name or "\x00" in name or name.startswith("/"):
        raise BundleError("unsafe_member_path")
    if member.isdir() and name.endswith("/"):
        name = name[:-1]
    parts = name.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise BundleError("noncanonical_member_path")
    if len(name) > 512 or any(len(part) > 255 for part in parts):
        raise BundleError("member_path_length_limit")
    return name


def _decompressed_archive(bundle: Path) -> bytes:
    try:
        with bundle.open("rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ARCHIVE_BYTES:
                raise BundleError("archive_input_size_or_type")
            with gzip.GzipFile(fileobj=source, mode="rb") as compressed:
                raw = compressed.read(MAX_ARCHIVE_BYTES + 1)
    except (OSError, EOFError, zlib.error) as error:
        raise BundleError("invalid_gzip_archive") from error
    if len(raw) > MAX_ARCHIVE_BYTES:
        raise BundleError("expanded_archive_limit")
    return raw


def _read_members(bundle: Path) -> dict[str, bytes]:
    raw = _decompressed_archive(bundle)
    files: dict[str, bytes] = {}
    seen: set[str] = set()
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            for index, member in enumerate(archive, start=1):
                if index > MAX_ENTRIES:
                    raise BundleError("archive_entry_limit")
                name = _member_name(member)
                if name in seen:
                    raise BundleError("duplicate_archive_member")
                seen.add(name)
                if member.isdir():
                    if name not in DIRECTORIES or member.size != 0:
                        raise BundleError("directory_outside_allowlist")
                    continue
                if member.type not in {tarfile.REGTYPE, tarfile.AREGTYPE} or member.issparse():
                    raise BundleError("links_or_special_members_forbidden")
                if name not in REQUIRED_FILES and EVIDENCE_NAME.fullmatch(name) is None:
                    raise BundleError("file_outside_allowlist")
                if not 0 <= member.size <= MAX_FILE_BYTES:
                    raise BundleError("individual_file_limit")
                total += member.size
                if total > MAX_TOTAL_BYTES:
                    raise BundleError("total_file_limit")
                stream = archive.extractfile(member)
                if stream is None:
                    raise BundleError("missing_regular_file_data")
                with stream:
                    body = stream.read(member.size + 1)
                if len(body) != member.size:
                    raise BundleError("truncated_regular_file")
                files[name] = body
            # Do not silently accept a second archive after the first end marker.
            if len(raw) - archive.offset < 1024 or any(raw[archive.offset :]):
                raise BundleError("invalid_archive_trailer")
    except (tarfile.TarError, OSError, EOFError, RecursionError) as error:
        raise BundleError("invalid_tar_archive") from error
    if not REQUIRED_FILES.issubset(files):
        raise BundleError("missing_transport_file")
    return files


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise BundleError("duplicate_json_key")
        result[key] = value
    return result


def _reject_non_finite(_: str) -> object:
    raise BundleError("non_finite_json_value")


def _validate_json_and_checksums(files: dict[str, bytes]) -> int:
    evidence = {name for name in files if EVIDENCE_NAME.fullmatch(name)}
    if not evidence:
        raise BundleError("empty_functional_evidence")
    for name, body in files.items():
        if name == CHECKSUMS:
            continue
        try:
            value = json.loads(
                body.decode("utf-8"),
                object_pairs_hook=_unique_object,
                parse_constant=_reject_non_finite,
            )
        except BundleError:
            raise
        except (ValueError, RecursionError) as error:
            raise BundleError("invalid_json_object") from error
        if not isinstance(value, dict):
            raise BundleError("json_member_must_be_object")
    try:
        checksum_text = files[CHECKSUMS].decode("ascii")
    except UnicodeError as error:
        raise BundleError("invalid_checksum_encoding") from error
    expected: dict[str, str] = {}
    for line in checksum_text.splitlines():
        match = CHECKSUM_LINE.fullmatch(line)
        if match is None:
            raise BundleError("invalid_checksum_record")
        digest, name = match.groups()
        if name not in evidence or name in expected:
            raise BundleError("checksum_path_set_mismatch")
        expected[name] = digest
    if set(expected) != evidence:
        raise BundleError("checksum_path_set_mismatch")
    for name, digest in expected.items():
        if hashlib.sha256(files[name]).hexdigest() != digest:
            raise BundleError("evidence_checksum_mismatch")
    return len(evidence)


def _open_destination_parent(destination: Path) -> tuple[int, str]:
    if ".." in destination.parts:
        raise BundleError("noncanonical_destination")
    absolute = destination.absolute()
    parts = absolute.parts[1:]
    if not parts:
        raise BundleError("destination_root_forbidden")
    current = os.open(absolute.anchor, DIRECTORY_FLAGS)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, DIRECTORY_FLAGS, dir_fd=current)
            os.close(current)
            current = next_fd
        return current, parts[-1]
    except BaseException:
        os.close(current)
        raise


def _check_destination(destination: Path) -> None:
    """Inspect without creating directories; no symlink ancestor is followed."""
    parent, leaf = _open_destination_parent(destination)
    try:
        try:
            info = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode):
            raise BundleError("destination_must_be_absent_or_empty_directory")
        child = os.open(leaf, DIRECTORY_FLAGS, dir_fd=parent)
        try:
            if os.listdir(child):
                raise BundleError("destination_not_empty")
        finally:
            os.close(child)
    finally:
        os.close(parent)


def _write_files(destination: Path, files: dict[str, bytes]) -> None:
    """Use directory descriptors and exclusive files; ignore all archive metadata."""
    with ExitStack() as cleanup:
        parent, leaf = _open_destination_parent(destination)
        cleanup.callback(os.close, parent)
        try:
            os.mkdir(leaf, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        root = os.open(leaf, DIRECTORY_FLAGS, dir_fd=parent)
        cleanup.callback(os.close, root)
        if os.listdir(root):
            raise BundleError("destination_not_empty")
        os.fchmod(root, 0o700)
        directories = {"": root}
        for name in sorted(DIRECTORIES, key=lambda item: (item.count("/"), item)):
            parent_name, _, basename = name.rpartition("/")
            parent_fd = directories[parent_name]
            os.mkdir(basename, 0o700, dir_fd=parent_fd)
            child = os.open(basename, DIRECTORY_FLAGS, dir_fd=parent_fd)
            cleanup.callback(os.close, child)
            directories[name] = child
        for name, body in sorted(files.items()):
            parent_name, _, basename = name.rpartition("/")
            descriptor = os.open(
                basename,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=directories[parent_name],
            )
            with os.fdopen(descriptor, "wb") as output:
                os.fchmod(output.fileno(), 0o600)
                output.write(body)


def extract_bundle(bundle: Path, destination: Path) -> tuple[int, int]:
    """Fully validate before writing. I/O failures can leave a partial new output."""
    try:
        _check_destination(destination)
        files = _read_members(bundle)
        evidence_count = _validate_json_and_checksums(files)
        # Recheck through descriptors after validation, including a concurrent change.
        _write_files(destination, files)
    except OSError as error:
        raise BundleError("destination_or_input_io_failure") from error
    return len(files), evidence_count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        files, evidence = extract_bundle(args.bundle, args.destination)
    except BundleError as error:
        print(f"bundle rejected: {error}", file=sys.stderr)
        return 1
    print(f"bundle_structure_verified files={files} evidence_files={evidence}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
