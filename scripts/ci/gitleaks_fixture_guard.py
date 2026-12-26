#!/usr/bin/env python3
"""Exercise reviewed Gitleaks exceptions with the pinned, real scanner.

Every reviewed sample must be ignored ONLY at its exact path and expression.
Changed values, value prefixes/suffixes, path prefixes/suffixes, nearby files,
and an unrelated built-in credential rule must still be detected. Inputs are
synthetic fixtures/metadata independently reviewed at the source commits below.
Literal fragments avoid introducing new credential-shaped test data in this
script. Nothing here is an operational credential or an authentication attempt.

CI calls this after the pinned Gitleaks action installs the scanner. Missing or
wrong scanner versions and scanner operational errors fail closed. No skips.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PINNED_VERSION = "8.30.1"


@dataclass(frozen=True)
class ReviewedMatch:
    path: str
    before: str
    literal_parts: tuple[str, ...]
    after: str
    match_sha256: str
    source_commit: str

    @property
    def literal(self) -> str:
        return "".join(self.literal_parts)

    def render(self, value: str | None = None) -> str:
        return self.before + (self.literal if value is None else value) + self.after


# These inputs are independent of .gitleaks.toml. Do not derive expected samples
# from the allowlists: a widened allowlist must not widen its own expected output.
REVIEWED = (
    ReviewedMatch(
        path="frontend/src/components/maphub/weather/weatherLayerDefinitions.ts",
        before="key: '",
        literal_parts=("soil_tem", "perature", "_10_40cm"),
        after="'",
        match_sha256="b71573ce6c771bfeb772c4785c210bbe4173a1ce32838f3caead8a25c3447eab",
        source_commit="2197033947b13d547790bc8b5b002e066a7720ad",
    ),
    ReviewedMatch(
        path="sahool-brain/decisions/ledger.md",
        before="customer-api.open-meteo.com:",
        literal_parts=("443/v1/f", "orecast"),
        after="`",
        match_sha256="2f827c82783a56a5e7bf010816ab60120bd52fb4cd1174a7a42e78672173ac62",
        source_commit="e71fcd67ed5f979502f60714494a58ffb7a94b37",
    ),
    ReviewedMatch(
        path="services/raster-service/wapor_worldcereal.py",
        before='access": "',
        literal_parts=("gismgr_v", "2_catalo", "g"),
        after=" ",
        match_sha256="9a39a1fb9eafc741e0b55486551fc6cc09ec9c8919fed90fdbe630de70bbb793",
        source_commit="3bf5ab16eb613ca69b2ee898ae37a455e3399e11",
    ),
    ReviewedMatch(
        path="services/sahool-platform/api/routers/weather.py",
        before='key": "',
        literal_parts=("soil_tem", "perature", "_10_40cm"),
        after='"',
        match_sha256="5ef853263a636620047efac342dd14f20a2e557be4878527c3f3404578d49eb8",
        source_commit="2197033947b13d547790bc8b5b002e066a7720ad",
    ),
    ReviewedMatch(
        path="tests_v9/test_farm180_irrigation_journey_live_pg.py",
        before='JWT_SECRET = "',
        literal_parts=("farm180-", "journey-"),
        after='"',
        match_sha256="d8dacecb35727416bce668ec2a10a1560cf4bedc940d99050c57d8302ec01c44",
        source_commit="06fe18f1c29821831880e6371475214928b9cd47",
    ),
    ReviewedMatch(
        path="tests_v9/test_kg_postgres_backend_unit.py",
        before='SECRET = "',
        literal_parts=("s3cr3t-P", "assw0rd-", "must-nev", "er-leak"),
        after='"',
        match_sha256="b1aa2e98a2dab98bf08f5b3211ae71ef93a3121c7a37fa4263209c2d6d86a239",
        source_commit="5095e1f809e3d8fe9cd31ed4161a462ebc3a5189",
    ),
    ReviewedMatch(
        path="tests_v9/test_mcp_token_revocation.py",
        before='SECRET = "',
        literal_parts=("s5-mcp-r", "evocatio", "n-test-s", "ecret-01", "23456789", "-abcdefg", "h"),
        after='"',
        match_sha256="3d10673f746227358ede5b874f226082817d2bac1e9e6d59ef6b68c6be6c7739",
        source_commit="9f9b86c2e44b14c07b3876242ad24660f479c91d",
    ),
    ReviewedMatch(
        path="tests_v9/test_redis_password_wiring.py",
        before='_PASSWORD = "',
        literal_parts=("5f0c9e1a", "b3d24c7e", "8f6a1b2c", "3d4e5f60"),
        after='"',
        match_sha256="fc9b2f4e0edf4ef7d2a843cb4dfa22138b613c08ed44e8929aba6519ed1c5fa0",
        source_commit="b49c7d61ebbb79a273c63c9176e9b6bef8b54066",
    ),
    ReviewedMatch(
        path="tests_v9/test_token_revocation_consumers.py",
        before='SECRET = "',
        literal_parts=(
            "s5-revoc",
            "ation-te",
            "st-secre",
            "t-012345",
            "6789-abc",
            "defghijk",
            "lmnop",
        ),
        after='"',
        match_sha256="b059d8468cbc438133d3f17cfa940588d69676558df3b124c23ceabe1e8ada08",
        source_commit="2f551db366dbb802e3a4cd8fd8db5f7057e4cbb9",
    ),
    ReviewedMatch(
        path="tests_v9/test_lexicographic_irrigation_mpc.py",
        before='d.idempotency_key == "',
        literal_parts=("mpcidem_", "3b362258", "18d7398e", "75c04503"),
        after='"',
        match_sha256="87f16b814a9ce0489681b59cb901e86a899b79d988237c96b3b8546f1a4182f8",
        source_commit="ba9a4df423872305f18ec7702fd664f8de6c51a8",
    ),
)


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "user.name=Scanner Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            *args,
        ],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


def _corpus(root: Path) -> tuple[set[tuple[str, int, str]], set[tuple[str, int]]]:
    expected: set[tuple[str, int, str]] = set()
    ignored: set[tuple[str, int]] = set()
    for i, sample in enumerate(REVIEWED):
        assert hashlib.sha256(sample.render().encode()).hexdigest() == sample.match_sha256
        # Deterministic generated canaries: high enough entropy for the real rule,
        # no reusable operational value and no literal credential in this source.
        changed = hashlib.sha256(f"changed-fixture-{i}".encode()).hexdigest()
        pat = "ghp_" + hashlib.sha256(f"other-rule-fixture-{i}".encode()).hexdigest()[:36]
        content = [
            sample.render(),
            sample.render(changed),
            sample.render("x7Q" + sample.literal),
            sample.render(sample.literal + "x7Q"),
            'GITHUB_TOKEN = "' + pat + '"',
        ]
        path = root / sample.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(content) + "\n", encoding="utf-8")
        ignored.add((sample.path, 1))
        expected.update((sample.path, line, "generic-api-key") for line in (2, 3, 4))
        expected.add((sample.path, 5, "github-pat"))
        for variant in (
            "vendor/" + sample.path,
            sample.path + ".bak",
            str(Path(sample.path).with_name("unreviewed_" + Path(sample.path).name)),
        ):
            probe = root / variant
            probe.parent.mkdir(parents=True, exist_ok=True)
            probe.write_text(sample.render() + "\n", encoding="utf-8")
            expected.add((variant, 1, "generic-api-key"))
    _git(root, "init", "-q", "--template=", "-b", "fixture")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "isolated scanner behavior corpus")
    return expected, ignored


def run_guard(binary: str, config: Path) -> dict:
    version = subprocess.run(
        [binary, "version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=15,
    ).stdout.strip()
    if version != PINNED_VERSION:
        raise ValueError(f"scanner version must be {PINNED_VERSION}; got {version!r}")
    with tempfile.TemporaryDirectory(prefix="sahool-gitleaks-guard-") as temp:
        base = Path(temp)
        repo = base / "repo"
        repo.mkdir()
        expected, ignored = _corpus(repo)
        report = base / "report.json"
        command = [
            binary,
            "git",
            str(repo),
            "--config",
            str(config),
            "--log-opts=--all",
            "--redact=100",
            "--exit-code=2",
            "--report-format=json",
            "--report-path",
            str(report),
            "--no-banner",
            "--no-color",
            "--log-level=error",
        ]
        result = subprocess.run(
            command, cwd=repo, capture_output=True, text=True, encoding="utf-8", timeout=120
        )
        # Finding code 2 is expected: this corpus intentionally contains canaries.
        # A zero exit or malformed/missing report must never count as a pass.
        if result.returncode != 2 or not report.is_file():
            raise RuntimeError(
                f"scanner did not complete the canary scan: exit={result.returncode}"
            )
        data = json.loads(report.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("scanner report must be a findings array")
        observed: set[tuple[str, int, str]] = set()
        for item in data:
            path = Path(item["File"])
            if path.is_absolute():
                path = path.relative_to(repo)
            observed.add((path.as_posix(), int(item["StartLine"]), item["RuleID"]))
        missing = sorted(expected - observed)
        unexpected = sorted(observed - expected)
        approved_flagged = sorted(
            (path, line, rule) for path, line, rule in observed if (path, line) in ignored
        )
        return {
            "status": "PASS" if not missing and not unexpected and not approved_flagged else "FAIL",
            "scanner_version": version,
            "config_sha256": hashlib.sha256(config.read_bytes()).hexdigest(),
            "reviewed_samples": len(ignored),
            "negative_controls": len(expected),
            "negative_controls_detected": len(expected & observed),
            "approved_samples_flagged": approved_flagged,
            "missing_negative_controls": missing,
            "unexpected_findings": unexpected,
            "candidate_values_redacted": True,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / ".gitleaks.toml")
    parser.add_argument(
        "--gitleaks-bin", default=os.environ.get("GITLEAKS_BIN") or shutil.which("gitleaks")
    )
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args(argv)
    try:
        if not args.gitleaks_bin:
            raise FileNotFoundError("gitleaks binary is required (GITLEAKS_BIN or PATH)")
        if not args.config.is_file():
            raise FileNotFoundError("gitleaks configuration is required")
        binary = shutil.which(args.gitleaks_bin) or args.gitleaks_bin
        result = run_guard(str(Path(binary).resolve()), args.config.resolve())
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AssertionError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as exc:
        # Never echo third-party stdout/stderr or raw candidate values.
        result = {
            "status": "ERROR",
            "error_type": type(exc).__name__,
            "reason": str(exc)
            if isinstance(exc, (FileNotFoundError, ValueError, RuntimeError))
            else "scanner guard setup or execution failed",
        }
    output = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.receipt:
        args.receipt.parent.mkdir(parents=True, exist_ok=True)
        args.receipt.write_text(output, encoding="utf-8")
    sys.stdout.write(output)
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
