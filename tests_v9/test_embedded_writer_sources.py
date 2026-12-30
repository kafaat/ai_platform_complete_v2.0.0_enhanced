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
    one = "COPY services/source/core/identity.py /app/core/\n"
    whole = "COPY services/source/core/ /app/core/\n"
    split = "COPY services/source/core/identity.py \\\n  services/source/core/ /app/core/\n"
    images = {"auth": one, "both": one + whole, "split": split, "web": whole}
    for runtime, copies in images.items():
        (tmp_path / "services" / runtime).mkdir()
        (tmp_path / "services" / runtime / "Dockerfile").write_text(copies, encoding="utf-8")
        records.append({"runtime": runtime, "commands": ["services/source/core/identity.py"]})
    contract = tmp_path / CONTRACT
    contract.parent.mkdir(parents=True)
    contract.write_text(json.dumps({"records": records}), encoding="utf-8")
    assert stale(tmp_path, write=True) == []
    (package / "unrelated.py").write_text("VERSION = 2\n", encoding="utf-8")
    package_users = [f"services/{name}/{FILENAME}" for name in ("both", "split", "web")]
    assert stale(tmp_path) == package_users
    (package / "identity.py").write_text("VERSION = 2\n", encoding="utf-8")
    assert stale(tmp_path) == [f"services/auth/{FILENAME}", *package_users]


ONE = "COPY services/source/core/identity.py /app/core/\n"


@pytest.mark.parametrize(
    ("copies", "hashed"),
    [
        (ONE, {"identity"}),
        ("copy --chown=1:1 ./services/source/core/identity.py /app/core/\n", {"identity"}),
        ("COPY services/other.py /app/\n", {"__init__", "identity", "helper", "sub/deep/leaf"}),
        (
            "COPY services/source/core/identity.py services/source/core/helper.py /app/core/\n",
            {"identity", "helper"},
        ),
        (ONE + "COPY services/source/core/sub/ /app/core/sub/\n", {"identity", "sub/deep/leaf"}),
        (ONE + "RUN --mount=type=cache,target=/root/.cache pip install x\n", {"identity"}),
        (ONE + "RUN --mount=type=secret,id=token cat /run/secrets/token\n", {"identity"}),
        (ONE + "RUN --MOUNT=TYPE=Cache,target=/root/.cache pip install x\n", {"identity"}),
        ("\ufeff" + ONE, {"identity"}),
        (
            "RUN echo a\\\\\n" + ONE + "COPY services/source/core/helper.py /app/core/\n",
            {"identity", "helper"},
        ),
    ],
)
def test_every_file_of_the_package_that_the_image_names_is_hashed(tmp_path, copies, hashed):
    assert _hashed(tmp_path, copies) == hashed


@pytest.mark.parametrize(
    "line",
    [
        "COPY . .",
        "COPY / /app/",
        "COPY services/ /app/",
        "COPY ./services/source/core /app/core",
        "COPY /services//source/core/. /app/core",
        "  copy services/source/core/ /app/core/",
        "ADD services/source/core/ /app/core/",
        'COPY ["services/source/core/", "/app/core/"]',
        "COPY services/source/core/*.py /app/core/",
        "COPY ${PACKAGE}/ /app/core/",
        "COPY --from=build /app/core/ /app/core/",
        "COPY services/source/core/identity.py \\\n  # the rest\n  services/source/core/ /app/core/",
        "COPY services/source/core/identity.py \\ \n  services/source/core/ /app/core/",
        "RUN --mount=type=bind,source=services/source/core,target=/core cp -r /core /app/core",
        "RUN --mount=source=services/source/core,target=/core cp -r /core /app/core",
        "RUN --mount=type=cache,target=/c --mount=source=services/source/core,target=/m cp -r /m /a",
        "RUN --mount=type=cache,type=bind,source=services/source/core,target=/m cp -r /m /a",
        "RUN --mount=source=services/source/core,target=/m/type=cache cp -r /m/type=cache /a",
        "RUN --MOUNT=TYPE=BIND,source=services/source/core,target=/m cp -r /m /a",
        "RUN --mount=type=cache,from=code,source=/core,target=/m cp -r /m /a",
        "COPY services/source/co\\re/ /app/core/",
        "COPY services/other.py \\\n\n  services/source/core/ /app/core/",
        "COPY --FROM=build /app/core/ /app/core/",
        "COPY services/source/co\\\nre/ /app/core/",
        "# escape=`",
        "COPY <<EOF /app/core/new.py\nVERSION = 1\nEOF",
    ],
)
def test_a_package_copied_or_unclear_is_hashed_whole(tmp_path, line):
    whole = {"__init__", "identity", "helper", "sub/deep/leaf"}
    assert _hashed(tmp_path, ONE + line + "\n") == whole


def _hashed(root, copies):
    package = root / "services/source/core"
    (package / "sub/deep").mkdir(parents=True)
    for name in ("__init__", "identity", "helper", "sub/deep/leaf"):
        (package / f"{name}.py").touch()
    (root / "services/image").mkdir()
    (root / "services/image/Dockerfile").write_text(copies, encoding="utf-8")
    contract = root / CONTRACT
    contract.parent.mkdir(parents=True)
    record = {"runtime": "image", "commands": ["services/source/core/identity.py"]}
    contract.write_text(json.dumps({"records": [record]}), encoding="utf-8")
    (listing,) = manifests(root).values()
    start = "services/source/core/"
    return {line.split(start)[1].removesuffix(".py") for line in listing.splitlines()}
