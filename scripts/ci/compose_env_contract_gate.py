#!/usr/bin/env python3
"""Fail-closed contract gate for docker-compose ↔ .env compatibility.

Checks:
- every ${VAR} referenced by compose files is declared in .env.example or frontend/.env.example
- no duplicate keys inside env example files
- MinIO/S3 aliases use one coherent local value
- MinIO root user is not hardcoded differently from .env
- risky nested S3 interpolation is avoided
- services that persist/read rasters have the required storage env contract
"""

from __future__ import annotations

import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import yaml

try:
    from .compose_yaml import DataLoader
except ImportError:  # Direct execution or loading the script by its file path.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from compose_yaml import DataLoader

ROOT = Path(__file__).resolve().parents[2]
ENV_FILES = [ROOT / ".env.example", ROOT / "frontend" / ".env.example"]
COMPOSE_FILES = sorted(ROOT.glob("docker-compose*.yml")) + sorted(
    (ROOT / "frontend").glob("docker-compose*.yml")
)
VAR_RE = re.compile(
    r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(?::-|:-|\?|:\?|-)[^}]*)?\}|(?<!\$)\$([A-Za-z_][A-Za-z0-9_]*)"
)


def parse_env(path: Path) -> tuple[dict[str, str], list[str]]:
    values: dict[str, str] = {}
    keys: list[str] = []
    if not path.exists():
        return values, keys
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        values[key] = value.strip()
        keys.append(key)
    return values, keys


def compose_env_map(service: dict[str, Any]) -> dict[str, str]:
    env = service.get("environment") or {}
    if isinstance(env, dict):
        return {str(k): "" if v is None else str(v) for k, v in env.items()}
    if isinstance(env, list):
        out: dict[str, str] = {}
        for item in env:
            if not isinstance(item, str):
                continue
            if "=" in item:
                k, v = item.split("=", 1)
                out[k] = v
            else:
                out[item] = ""
        return out
    return {}


# TITILER-LEGACY-USES-SHARED-ADMIN-S3-KEY-01: the legacy TiTiler read the shared S3_ACCESS_KEY,
# which the equality group below ties to the MinIO admin user. Its keys come only from the
# read-only account sahool-minio-init provisions; the account stays optional (`:-`, never `:?`),
# because Compose interpolates every service, profile or not.
TITILER_CREDENTIALS = {
    "AWS_ACCESS_KEY_ID": "TITILER_S3_ACCESS_KEY",
    "AWS_SECRET_ACCESS_KEY": "TITILER_S3_SECRET_KEY",
}


def _optional_ref(name: str) -> set[str]:
    return {f"${{{name}:-}}", f"${{{name}}}"}


def titiler_credential_errors(titiler_env: dict[str, str], init_env: dict[str, str]) -> list[str]:
    errors: list[str] = []
    for key, source in TITILER_CREDENTIALS.items():
        value = titiler_env.get(key)
        if value is not None and value not in _optional_ref(source):
            errors.append(
                f"sahool-titiler {key} must be ${{{source}:-}} (read-only account), got {value!r}"
            )
        provisioned = init_env.get(source)
        if provisioned not in _optional_ref(source):
            errors.append(
                f"sahool-minio-init must pass {source} as ${{{source}:-}} (optional), "
                f"got {provisioned!r}"
            )
    return errors


def main() -> int:
    errors: list[str] = []
    warnings: list[str] = []

    env_values: dict[str, str] = {}
    all_env_keys: list[str] = []
    per_file_dups: dict[str, list[str]] = {}
    for path in ENV_FILES:
        values, keys = parse_env(path)
        env_values.update(values)
        all_env_keys.extend(keys)
        dups = sorted(k for k, c in Counter(keys).items() if c > 1)
        if dups:
            per_file_dups[str(path.relative_to(ROOT))] = dups

    if per_file_dups:
        for rel, dups in per_file_dups.items():
            errors.append(f"duplicate keys in {rel}: {', '.join(dups)}")

    compose_refs: dict[str, set[str]] = defaultdict(set)
    for path in COMPOSE_FILES:
        text = path.read_text(encoding="utf-8")
        for match in VAR_RE.finditer(text):
            var = match.group(1) or match.group(2)
            compose_refs[var].add(str(path.relative_to(ROOT)))

    missing = sorted(set(compose_refs) - set(env_values))
    if missing:
        for var in missing:
            errors.append(
                f"compose variable ${var} is not declared in env examples; referenced by {sorted(compose_refs[var])}"
            )

    # MinIO/S3 single source of truth for local/dev. Dedicated production service
    # accounts are still possible by intentionally changing all aliases together.
    equality_groups = [
        ["MINIO_ROOT_USER", "MINIO_ACCESS_KEY", "S3_ACCESS_KEY"],
        ["MINIO_ROOT_PASSWORD", "MINIO_SECRET_KEY", "S3_SECRET_KEY"],
    ]
    for group in equality_groups:
        present = {k: env_values.get(k) for k in group if k in env_values}
        non_empty = {k: v for k, v in present.items() if v not in (None, "")}
        if len(set(non_empty.values())) > 1:
            errors.append(f"credential alias mismatch: {non_empty}")

    # Compose-level service contract checks.
    base_services = (
        yaml.load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"), Loader=DataLoader)
        or {}
    ).get("services") or {}
    for path in COMPOSE_FILES:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=DataLoader) or {}
        services = data.get("services") or {}
        for name, service in services.items():
            # مقطعُ تراكبٍ بلا image/build (مثل `sahool-raster-service: {depends_on: …}` في
            # docker-compose.production.yml) يُدمَج فوق تعريف v9 ولا يُعرّف الخدمة وحده — فحصُه
            # منفرداً يُدينه بنقصٍ ليس فيه. كان يمرّ لأنّ
            # التراكب سمّى `sahool-raster` (اسماً لا وجود له)؛ صُحِّح الاسمُ فظهر
            # (COMPOSE-ALTERNATES-UNGUARDED-AND-NAME-INCOMPATIBLE-01، 2026-10-17).
            env = compose_env_map(service)
            if isinstance(service, dict) and "image" not in service and "build" not in service:
                # يُقاس **المدموج** كما يراه compose: بيئةُ v9 ثمّ ما يُضيفه المقطع فوقها.
                env = {**compose_env_map(base_services.get(name) or {}), **env}
            if name == "sahool-minio":
                root = env.get("MINIO_ROOT_USER", "")
                if root and "${MINIO_ROOT_USER" not in root:
                    errors.append(f"{path.name}:{name} hardcodes MINIO_ROOT_USER={root!r}")
                if "MINIO_ROOT_PASSWORD" not in env:
                    errors.append(f"{path.name}:{name} missing MINIO_ROOT_PASSWORD")
            if name in {
                "sahool-raster-service",
                "sahool-raster-backfill-scan-worker",
                "sahool-raster-cache-invalidation-worker",
            }:
                required = [
                    "RASTER_UPLOAD_DIR",
                    "S3_ENDPOINT",
                    "S3_BUCKET",
                    "S3_ACCESS_KEY",
                    "S3_SECRET_KEY",
                    "S3_REGION",
                    "S3_USE_SSL",
                    "S3_ALLOW_FILE_FALLBACK",
                ]
                missing_env = [k for k in required if k not in env]
                if missing_env:
                    errors.append(
                        f"{path.name}:{name} missing storage env: {', '.join(missing_env)}"
                    )
            if name == "sahool-titiler":
                required = [
                    "S3_ENDPOINT",
                    "AWS_ACCESS_KEY_ID",
                    "AWS_SECRET_ACCESS_KEY",
                    "AWS_DEFAULT_REGION",
                ]
                missing_env = [k for k in required if k not in env]
                if missing_env:
                    errors.append(
                        f"{path.name}:{name} missing TiTiler S3 env: {', '.join(missing_env)}"
                    )
                init_env = compose_env_map(services.get("sahool-minio-init") or {})
                if "sahool-minio-init" not in services:
                    init_env = compose_env_map(base_services.get("sahool-minio-init") or {})
                errors.extend(
                    f"{path.name}: {err}" for err in titiler_credential_errors(env, init_env)
                )
                vols = "\n".join(str(v) for v in service.get("volumes", []) or [])
                if "raster-data" not in vols:
                    warnings.append(
                        f"{path.name}:{name} does not mount raster-data; OK only if using S3 exclusively"
                    )

    # Avoid nested S3/MinIO interpolation: Docker Compose interpolation semantics are
    # easy to misread and drift across implementations.
    risky = []
    for path in COMPOSE_FILES:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if (
                any(
                    token in line
                    for token in (
                        "S3_ACCESS_KEY",
                        "S3_SECRET_KEY",
                        "AWS_ACCESS_KEY_ID",
                        "AWS_SECRET_ACCESS_KEY",
                    )
                )
                and "${" in line
            ):
                if line.count("${") > 1:
                    risky.append(f"{path.relative_to(ROOT)}:{lineno}: {line.strip()}")
    if risky:
        errors.append("nested S3/MinIO interpolation found:\n" + "\n".join(risky))

    if errors:
        print("compose-env contract: FAIL", file=sys.stderr)
        for err in errors:
            print(f"- {err}", file=sys.stderr)
        for warn in warnings:
            print(f"warning: {warn}", file=sys.stderr)
        return 1

    print("compose-env contract: OK")
    print(
        f"checked {len(COMPOSE_FILES)} compose files, {len(set(all_env_keys))} env keys, {len(compose_refs)} compose references"
    )
    for warn in warnings:
        print(f"warning: {warn}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
