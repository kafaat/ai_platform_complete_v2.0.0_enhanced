"""Deployment watch paths must see changes to externally owned SQL commands."""

import json

import pytest

from scripts.ci.embedded_writer_sources import CONTRACT, FILENAME, ROOT, manifests, stale
from scripts.ci.railway_deploy_impact import load_snapshot, matches

pytestmark = pytest.mark.unit


def test_runtime_deploy_manifests_current():
    changes = stale()
    assert not changes, (
        f"{changes}: run python scripts/ci/embedded_writer_sources.py --write "
        "and commit the affected service checksums"
    )


def test_dependent_services_are_watched_where_deployed():
    services = load_snapshot()["services"]
    covered = set()
    for path in manifests():
        dockerfile = path.with_name("Dockerfile").relative_to(ROOT).as_posix()
        for service in services:
            if service["dockerfile_path"] == dockerfile:
                covered.add(service["environment"])
                assert matches(path.relative_to(ROOT).as_posix(), service["watch_patterns"]), (
                    service
                )
    assert {"production", "staging"} <= covered


def test_package_helpers_change_only_the_consumer_digest(tmp_path):
    package = tmp_path / "services/source/commands"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (package / "fields.py").touch()
    helper = package / "helper.py"
    helper.touch()
    (package.parent / "single.py").touch()
    records = []
    for runtime, source in (("platform", "commands/fields.py"), ("auth", "single.py")):
        (tmp_path / "services" / runtime).mkdir()
        records.append({"runtime": runtime, "commands": [f"services/source/{source}"]})
    contract = tmp_path / CONTRACT
    contract.parent.mkdir(parents=True)
    contract.write_text(json.dumps({"records": records}), encoding="utf-8")
    assert stale(tmp_path, write=True) == []
    assert stale(tmp_path) == []
    helper.write_text("VERSION = 2\n", encoding="utf-8")
    assert stale(tmp_path) == [f"services/platform/{FILENAME}"]


def test_a_file_the_image_copies_by_name_does_not_bring_its_package(tmp_path):
    package = tmp_path / "services/source/core"
    package.mkdir(parents=True)
    for name in ("__init__.py", "identity.py", "unrelated.py"):
        (package / name).touch()
    records = []
    for runtime, copy in (
        ("auth", "core/identity.py /app/core/identity.py"),
        ("web", "core/ /app/"),
    ):
        (tmp_path / "services" / runtime).mkdir()
        (tmp_path / "services" / runtime / "Dockerfile").write_text(
            f"FROM python\nCOPY services/source/{copy}\n", encoding="utf-8"
        )
        records.append({"runtime": runtime, "commands": ["services/source/core/identity.py"]})
    contract = tmp_path / CONTRACT
    contract.parent.mkdir(parents=True)
    contract.write_text(json.dumps({"records": records}), encoding="utf-8")
    assert stale(tmp_path, write=True) == []
    (package / "unrelated.py").write_text("VERSION = 2\n", encoding="utf-8")
    assert stale(tmp_path) == [f"services/web/{FILENAME}"]
    (package / "identity.py").write_text("VERSION = 2\n", encoding="utf-8")
    assert stale(tmp_path) == [f"services/auth/{FILENAME}", f"services/web/{FILENAME}"]
