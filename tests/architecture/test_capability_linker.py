"""Behavioral contract for the conservative capability linker."""

from __future__ import annotations

import csv
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci" / "capability_linker.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("capability_linker_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _minimal_repo(tmp_path: Path) -> tuple[Path, Path]:
    registry = tmp_path / "capabilities/registry/capabilities.json"
    generated = tmp_path / "capabilities/generated"
    registry.parent.mkdir(parents=True)
    generated.mkdir(parents=True)
    registry.write_text(
        json.dumps(
            {
                "capabilities": [
                    {
                        "id": "FM-001",
                        "maturity": 3,
                        "status": "runtime_instrumented_production_unverified",
                        "evidence_level": 4,
                        "services": [],
                        "apis": [],
                        "tests": [],
                        "ui_consumers": [],
                        "mobile_consumers": [],
                        "dependencies": [],
                        "evidence": [],
                        "owner": "PLATFORM",
                        "confidence": "low",
                        "rationale": "seed",
                    }
                ]
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    service_main = tmp_path / "services/auth/main.py"
    service_main.parent.mkdir(parents=True)
    service_main.write_text("# tenant auth\n", encoding="utf-8")
    test_file = tmp_path / "tests/test_tenant_auth.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_tenant_auth(): pass\n", encoding="utf-8")
    _write_csv(
        tmp_path / "service_inventory.csv",
        ["service", "main"],
        [{"service": "auth", "main": "services/auth/main.py"}],
    )
    _write_csv(
        tmp_path / "route_inventory.csv",
        ["service", "method", "path", "file", "line", "function"],
        [
            {
                "service": "auth",
                "method": "GET",
                "path": "/tenant/auth",
                "file": "services/auth/main.py",
                "line": "1",
                "function": "tenant_auth",
            }
        ],
    )
    return registry, generated


def _configure(module, tmp_path: Path, registry: Path, generated: Path) -> None:
    # The linker lists its inputs through git and fails closed without it, so the
    # temporary repository is a git worktree, as a CI checkout is.
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    module.ROOT = tmp_path
    module.REGISTRY = registry
    module.ROUTES = tmp_path / "route_inventory.csv"
    module.SERVICES = tmp_path / "service_inventory.csv"
    module.GENERATED = generated


def test_apply_links_shape_without_changing_certification(monkeypatch, tmp_path):
    module = _load_module()
    registry, generated = _minimal_repo(tmp_path)
    _configure(module, tmp_path, registry, generated)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--apply"])

    assert module.main() == 0
    capability = json.loads(registry.read_text(encoding="utf-8"))["capabilities"][0]
    assert capability["services"] == ["services/auth/main.py"]
    assert capability["apis"]
    assert capability["tests"] == ["tests/test_tenant_auth.py"]
    assert capability["status"] == "runtime_instrumented_production_unverified"
    assert capability["evidence_level"] == 4
    assert (generated / "capability_link_candidates.csv").is_file()


def test_check_is_pure_and_detects_both_registry_and_candidate_drift(monkeypatch, tmp_path):
    module = _load_module()
    registry, generated = _minimal_repo(tmp_path)
    _configure(module, tmp_path, registry, generated)

    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--apply"])
    assert module.main() == 0
    candidates = generated / "capability_link_candidates.csv"
    before_registry = registry.read_bytes()
    before_candidates = candidates.read_bytes()

    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--check"])
    assert module.main() == 0
    assert registry.read_bytes() == before_registry
    assert candidates.read_bytes() == before_candidates

    candidates.write_text("drift\n", encoding="utf-8")
    drifted = candidates.read_bytes()
    assert module.main() == 1
    assert registry.read_bytes() == before_registry
    assert candidates.read_bytes() == drifted


def test_discover_files_excludes_claude_worktree_directories(monkeypatch, tmp_path):
    """CAPABILITY-LINKER-SCANS-AGENT-WORKTREES-01: discover_files() walked the raw
    filesystem (Path.rglob) without excluding .claude, so any sibling agent worktree
    checked out under .claude/worktrees/<id>/ (a real, gitignored directory nested
    inside ROOT in multi-agent sessions) was scanned as if it were the repository
    itself -- writing .claude/worktrees/... prefixed paths into the committed
    capabilities/registry/capabilities.json and failing capability_registry_guard.py
    plus tests/architecture/test_capability_traceability.py on the next CI run."""
    module = _load_module()
    registry, generated = _minimal_repo(tmp_path)
    _configure(module, tmp_path, registry, generated)

    worktree_test = tmp_path / ".claude/worktrees/agent-fake123/tests/test_tenant_auth.py"
    worktree_test.parent.mkdir(parents=True)
    worktree_test.write_text("def test_tenant_auth(): pass\n", encoding="utf-8")

    discovered = module.discover_files()
    assert not any(p.startswith(".claude/") for p in discovered), (
        f".claude paths leaked into discover_files(): "
        f"{[p for p in discovered if p.startswith('.claude/')]}"
    )

    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--apply"])
    assert module.main() == 0
    capability = json.loads(registry.read_text(encoding="utf-8"))["capabilities"][0]
    assert capability["tests"] == ["tests/test_tenant_auth.py"], capability["tests"]


def test_discovery_and_candidates_are_stable_when_filesystem_order_changes(monkeypatch, tmp_path):
    module = _load_module()
    registry, generated = _minimal_repo(tmp_path)
    _configure(module, tmp_path, registry, generated)

    # الملفّات أدناه ليست زينة. الصيغة السابقة كتبت ملفّاً واحداً
    # (`services/auth/tenant_auth.py`) وكانت **تمرّ بحذف الفرزين معاً** — أي أنّها لم
    # تحرس شيئاً. السبب مقيس: ذلك الملفّ يقع في `evidence_paths` لا في `candidates`،
    # فبقيت المرشّحات ثلاثة بأنواع متمايزة (service · api · test)، ولا تبديل يستطيع
    # إعادة ترتيب ثلاثة عناصر لا يتكرّر فيها مفتاح الفرز. حارسٌ على مجموعة أصغر من
    # أن تنكشف فيها العلّة أخضرُ دائماً — وهو صنف «التكذيب الفاشل» نفسه الذي يحذّر
    # منه سجلّ القرارات. تُوسَّع العيّنة حتّى تصير المرشّحات المُشتقّة من ملفّات أكثر
    # من واحدة، فيصبح للترتيب معنى.
    #
    # الحدّ المقيس بعد التوسيع (تكذيب بالاتّجاهات الثلاثة): حذف الفرزين معاً ⇒
    # **يفشل**؛ حذف أحدهما وحده ⇒ يمرّ، ومروره صحيح لا ثغرة — فكلّ فرز يكفي وحده
    # لتحقيق الخاصّيّة، والمحروس هو «المخرَج مستقلّ عن الترتيب» لا «هذا السطر موجود».
    # فقدان التكرار الاحتياطيّ ليس فقدان الحتميّة، ولا يُدَّعى أنّ هذا يمسكه.
    for i in range(4):
        extra_test = tmp_path / f"tests/test_tenant_auth_{i}.py"
        extra_test.write_text(f"def test_tenant_auth_{i}(): pass\n", encoding="utf-8")
    ui_dir = tmp_path / "frontend/web"
    ui_dir.mkdir(parents=True, exist_ok=True)
    for i in range(3):
        (ui_dir / f"tenantAuth{i}.tsx").write_text(
            "export const TenantAuth = () => null;\n", encoding="utf-8"
        )
    extra = tmp_path / "services/auth/tenant_auth.py"
    extra.write_text("# auth tenant implementation\n", encoding="utf-8")

    original_rglob = Path.rglob

    def reversed_rglob(self: Path, pattern: str):
        return iter(reversed(list(original_rglob(self, pattern))))

    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--apply"])
    assert module.main() == 0
    first_registry = registry.read_bytes()
    first_candidates = (generated / "capability_link_candidates.csv").read_bytes()

    monkeypatch.setattr(Path, "rglob", reversed_rglob)
    assert module.main() == 0
    assert registry.read_bytes() == first_registry
    assert (generated / "capability_link_candidates.csv").read_bytes() == first_candidates


def test_the_committed_candidates_csv_is_in_canonical_order():
    """المصنوعة المُلتزَمة مفروزة بمحتواها — حارسٌ على الملفّ لا على الدالّة.

    الاختبار أعلاه يحرس المولّد عبر عيّنة؛ وهذا يحرس **ما دخل المستودع فعلاً**.
    الفرق ليس تكراراً: عيّنة تصغر يوماً تُبطِل الأوّل صامتاً (وقد حدث)، بينما هذا
    يقيس المصنوعة الحقيقيّة بألف صفّ وبضع مئات — لا يمكن أن يصير فارغاً بالصدفة.
    ويلتقط أيضاً مساراً لا يمرّ بالمولّد أصلاً: مصنوعة أُعيد توليدها بأداة أو فرع
    قديم ثمّ التُزِمت.
    """
    import csv

    root = Path(__file__).resolve().parents[2]
    path = root / "capabilities" / "generated" / "capability_link_candidates.csv"
    rows = list(csv.DictReader(path.read_text(encoding="utf-8").splitlines()))
    assert len(rows) > 100, f"المصنوعة أصغر من أن تكشف ترتيباً ({len(rows)} صفّاً)"

    def key(row: dict) -> tuple:
        return (
            row["capability_id"],
            row["kind"],
            row["value"],
            int(row["score"]),
            row["decision"],
        )

    assert [key(r) for r in rows] == sorted(key(r) for r in rows), (
        "capability_link_candidates.csv غير مفروز بمحتواه — أُعيد توليده بترتيب "
        "مورَّث من نظام الملفّات، فسيقول `--check` «انحراف» على عدّاء آخر."
    )


def test_registry_evidence_truncation_is_declared_not_silent() -> None:
    """CAPABILITY-EVIDENCE-LISTS-TRUNCATE-SILENTLY-01 — شقّ **سجلّ الحقيقة**.

    #860 أعلن الاقتطاع في الخريطة وترك الرابط. والرابط أشدّ لأنّه يكتب
    ``capabilities/registry/capabilities.json`` نفسه، وقصُّه **أبجديّ** — فبقاء
    الشاهد كان تقرّره صدفةُ اسم الملفّ. المقيس وقتَ الاكتشاف: **٤٩٤** شاهداً
    محذوفاً صامتاً عبر ثمانِ قدرات (FM-003 وحدها ٢٠٠ واجهة و٩٦ اختباراً).

    **الحقيقةُ قبل القصّ تُقرأ من ملفّ الترشيح لا تُستنتَج من الطول.** صياغتي
    الأولى أكّدت «كلّ بُعدٍ بلغ سقفه يجب أن يُعلن قصّاً» — وذلك **أقوى من العقد**:
    السقف يُبلَغ بلا قصّ حين يكون عدد المرشّحين مساوياً له تماماً، فكانت الحالة
    قنبلةً تنفجر على شجرةٍ سليمة. أمسكتها مراجعة #861. المصدر الصحيح هو
    ``capabilities/generated/capability_link_candidates.csv``: عددُ المرشّحين
    المُطبَّقين لكلّ (قدرة، بُعد) — فالقصّ يقع ⇔ العدد يتجاوز السقف.
    """
    caps = json.loads(
        (ROOT / "capabilities/registry/capabilities.json").read_text(encoding="utf-8")
    )
    rows = caps["capabilities"] if isinstance(caps, dict) else caps
    limits = {
        "services": 8,
        "apis": 40,
        "tests": 25,
        "ui_consumers": 20,
        "mobile_consumers": 20,
    }
    kind_to_dimension = {
        "service": "services",
        "api": "apis",
        "test": "tests",
        "ui": "ui_consumers",
        "mobile": "mobile_consumers",
    }

    candidates: dict[tuple[str, str], set[str]] = {}
    with (ROOT / "capabilities/generated/capability_link_candidates.csv").open(
        encoding="utf-8", newline=""
    ) as handle:
        for row in csv.DictReader(handle):
            dimension = kind_to_dimension.get((row.get("kind") or "").strip())
            if not dimension or (row.get("decision") or "").strip() != "applied":
                continue
            key = ((row.get("capability_id") or "").strip(), dimension)
            candidates.setdefault(key, set()).add((row.get("value") or "").strip())

    undeclared: list[str] = []
    wrong_count: list[str] = []
    declared_without_truncation: list[str] = []
    for row in rows:
        cid = row.get("id")
        declared = row.get("evidence_truncated") or {}
        for dimension, limit in limits.items():
            total = len(candidates.get((cid, dimension), ()))
            expected_dropped = max(0, total - limit)
            if expected_dropped and dimension not in declared:
                undeclared.append(f"{cid}.{dimension}: {total} مرشّحاً · سقف {limit}")
            elif expected_dropped and int(declared[dimension]) != expected_dropped:
                wrong_count.append(
                    f"{cid}.{dimension}: أُعلن {declared[dimension]} والمقيس {expected_dropped}"
                )
            elif not expected_dropped and dimension in declared:
                declared_without_truncation.append(f"{cid}.{dimension} ({total}/{limit})")

    assert not undeclared, f"قصٌّ واقعٌ بلا إعلان — عاد الاقتطاع الصامت: {undeclared}"
    assert not wrong_count, f"عددُ المحذوف المُعلَن يخالف المقيس: {wrong_count}"
    assert not declared_without_truncation, (
        f"إعلانُ قصٍّ لبُعدٍ لم يُقصّ — إعلانٌ كاذب: {declared_without_truncation}"
    )


def test_the_declaration_field_is_allowed_by_the_registry_schema() -> None:
    """حقلٌ يكتبه الرابط ويرفضه المخطَّط = بوّابةٌ حمراء لا صدقٌ مُعلَن.

    المخطَّط ``additionalProperties: false`` على القدرة، فالإعلان لا يعيش بلا
    تصريحٍ فيه — وهذا الاختبار يربط الكاتب بالعقد بدل تركهما ينحرفان.
    """
    schema = json.loads(
        (ROOT / "capabilities/schema/capability-registry.schema.json").read_text(encoding="utf-8")
    )
    props = schema["$defs"]["capability"]["properties"]
    assert "evidence_truncated" in props, "الرابط يكتب حقلاً لا يُصرّح به المخطَّط"
    assert props["evidence_truncated"]["additionalProperties"]["type"] == "integer"


def test_dec006_links_execution_receipts_not_a_voice_provider_receipt() -> None:
    """DEC-006 إيصالُ طلب التنفيذ في خدمة القرار، لا إيصالُ مزوّد الصوت (مراجعة Copilot على #1176).

    كان الرمزُ ``delivery-receipt`` يطابق ``tests_v9/test_tts_voice_delivery_receipt.py``
    فيُضخّم أدلّةَ DEC-006 باختبارٍ لا يمسّ مسارَ التنفيذ. شهودُ التنفيذ تبقى مربوطة.
    """
    linker = _load_module()
    tokens = linker.RULES["DEC-006"]["tokens"]
    threshold = 2
    execution_witnesses = [
        "services/decision-service/tests/test_wx10_11b_execution_delivery_receipt.py",
        "tests_v9/test_wx10_11b_execution_delivery_receipt_contract.py",
    ]
    for path in execution_witnesses:
        assert linker.score_file(path, tokens, "DEC-006") >= threshold, path
    voice = "tests_v9/test_tts_voice_delivery_receipt.py"
    assert linker.score_file(voice, tokens, "DEC-006") < threshold


def test_discover_files_excludes_playwright_output_directories(monkeypatch, tmp_path):
    """Devin on #1591: a failing local Playwright run leaves error-context.md under
    frontend/test-results/<case>/ (gitignored). discover_files() indexed it as a test, so
    regeneration wrote paths into capabilities/registry/capabilities.json that a clean
    checkout does not have, and the registry guard rejects them in CI."""
    module = _load_module()
    registry, generated = _minimal_repo(tmp_path)
    _configure(module, tmp_path, registry, generated)

    for folder in ("test-results", "playwright-report", "blob-report"):
        leftover = tmp_path / "frontend" / folder / "case-chromium/error-context.md"
        leftover.parent.mkdir(parents=True)
        leftover.write_text("# tenant auth error context\n", encoding="utf-8")
    kept = tmp_path / "mobile/app/test-results-smart/summary.md"
    kept.parent.mkdir(parents=True)
    kept.write_text("# summary\n", encoding="utf-8")

    discovered = module.discover_files()
    leaked = [p for p in discovered if "/test-results/" in p or "-report/" in p]
    assert leaked == [], f"Playwright output leaked into discover_files(): {leaked}"
    assert "mobile/app/test-results-smart/summary.md" in discovered


def test_discover_files_skips_gitignored_files_inside_a_git_worktree(monkeypatch, tmp_path):
    """The lab on #1591: any gitignored file, not only Playwright output, reached the
    registry because discover_files() walked the raw tree. Inside a git worktree only files
    git would check out, or new files not yet added, are discovered."""
    import subprocess

    module = _load_module()
    registry, generated = _minimal_repo(tmp_path)
    _configure(module, tmp_path, registry, generated)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("local-output/\n", encoding="utf-8")
    ignored = tmp_path / "local-output/tests/test_tenant_auth.py"
    ignored.parent.mkdir(parents=True)
    ignored.write_text("def test_tenant_auth(): pass\n", encoding="utf-8")
    new_file = tmp_path / "tests/test_tenant_auth_new.py"
    new_file.parent.mkdir(parents=True, exist_ok=True)
    new_file.write_text("def test_tenant_auth_new(): pass\n", encoding="utf-8")

    discovered = module.discover_files()
    assert not any(p.startswith("local-output/") for p in discovered), discovered
    assert "tests/test_tenant_auth_new.py" in discovered


def test_outside_git_only_signed_manifest_paths_are_read_and_nothing_else(monkeypatch, tmp_path):
    """Hospital review of #1590: outside git the linker must not walk the raw tree. It
    reads only the signed release manifest's paths, as capability_mapping_engine does."""
    # Hospital review N3: stop git at tmp_path's parent, so the test is outside git even when
    # the temporary directory sits inside some repository.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    module = _load_module()
    module.ROOT = tmp_path
    signed = tmp_path / "tests/test_tenant_auth.py"
    signed.parent.mkdir(parents=True)
    signed.write_text("def test_tenant_auth(): pass\n", encoding="utf-8")
    stray = tmp_path / "local-output/tests/test_tenant_leak.py"
    stray.parent.mkdir(parents=True)
    stray.write_text("def test_tenant_leak(): pass\n", encoding="utf-8")
    manifest = tmp_path / "release/FILE_CHECKSUMS.sha256"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("0" * 64 + "  tests/test_tenant_auth.py\n", encoding="utf-8")

    assert module.discover_files() == ["tests/test_tenant_auth.py"]


def test_outside_git_without_a_signed_manifest_the_linker_refuses(monkeypatch, tmp_path):
    """No git listing and no signed manifest: refuse instead of walking the raw tree."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    module = _load_module()
    module.ROOT = tmp_path
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_tenant_auth.py").write_text("def test_x(): pass\n", encoding="utf-8")

    try:
        module.discover_files()
    except RuntimeError as exc:
        assert "fail closed" in str(exc)
    else:
        raise AssertionError("discover_files() walked the raw tree outside git")


def test_scouting_keeps_discovered_live_owner_witnesses_when_test_links_are_capped(
    monkeypatch, tmp_path
):
    module = _load_module()
    registry, generated = _minimal_repo(tmp_path)
    _configure(module, tmp_path, registry, generated)
    data = json.loads(registry.read_text(encoding="utf-8"))
    data["capabilities"][0]["id"] = "OPS-003"
    registry.write_text(json.dumps(data), encoding="utf-8")
    generic_tests = [f"tests_v9/test_scouting_{index:02}.py" for index in range(26)]
    witnesses = [
        "tests_v9/test_scouting_draft_receipts_rls_live_pg.py",
        "tests_v9/test_scouting_verification_bridge_live_pg.py",
        "tests_v9/test_scouting_verification_bridge_counterexamples_live_pg.py",
    ]
    (tmp_path / "tests_v9").mkdir()
    for path in generic_tests + witnesses:
        (tmp_path / path).write_text("def test_scouting(): pass\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--apply"])

    assert module.main() == 0
    capability = json.loads(registry.read_text(encoding="utf-8"))["capabilities"][0]
    assert capability["tests"] == sorted(generic_tests[:22] + witnesses)
    assert capability["evidence_truncated"]["tests"] == 4

    (tmp_path / witnesses[0]).unlink()
    assert module.main() == 0
    capability = json.loads(registry.read_text(encoding="utf-8"))["capabilities"][0]
    assert capability["tests"] == sorted(generic_tests[:23] + witnesses[1:])
    assert capability["evidence_truncated"]["tests"] == 3
