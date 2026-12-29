"""The reachability guard must resolve the import forms this tree actually uses.

Two defects in the guard's first draft were caught by checking its output against a
module the record said was wired, rather than trusting the verdict:

* ``pkg/__init__.py`` was indexed only as ``pkg.__init__``, so every chain passing
  through a package looked broken and ten already-wired canonical modules were
  reported dead;
* relative imports (``from .canonical_water import …``) were never resolved.

A guard that under-resolves imports does not merely miss defects — it manufactures
them, which is worse than having no guard. These tests pin both resolutions and the
classification vocabulary.
"""

from __future__ import annotations

import builtins
import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "scripts/ci/platform_module_reachability_guard.py"


def _load():
    spec = importlib.util.spec_from_file_location("_reach_guard", GUARD)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_a_package_answers_to_its_own_dotted_name():
    """`from core.crop_intelligence import x` must resolve to the package __init__."""
    guard = _load()
    files = guard.platform_modules()
    index = guard._dotted_index(files)
    assert "core.crop_intelligence" in index
    assert index["core.crop_intelligence"] == "core/crop_intelligence/__init__.py"


def test_relative_imports_resolve_against_the_importing_package():
    """api/field_state_projection.py reaches canonical_water by `from .canonical_water`."""
    guard = _load()
    files = guard.platform_modules()
    edges = guard.import_graph(files)
    assert "api/canonical_water.py" in edges["api/field_state_projection.py"]


def test_a_module_behind_a_package_is_reachable_not_terminal():
    """The concrete regression: canonical_inputs is reached through the package."""
    guard = _load()
    verdict = guard.classify()
    assert verdict["core/crop_intelligence/canonical_inputs.py"] != guard.TERMINAL


def test_the_persisted_chain_is_route_reachable():
    guard = _load()
    verdict = guard.classify()
    for module in (
        "api/agronomic_state_consumers.py",
        "api/persisted_canonical_repositories.py",
        "api/canonical_phenology_state.py",
        "api/canonical_salinity_state.py",
        "api/canonical_nutrient_ledger.py",
    ):
        assert verdict[module] == guard.MOUNTED_ROUTE, module


def test_a_module_nothing_executes_is_terminal():
    """Without a terminal verdict the classification cannot say anything is dead."""
    guard = _load()
    verdict = guard.classify()
    assert any(v == guard.TERMINAL for v in verdict.values()), (
        "a classification with no terminal verdict cannot distinguish live from dead code"
    )


def test_only_executable_roots_count_toward_the_baseline():
    guard = _load()
    assert guard.TERMINAL not in guard.COUNTABLE
    assert set(guard.COUNTABLE) == {
        guard.MOUNTED_ROUTE,
        guard.REGISTERED_WORKER,
        guard.EVENT_SUBSCRIBER,
        guard.OPERATOR_CLI,
    }


def test_a_path_launched_worker_inside_the_platform_is_a_root_itself():
    """المُشغِّل الذي هو نفسه وحدةُ منصّة جذرٌ بذاته، لا مجرّد قناةٍ إلى ما يستورده.

    ``sahool-canonical-execution-learning-worker`` يُشغَّل بمسار لا بـ``-m``، وبعد نقله
    إلى ``services/sahool-platform/workers/`` صار وحدةَ منصّة. عدُّ وارداته وحدها كان
    يُبقي **نقطة الدخول نفسها** مصنَّفةً طرفيّةً — أي «كوداً ميتاً» بحكم الحارس، بينما
    compose يُنفّذها في كلّ إقلاع.
    """
    guard = _load()
    files = guard.platform_modules()
    roots = guard.registered_worker_roots(files)
    assert "workers/canonical_execution_learning_worker.py" in roots


def test_the_container_path_maps_to_the_service_root_not_the_repository_root():
    """‏``/app`` هو حيث يُنسَخ **محتوى** جذر الخدمة — لا جذر المستودع.

    الصيغة الأولى قرأت ``/app/scripts/x.py`` بوصفه ``scripts/x.py`` في جذر المستودع،
    وهو الافتراض الذي أنتج ``CONTAINER-COMMAND-PATH-NOT-IN-IMAGE-01`` نفسه: ذلك المسار
    غير موجود في الصورة إطلاقاً.
    """
    guard = _load()
    resolved = guard._resolve_worker_script("/app/workers/canonical_execution_learning_worker.py")
    assert resolved is not None
    path, platform_rel = resolved
    assert platform_rel == "workers/canonical_execution_learning_worker.py"
    assert path == ROOT / "services/sahool-platform/workers/canonical_execution_learning_worker.py"


def test_valid_tagged_compose_does_not_create_phantom_worker_roots(tmp_path, monkeypatch):
    guard = _load()
    monkeypatch.setattr(guard, "ROOT", tmp_path)
    compose = tmp_path / "docker-compose.tagged.yml"
    compose.write_text(
        """# python -m api.comment_ghost
services:
  worker:
    command: !override [python, -m, api.real_worker]
    container_name: !reset null
    ports: !reset []
    environment:
      EXAMPLE: python -m api.environment_ghost
networks:
  phantom:
    command: python -m api.network_ghost
""",
        encoding="utf-8",
    )
    files = {
        f"api/{name}.py": tmp_path / f"{name}.py"
        for name in ["real_worker", "comment_ghost", "environment_ghost", "network_ghost"]
    }
    assert guard._compose_service_commands(compose) == "python -m api.real_worker"
    assert guard.registered_worker_roots(files) == {"api/real_worker.py"}


def test_malformed_compose_preserves_the_explicit_raw_text_fallback(tmp_path):
    guard = _load()
    text = "services: [broken\n# python -m api.keep_failure_visible\n"
    compose = tmp_path / "docker-compose.invalid.yml"
    compose.write_text(text, encoding="utf-8")
    assert guard._compose_service_commands(compose) == text


def test_missing_pyyaml_preserves_the_explicit_raw_text_fallback(tmp_path, monkeypatch):
    guard = _load()
    text = "services:\n  worker:\n    command: python -m api.real_worker\n"
    compose = tmp_path / "docker-compose.yml"
    compose.write_text(text, encoding="utf-8")
    original_import = builtins.__import__

    def unavailable(name, *args, **kwargs):
        if name == "yaml":
            raise ImportError("PyYAML deliberately unavailable in this test")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", unavailable)
    assert guard._compose_service_commands(compose) == text


# ── ADMISSION-GROUND-STATED-IN-PROSE-ENFORCED-BY-NOTHING-01 ──────────────────────
#
# الأساسُ يشترط نثراً «مستهلكاً إنتاجيّاً يُبلَغ من جذرٍ تنفيذيّ»، والحارسُ كان يطبع
# ``inherited (reported, not blocking)`` ويخرج بصفر قبل قبول وحدةٍ ميتة وبعده.


def _run_check(guard, monkeypatch, verdict) -> int:
    monkeypatch.setattr(guard, "classify", lambda: verdict)
    monkeypatch.setattr("sys.argv", ["platform_module_reachability_guard.py", "--check"])
    return guard.main()


def test_a_module_admitted_without_an_executable_root_blocks(monkeypatch, capsys):
    """الحادثةُ بشكلها: وحدةٌ في الأساس مستورِدُها اختبارٌ وحده ⇒ طرفيّة ⇒ ``--check`` يحمرّ
    باسمها. تُحاكى بقلب وحدةٍ حيّةٍ في الأساس إلى طرفيّة — لا بتعديل الأساس."""
    guard = _load()
    verdict = guard.classify()
    victim = "api/field_state_projection.py"
    assert verdict[victim] in guard.COUNTABLE and victim not in guard.INHERITED_UNREACHABLE
    assert _run_check(guard, monkeypatch, {**verdict, victim: guard.TERMINAL}) == 1
    out = capsys.readouterr().out
    assert "admitted to the platform baseline with no executable root" in out
    assert victim in out


def test_the_named_inherited_debt_does_not_block(monkeypatch, capsys):
    """الموروثُ المُسمّى يبقى مُبلَّغاً لا حاجباً — وإلّا حُجِبت الشجرةُ كلُّها على دَينٍ قديم."""
    guard = _load()
    assert _run_check(guard, monkeypatch, guard.classify()) == 0
    assert "inherited (reported, not blocking)" in capsys.readouterr().out


def test_the_inherited_list_is_real_platform_modules_in_the_baseline():
    """لا مدخلَ شبحاً: كلُّ اسمٍ موروث وحدةُ منصّةٍ على القرص وفي الأساس. وقائمةٌ تتّسع
    بأسماءٍ لا وجود لها تصير باباً يُمرَّر منه اسمٌ مستقبليّ بلا قياس."""
    import json

    guard = _load()
    files = guard.platform_modules()
    baseline = set(
        json.loads(
            (ROOT / "docs/architecture/platform_python_module_baseline.json").read_text(
                encoding="utf-8"
            )
        )["modules"]
    )
    ghosts = sorted(m for m in guard.INHERITED_UNREACHABLE if m not in files or m not in baseline)
    assert not ghosts, ghosts
    assert not guard.INHERITED_UNREACHABLE & guard.FROZEN_UNREACHABLE


def test_embedded_commands_need_the_real_package_and_a_called_export(tmp_path, monkeypatch):
    guard = _load()
    files = guard.platform_modules()
    assert guard.embedded_command_roots(files) == {
        "owner_commands/automation.py",
        "owner_commands/identity.py",
        "owner_commands/imagery.py",
    }
    monkeypatch.setattr(guard, "ROOT", tmp_path)
    package = tmp_path / "services/auth"
    package.mkdir(parents=True)
    compose = tmp_path / "docker-compose.v9.yml"
    compose.write_text(
        "services:\n  auth:\n    build: {context: ., dockerfile: services/auth/Dockerfile}\n",
        encoding="utf-8",
    )
    launcher = package / "main.py"
    bind = 'from importlib import import_module\nidentity = import_module("services.sahool-platform.owner_commands.identity")\n'
    launcher.write_text(bind, encoding="utf-8")
    dockerfile = package / "Dockerfile"
    cmd = 'COPY services/auth/main.py /app/main.py\nCMD ["uvicorn", "main:app"]\n'
    rel = "services/sahool-platform/owner_commands/identity.py"
    dockerfile.write_text(f"COPY {rel} /app/{rel}\n" + cmd, encoding="utf-8")
    assert guard.embedded_command_roots(files) == set()
    launcher.write_text(bind + "identity.not_an_export()\n", encoding="utf-8")
    assert guard.embedded_command_roots(files) == set()
    launcher.write_text(bind + "identity.ensure_admin(db, password_hash)\n", encoding="utf-8")
    assert guard.embedded_command_roots(files) == {"owner_commands/identity.py"}
    dockerfile.write_text(cmd, encoding="utf-8")
    assert guard.embedded_command_roots(files) == set()


def test_projection_store_requires_an_invoked_live_gate(tmp_path, monkeypatch):
    guard = _load()
    files = guard.platform_modules()
    expected = {"workers/projection_fixture_store.py"}
    assert guard.projection_cli_roots(files) == expected
    monkeypatch.setattr(guard, "ROOT", tmp_path)
    gate = tmp_path / "scripts/e2e/run_canonical_execution_learning_live_gate.sh"
    gate.parent.mkdir(parents=True)
    command = "scripts/e2e/canonical_projection_jetstream_roundtrip.py"
    (tmp_path / command).write_text((ROOT / command).read_text(encoding="utf-8"), encoding="utf-8")
    gate.write_text(f"# python {command} --ignored\n", encoding="utf-8")
    assert guard.projection_cli_roots(files) == set()
    gate.write_text(f"python {command} --run\n", encoding="utf-8")
    assert guard.projection_cli_roots(files) == expected
