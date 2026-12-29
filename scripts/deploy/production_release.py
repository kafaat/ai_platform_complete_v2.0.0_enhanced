"""Prepare a constrained Helm override from operator inputs and signed CI evidence."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from scripts.ci import production_evidence_pack_guard as evidence
from scripts.ci.runtime_evidence_identity import check_record
from shared.open_meteo_policy import api_key_may_be_sent, enforce_commercial_policy

ROOT = Path(__file__).resolve().parents[2]
REPO = "kafaat/ai_platform_complete_v2.0.0_enhanced"
WORKFLOW = ".github/workflows/production-certification-blockers.yml"
CHART = ROOT / "helm/sahool"
IMAGE_WORKFLOW = ".github/workflows/runtime-image-provenance.yml"


def gateway_image() -> str:
    production = yaml.safe_load(
        (ROOT / "docker-compose.production.yml").read_text(encoding="utf-8")
    )
    return production["services"]["sahool-nginx"]["image"]


def _weather_invocation(build_id: str) -> str:
    # runtime-image-provenance.yml stamps one weather image per attempt.
    match = re.fullmatch(r"gha-image-([1-9][0-9]*)-([1-9][0-9]*)-weather-service", build_id)
    if not match:
        raise ValueError("weather build lacks a traceable workflow run and attempt")
    run, attempt = match.groups()
    return f"https://github.com/{REPO}/actions/runs/{run}/attempts/{attempt}"


def _check_weather_attestation(output: str, expected: str) -> None:
    # Trust the run in the verified signing certificate, never a predicate field.
    results = json.loads(output)
    if isinstance(results, list):
        for result in results:
            try:
                certificate = result["verificationResult"]["signature"]["certificate"]
                if certificate["runInvocationURI"] == expected:
                    return
            except (TypeError, KeyError):
                continue
    raise ValueError("weather image attestation does not match the measured build")


def verify_images(values: dict, commit: str, weather_build_id: str) -> None:
    """Check the exact OCI digests that will be submitted to Helm."""
    expected = _weather_invocation(weather_build_id)
    weather = values["workloads"]["sahool-weather-service"]["image"]
    refs = [v["image"] for v in values["workloads"].values()]
    refs.append(values["jobs"]["migration"]["image"])
    for ref in refs:
        for predicate in ("https://slsa.dev/provenance/v1", "https://cyclonedx.org/bom"):
            checked = subprocess.run(
                [
                    "gh",
                    "attestation",
                    "verify",
                    f"oci://{ref}",
                    "--repo",
                    REPO,
                    "--signer-workflow",
                    f"{REPO}/{IMAGE_WORKFLOW}",
                    "--predicate-type",
                    predicate,
                    "--format",
                    "json",
                    "--source-digest",
                    commit,
                ],
                check=True,
                stdout=subprocess.PIPE,
                encoding="utf-8",
            )
            if ref == weather:
                _check_weather_attestation(checked.stdout, expected)


def dns_name(host: str) -> str:
    if (
        not isinstance(host, str)
        or len(host) > 253
        or "." not in host
        or host.split(".")[-1] in {"invalid", "test", "localhost", "example"}
        or host.split(".")[-1].isdigit()
        or any(
            host == h or host.endswith("." + h)
            for h in ("example.com", "example.org", "example.net")
        )
        or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in host.split(".")
        )
    ):
        raise ValueError("a real DNS hostname is required")
    return host


def release_values(spec: dict, commit: str) -> dict:
    version = (CHART / "Chart.yaml").read_text(encoding="utf-8")
    tag = yaml.safe_load(version)["appVersion"]
    if (
        not (ROOT / "VERSION").read_text(encoding="utf-8").strip().endswith("_" + tag)
        or spec.get("commit") != commit
    ):
        raise ValueError("release version or commit mismatch")
    base = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    images = {k: v["image"] for k, v in base["workloads"].items() if v.get("enabled")}
    images.update(migration=base["jobs"]["migration"]["image"], gateway=base["gateway"]["image"])
    pins = spec["images"]
    if not isinstance(pins, dict) or set(pins) != set(images):
        raise ValueError("provide every workload, gateway and migration image")
    for key, image in images.items():
        if key != "gateway" and not image.endswith(":" + tag):
            raise ValueError(f"{key} has a stale tag")
        if key == "gateway":
            if pins[key] != gateway_image() or not pins[key].startswith(image + "@sha256:"):
                raise ValueError("gateway must use the pinned production Nginx image")
            continue
        name = "sahool-migrate" if key == "migration" else key
        registry = f"ghcr.io/{REPO.split('/')[0]}/{name}"
        if not re.fullmatch(re.escape(registry) + r"@sha256:(?!0{64})[a-f0-9]{64}", pins[key]):
            raise ValueError(f"{key} needs a pinned runtime image from {registry}")
    workloads = {k: {"image": pins[k]} for k in images if k not in {"migration", "gateway"}}
    if spec.get("migration") not in ("verify", "apply"):
        raise ValueError("explicit migration mode required")
    flags = {}
    for k in ("specialtyEnforce", "farmScopeEnforce"):
        if type(spec.get(k)) is not bool:
            raise ValueError(f"explicit decision required for {k}")
        if not spec[k] and not str(spec.get("policyExceptions", {}).get(k) or "").strip():
            raise ValueError(f"document the approved exception to {k}")
        flags[k] = spec[k]
    weather = {"OPEN_METEO_COMMERCIAL_MODE": "true"}
    keyed = False
    for key in ("OPEN_METEO_FORECAST_URL", "OPEN_METEO_ARCHIVE_URL"):
        url = spec[key]
        parts = urlsplit(url)
        dns_name(parts.hostname)
        if (
            parts.scheme != "https"
            or parts.username is not None
            or parts.query
            or parts.fragment
            or parts.port not in (443, None)
            or not parts.path
            or any(c.isspace() for c in url)
        ):
            raise ValueError(f"{key} must be an HTTPS endpoint without embedded credentials")
        enforce_commercial_policy(url, api_key=spec.get("weatherSecret", ""), commercial_mode=True)
        keyed |= api_key_may_be_sent(url)
        weather[key] = url
    if keyed:
        secret = spec["weatherSecret"]
        if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", secret):
            raise ValueError("supply the Open-Meteo Secret name")
        flags["secretRefs"] = {"openMeteoKey": secret}
    for k in ("sahool-platform", "sahool-weather-service"):
        workloads[k]["env"] = weather
        if keyed:
            workloads[k]["secretEnv"] = {"OPEN_METEO_API_KEY": "openMeteoKey"}
    return {
        "global": flags,
        "ingress": {"host": dns_name(spec["host"])},
        "gateway": {"image": pins["gateway"]},
        "workloads": workloads,
        "jobs": {
            "migration": {
                "apply": spec["migration"] == "apply",
                "image": pins["migration"],
                "requireComplete": True,
            }
        },
    }


def verify_pack(archive: Path, commit: str) -> str:
    """Return the weather build measured in the verified, complete evidence pack."""
    weather_build_id = ""
    # Verify and read the same private copy. Never extract paths or links from the tarball.
    with tempfile.TemporaryDirectory() as scratch:
        directory = Path(scratch)
        pack = directory / "pack.tar.gz"
        shutil.copyfile(archive, pack)
        subprocess.run(
            [
                "gh",
                "attestation",
                "verify",
                str(pack),
                "--repo",
                REPO,
                "--signer-workflow",
                f"{REPO}/{WORKFLOW}",
                "--source-digest",
                commit,
            ],
            check=True,
        )
        required = {b["required_file"] for b in evidence.BLOCKERS}
        manifest = evidence.MANIFEST.name
        with tarfile.open(pack, "r:gz") as tar:
            for name in sorted(required | {manifest}):
                found = [m for m in tar if m.name == "evidence/" + name]
                if len(found) != 1 or not found[0].isfile() or found[0].size > 16 * 1024 * 1024:
                    raise ValueError("missing, duplicated or invalid " + name)
                data = tar.extractfile(found[0]).read()
                (directory / name).write_bytes(data)
                if name != manifest:
                    row = json.loads(data)
                    check_record(name, row, commit)
                    if name == "redis_live_test_summary.json":
                        weather_build_id = row["runtime_identities"]["weather-service"]["build_id"]
                    if (
                        row.get("status") != "verified"
                        or row.get("commit") != commit
                        or row.get("repository") != REPO
                        or row.get("workflow") != "Production Certification Blockers"
                    ):
                        raise ValueError("unverified or unrelated evidence: " + name)
        prev = evidence.EVIDENCE_DIR, evidence.MANIFEST
        try:
            evidence.EVIDENCE_DIR = directory
            evidence.MANIFEST = directory / manifest
            evidence.check_files()
        finally:
            evidence.EVIDENCE_DIR, evidence.MANIFEST = prev
        if not weather_build_id:
            raise ValueError("missing weather measurement")
        return weather_build_id


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec", type=Path)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, encoding="utf-8"
    ).strip()
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT):
        raise SystemExit("deploy from a clean checkout; keep inputs outside the tree")
    values = release_values(json.loads(args.spec.read_text(encoding="utf-8")), commit)
    weather_build_id = verify_pack(args.evidence, commit)
    verify_images(values, commit, weather_build_id)
    args.output.write_text(json.dumps(values) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
