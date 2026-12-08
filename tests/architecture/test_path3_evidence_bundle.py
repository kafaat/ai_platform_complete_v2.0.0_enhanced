"""Exercise the untrusted producer archive at the trusted signer's write boundary."""

from __future__ import annotations

import hashlib
import io
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci/path3_evidence_bundle.py"
EVIDENCE = "runtime-verification/functional_evidence/"
CHECKSUMS = EVIDENCE + "FUNCTIONAL_EVIDENCE_CHECKSUMS.sha256"
DEPLOYMENT = "runtime-verification/generated/functional_deployment_manifest.json"
IMAGES = "runtime-verification/transport/runtime-image-manifest.json"
DIRECTORIES = [
    "runtime-verification/",
    EVIDENCE,
    "runtime-verification/generated/",
    "runtime-verification/transport/",
]


def bundle_files(evidence=None):
    evidence = (
        evidence
        if evidence is not None
        else {
            EVIDENCE + "soil.json": b'{"service":"soil-service","status":"pass"}\n',
            EVIDENCE + "weather.json": b'{"service":"weather-service","status":"pass"}\n',
        }
    )
    checksum_bytes = "".join(
        f"{hashlib.sha256(body).hexdigest()}  {name}\n" for name, body in sorted(evidence.items())
    ).encode("ascii")
    return {
        **evidence,
        CHECKSUMS: checksum_bytes,
        DEPLOYMENT: b'{"source_sha":"test-fixture","services":{}}\n',
        IMAGES: b'{"source_sha":"test-fixture","images":{}}\n',
    }


def make_bundle(path, files=None, *, extras=(), directories=True):
    files = bundle_files() if files is None else files
    with tarfile.open(path, "w:gz") as archive:
        if directories:
            for name in DIRECTORIES:
                info = tarfile.TarInfo(name)
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
        for name, body in files.items():
            info = tarfile.TarInfo(name)
            info.mode = 0o777
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
        for name, body, kind, linkname in extras:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.linkname = linkname
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    return path


def invoke(bundle, destination):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--bundle", str(bundle), "--destination", str(destination)],
        text=True,
        capture_output=True,
        check=False,
        encoding="utf-8",
    )


def assert_rejected(bundle, destination, *, existing=False):
    before = (
        sorted(p.relative_to(destination).as_posix() for p in destination.rglob("*"))
        if existing
        else []
    )
    result = invoke(bundle, destination)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "bundle rejected:" in result.stderr
    assert result.stdout == ""
    if existing:
        assert (
            sorted(p.relative_to(destination).as_posix() for p in destination.rglob("*")) == before
        )
    else:
        assert not destination.exists()
    return result


def test_valid_canonical_bundle_extracts_exact_bytes_without_archive_permissions(tmp_path):
    files = bundle_files()
    bundle = make_bundle(tmp_path / "bundle.tar.gz", files)
    destination = tmp_path / "verified"
    result = invoke(bundle, destination)
    assert result.returncode == 0, result.stderr
    actual = {
        p.relative_to(destination).as_posix(): p.read_bytes()
        for p in destination.rglob("*")
        if p.is_file()
    }
    assert actual == files
    assert all(stat.S_IMODE((destination / name).stat().st_mode) == 0o600 for name in files)
    assert "files=5" in result.stdout


def test_existing_empty_destination_is_supported(tmp_path):
    destination = tmp_path / "verified"
    destination.mkdir()
    result = invoke(make_bundle(tmp_path / "bundle.tar.gz"), destination)
    assert result.returncode == 0, result.stderr
    assert (destination / IMAGES).read_bytes() == bundle_files()[IMAGES]


@pytest.mark.parametrize(
    "name",
    [
        "../../scripts/ci/provenance_receipt.py",
        "/tmp/untrusted-path3-file.json",
        EVIDENCE + "../escape.json",
        EVIDENCE + "sub/evil.json",
        EVIDENCE + "evil\\payload.json",
        "./" + EVIDENCE + "soil.json",
        "runtime-verification//functional_evidence/soil.json",
    ],
)
def test_archive_path_traversal_and_noncanonical_names_never_write(tmp_path, name):
    bundle = make_bundle(tmp_path / "bundle.tar.gz", extras=[(name, b"{}", tarfile.REGTYPE, "")])
    assert_rejected(bundle, tmp_path / "verified")


@pytest.mark.parametrize(
    "kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE, tarfile.BLKTYPE]
)
def test_links_and_special_files_are_rejected(tmp_path, kind):
    bundle = make_bundle(
        tmp_path / "bundle.tar.gz", extras=[(EVIDENCE + "link.json", b"", kind, "../../scripts")]
    )
    assert_rejected(bundle, tmp_path / "verified")


def test_duplicate_members_are_rejected_before_any_write(tmp_path):
    bundle = make_bundle(
        tmp_path / "bundle.tar.gz", extras=[(EVIDENCE + "soil.json", b"{}", tarfile.REGTYPE, "")]
    )
    assert_rejected(bundle, tmp_path / "verified")


def test_file_outside_exact_archive_allowlist_is_rejected(tmp_path):
    bundle = make_bundle(
        tmp_path / "bundle.tar.gz",
        extras=[
            (
                "scripts/ci/prepare_attested_runtime_images.py",
                b"raise SystemExit(0)",
                tarfile.REGTYPE,
                "",
            )
        ],
    )
    assert_rejected(bundle, tmp_path / "verified")


@pytest.mark.parametrize("missing", [CHECKSUMS, DEPLOYMENT, IMAGES])
def test_required_transport_files_cannot_be_omitted(tmp_path, missing):
    files = bundle_files()
    del files[missing]
    assert_rejected(make_bundle(tmp_path / "bundle.tar.gz", files), tmp_path / "verified")


def test_empty_functional_evidence_is_rejected(tmp_path):
    assert_rejected(
        make_bundle(tmp_path / "bundle.tar.gz", bundle_files({})), tmp_path / "verified"
    )


@pytest.mark.parametrize("mutation", ["missing", "mismatch", "extra", "duplicate", "malformed"])
def test_checksum_records_must_equal_the_exact_evidence_set(tmp_path, mutation):
    files = bundle_files()
    rows = files[CHECKSUMS].decode("ascii").splitlines()
    original = list(rows)
    if mutation == "missing":
        rows.pop()
    elif mutation == "mismatch":
        rows[0] = "0" * 64 + rows[0][64:]
    elif mutation == "extra":
        rows.append("0" * 64 + "  ../../scripts/ci/provenance_receipt.py")
    elif mutation == "duplicate":
        rows.append(rows[0])
    else:
        rows[0] = "not-a-sha256-record"
    # UNENFORCED-REPORT-LIST-TEST-01: the test asserts in its own body that each
    # mutation altered the checksum records, not only through the rejection helper.
    assert rows != original, f"mutation {mutation!r} did not change the checksum records"
    files[CHECKSUMS] = ("\n".join(rows) + "\n").encode("ascii")
    assert_rejected(make_bundle(tmp_path / "bundle.tar.gz", files), tmp_path / "verified")


@pytest.mark.parametrize(
    "target,payload",
    [
        (EVIDENCE + "soil.json", b'{"private_value":"DO_NOT_LOG_THIS"'),
        (EVIDENCE + "soil.json", b"[]"),
        (DEPLOYMENT, b"null"),
        (IMAGES, b"[1,2]"),
        (IMAGES, b'{"duplicate":1,"duplicate":2}'),
        (IMAGES, b'{"non_finite":NaN}'),
    ],
)
def test_every_json_member_must_be_an_unambiguous_json_object(tmp_path, target, payload):
    files = bundle_files()
    files[target] = payload
    if target.startswith(EVIDENCE):
        evidence = {
            k: v for k, v in files.items() if k.startswith(EVIDENCE) and k.endswith(".json")
        }
        files[CHECKSUMS] = bundle_files(evidence)[CHECKSUMS]
    result = assert_rejected(make_bundle(tmp_path / "bundle.tar.gz", files), tmp_path / "verified")
    assert "DO_NOT_LOG_THIS" not in result.stderr


def test_preexisting_destination_content_is_never_overwritten(tmp_path):
    destination = tmp_path / "verified"
    destination.mkdir()
    sentinel = destination / "keep.txt"
    sentinel.write_bytes(b"existing-owner-content")
    assert_rejected(make_bundle(tmp_path / "bundle.tar.gz"), destination, existing=True)
    assert sentinel.read_bytes() == b"existing-owner-content"


def test_invalid_bundle_preserves_an_existing_empty_destination(tmp_path):
    destination = tmp_path / "verified"
    destination.mkdir()
    files = bundle_files()
    files[IMAGES] = b"not json"
    assert_rejected(make_bundle(tmp_path / "bundle.tar.gz", files), destination, existing=True)


def test_symlink_destination_cannot_redirect_output(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    destination = tmp_path / "verified"
    destination.symlink_to(outside, target_is_directory=True)
    result = invoke(make_bundle(tmp_path / "bundle.tar.gz"), destination)
    assert result.returncode == 1
    assert list(outside.iterdir()) == []
    assert destination.is_symlink()


def test_symlink_ancestor_cannot_redirect_output(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(outside, target_is_directory=True)
    result = invoke(make_bundle(tmp_path / "bundle.tar.gz"), alias / "verified")
    assert result.returncode == 1
    assert list(outside.iterdir()) == []


def test_more_than_128_entries_is_rejected(tmp_path):
    evidence = {EVIDENCE + f"case-{i:03}.json": b"{}" for i in range(126)}
    bundle = make_bundle(tmp_path / "bundle.tar.gz", bundle_files(evidence), directories=False)
    assert_rejected(bundle, tmp_path / "verified")


def test_individual_file_larger_than_25_mib_is_rejected(tmp_path):
    files = bundle_files({EVIDENCE + "large.json": b"{}" + b" " * (25 * 1024 * 1024 - 1)})
    assert_rejected(
        make_bundle(tmp_path / "bundle.tar.gz", files, directories=False), tmp_path / "verified"
    )


def test_regular_file_total_larger_than_100_mib_is_rejected(tmp_path):
    body = b"{}" + b" " * (25 * 1024 * 1024 - 2)
    evidence = {EVIDENCE + f"large-{i}.json": body for i in range(4)}
    assert_rejected(
        make_bundle(tmp_path / "bundle.tar.gz", bundle_files(evidence), directories=False),
        tmp_path / "verified",
    )


def test_non_gzip_input_is_rejected_without_writing(tmp_path):
    bundle = tmp_path / "bundle.tar.gz"
    bundle.write_bytes(b"invalid archive")
    assert_rejected(bundle, tmp_path / "verified")


def test_overlong_allowlisted_basename_is_rejected_before_output_creation(tmp_path):
    evidence = {EVIDENCE + "x" * 256 + ".json": b"{}"}
    assert_rejected(
        make_bundle(tmp_path / "bundle.tar.gz", bundle_files(evidence)), tmp_path / "verified"
    )


def test_huge_json_integer_is_rejected_without_traceback(tmp_path):
    files = bundle_files()
    files[IMAGES] = b'{"value":' + b"1" * 5000 + b"}"
    result = assert_rejected(make_bundle(tmp_path / "bundle.tar.gz", files), tmp_path / "verified")
    assert "Traceback" not in result.stderr


def test_invalid_deflate_stream_is_rejected_without_traceback(tmp_path):
    bundle = tmp_path / "bundle.tar.gz"
    bundle.write_bytes(b"\x1f\x8b\x08\x00" + b"\x00" * 6 + b"\xff" * 20)
    result = assert_rejected(bundle, tmp_path / "verified")
    assert "Traceback" not in result.stderr


def test_nonzero_content_after_tar_end_marker_is_rejected(tmp_path):
    import gzip

    bundle = make_bundle(tmp_path / "bundle.tar.gz")
    raw = gzip.decompress(bundle.read_bytes())
    bundle.write_bytes(gzip.compress(raw + b"hidden-producer-data"))
    assert_rejected(bundle, tmp_path / "verified")
