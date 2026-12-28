"""The local preflight must delegate authority, not copy it.

A preflight script is read as though it were the gate. That makes three failure modes
worse in a script than anywhere else, and two uploaded drafts carried all three:

* **A number typed in.** ``47 steps`` written into the script goes stale the day a
  generator is added, and it reads as measurement.
* **A hand-maintained sensitivity table.** ``SENSITIVE="docs/architecture/db_ownership.yml"``
  answers "which capabilities does this touch?" from a list somebody curated once. The
  blocking gate answers it from a map derived from the tree.
* **Volatile platform advice.** Merge mechanics (stacked PRs, merge-async, merge queues)
  change under us. They belong in the runbook, which carries a field-verification date
  and a maintenance contract — not in a tool, where nothing marks them as perishable.

And one honesty property: a local PASS is not runtime or production certification. A
script that implies otherwise manufactures exactly the claim this repository's CI
invariants exist to prevent.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/ci/preflight.sh"
CONTRACT = ROOT / "docs/architecture/preflight_required.json"


def _text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_the_script_parses_as_bash():
    """A preflight that cannot start is worse than none: it is skipped, then trusted."""
    # `text=True` alone decodes with the machine's locale — the second vector in §3.10
    # of the runbook, and this repository's own encoding guard fails the file for it.
    # The script is Arabic-commented, so under LC_ALL=C that decode raises.
    result = subprocess.run(
        ["bash", "-n", str(SCRIPT)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_authority_is_delegated_to_the_repository_sweep_and_gate():
    text = _text()
    assert "scripts/ci/verify_all_generated.py" in text, (
        "the sweep discovers its own step list from the workflows; never enumerate here"
    )
    assert "scripts/ci/pr_capability_impact_gate.py" in text
    assert "--pr-body-file" in text, (
        "reproducing the blocking decision needs the real gate on the real body"
    )


def test_no_hand_maintained_sensitivity_table():
    """The engine answers this question; a curated list only goes stale."""
    text = _text()
    assert "SENSITIVE=" not in text, (
        "جدولُ حساسيّةٍ يُصان باليد يُجيب «أيَّ قدرةٍ يمسّ هذا؟» من قائمةٍ نسّقها أحدٌ مرّة، "
        "بينما تُجيبه البوّابةُ الحاجبة من خريطةٍ مُشتقّةٍ من الشجرة — فيَبيت الجدولُ "
        "ويُقرأ قياساً. أعِد السؤالَ إلى المحرّك لا إلى قائمة."
    )
    assert "db_ownership.yml" not in text, (
        "naming a sensitive file here reinstates the table this replaced"
    )


def test_no_perishable_platform_advice_inside_the_tool():
    """Merge mechanics belong to the runbook, which dates and reviews its claims."""
    text = _text()
    for token in ("merge-async", "enqueuePullRequest", "stacked"):
        assert token not in text, f"perishable platform detail in a tool: {token!r}"


def test_the_tool_reads_no_github_state():
    """It is a local developer preflight, not a CI gate and not a decision source.

    Anything that depends on live GitHub state — open PRs, green status, merge order —
    is volatile by nature and must not become part of the governance definition. Those
    judgements live in the runbook (§3.21), which carries a review date. What runs here
    must be locally reproducible facts only.
    """
    text = _text()
    for token in ("api.github.com", "gh pr", "gh api", "list_pull_requests", "GITHUB_TOKEN"):
        assert token not in text, f"GitHub state read inside a local tool: {token!r}"
    # `git fetch` is allowed: it yields a git fact (a ref), not a platform judgement —
    # and `--no-fetch` keeps even that optional for fully offline runs.
    assert "--no-fetch" in text


def test_it_refuses_an_archive_instead_of_reporting_false_green():
    """Measured: a full package was built on an archive with no .git and looked green.

    Without git metadata the generators fall back to the signed manifest, so drift
    cannot be seen — the sweep reports success about a question it could not ask.
    """
    text = _text()
    assert "git rev-parse --show-toplevel" in text
    assert "[ -d .git ] || [ -f .git ]" in text
    assert text.count("أخضر كاذباً") >= 2, "the refusal must say why, in both branches"


def test_a_missing_gate_script_is_a_coverage_loss_not_a_test_failure():
    text = _text()
    assert "require_file" in text
    assert "سكربت بوّابة مفقود" in text


def test_skips_are_counted_and_the_summary_refuses_to_overclaim():
    """`Green` here means "what was measured passed", never "CI will be green"."""
    text = _text()
    assert "skipped=$((skipped + 1))" in text, "a skipped gate must be counted, not swallowed"
    assert "لم تُقَس" in text
    # **الخاصّيّة هي رفضُ الادّعاء، لا سلسلةٌ عدديّة بعينها.**
    #
    # كانت هذه الحالة تشترط ورودَ «٢٦١» و«٨٦» حرفيّاً في `preflight.sh`. والعددان
    # لقطةٌ مؤرَّخة — أي أنّ الاختبار كان **يفرض بقاءَ لقطةٍ بائتةٍ في وثيقةٍ حيّة**،
    # ويجعل تحديثَها انحداراً. وذاك المسمار هو الحارسُ الثالث الذي كان يُثبّت الأعداد
    # المنقولة، بعد `CLAUDE.md` والـrunbook.
    #
    # فالمقيسُ الآن ما أرادته الحالةُ فعلاً: أن يُقرّ الملخّصُ بأنّ التغطية **جزئيّة**
    # وأن يُحيل إلى مصدرٍ مولَّد بدل نقل رقمٍ يبيت. واللقطاتُ المؤرَّخة موضعُها
    # `sahool-brain/reports/guard_surface_ledger.md` مقيَّدةً بـSHA وبصمةِ الكتالوج.
    # ثلاثُ خصائصَ لا صياغة: **تصنيفٌ** + **مرجعان** + **منعُ اللقطة العدديّة**.
    # وتثبيتُ جملةٍ كاملةٍ كان سيجعل هذه الحالةَ حارسَ صياغةٍ — أي نفسَ العطل بوجهٍ آخر.
    assert "أقلّيّة" in text, "الملخّص يجب أن يُصنّف التغطية أقلّيّةً"
    assert "GUARD_CATALOGUE" in text, "ويُحيل إلى المصدر المولَّد بدل نقل عددٍ يبيت"
    assert "§٣.١٧" in text, "ويُسمّي القسم الذي يقيس النسبة"

    # والثالثةُ هي التي كانت غائبةً حين أُصلِحت الحالة أوّلَ مرّة: بلاها يبقى الملفُّ
    # قادراً على استعادة لقطةٍ عدديّةٍ **إلى جانب** التصنيف، فيمرّ الاختبارُ وقد عاد
    # العطل. والمقيسُ **شكلُ اللقطة** (عددٌ ملاصقٌ لاسم المعدود) لا وجودُ الأرقام:
    # `§٣.١٧` و`ci.yml:536` و«١٫٦ث» أرقامٌ مشروعة، وحظرُها كان سيجعل الحارسَ إزعاجاً.
    snapshot = re.compile(
        r"[٠-٩0-9]{2,}\s*(?:بوّابة|بوّابات|حارس|حارساً)|(?:يغطّي|تغطّي|منها)\s*[٠-٩0-9]{2,}"
    )
    found = snapshot.findall(text)
    assert not found, (
        f"لقطةٌ عدديّةٌ يدويّةٌ لعدد الحرّاس/التغطية عادت إلى وثيقةٍ حيّة: {found}. "
        "المصدرُ المُلزِم هو GUARD_CATALOGUE المولَّد، واللقطاتُ المؤرَّخة موضعُها "
        "sahool-brain/reports/guard_surface_ledger.md مقيَّدةً بـSHA وبصمة الكتالوج"
    )
    assert "ادفع بثقة" not in text, (
        "أخضرُ هذه الأداة يعني «ما قِيس مرّ» لا «CI ستخضرّ» — وهي تغطّي أقلّيّةَ البوّابات "
        "(§٣.١٧). فعبارةٌ تدعو إلى الثقة تُحوّل قياساً جزئيّاً إلى إذنِ دفع، وهو الادّعاءُ "
        "الذي وُجِدت ثوابتُ CI في هذا المستودع لتمنعه."
    )


def test_it_reports_index_state_not_only_untracked_files():
    """An unstaged edit to a tracked file hides drift exactly as an untracked file does."""
    text = _text()
    assert "git ls-files --others --exclude-standard" in text
    assert "git diff --name-only" in text
    assert "git diff --cached --name-only" in text


def test_a_leaked_test_probe_fails_the_fast_tier_instead_of_warning():
    """Measured twice: an untracked probe left the tree, and the tool called it green.

    ``test_api_versioning_policy_guard`` injects an unadjudicated route, *deliberately
    regenerates the inventories* to prove regeneration does not launder it, then restores
    in ``finally`` — and ``finally`` does not survive an interrupt. What is left behind is
    ``_probe_unadjudicated_route.py`` plus drifted generated inventories.

    The first time, that leak was read as a real unauthorized route and cost an external
    certification round nineteen misattributed failures. ``probe_leak_guard.py`` was
    written to name it in one line, and it blocks in CI (``ci.yml:536``).

    It happened again anyway, because the local preflight never called it: step ٠ب prints
    a generic ``⚠ untracked file`` — a warning, not a failure — so ``--fast`` reported
    ``إخفاقات=0`` on a tree CI would block, and the defect resurfaced later as eleven
    ``pytest -m unit`` failures on route-derived inventories. Eleven symptoms instead of
    one named cause. The guard existed; the question was never asked locally.

    So the assertion is placement, not presence: it must run inside the fast tier, before
    the early exit, where the untracked-file warning it explains is printed.

    And placement is anchored on the **invocation**, never on the bare path. The bare path
    also appears in ``require_file`` and would appear in any comment that names the guard —
    so ``text.index(path)`` could later resolve to prose above the step while the executed
    line sits below the early exit, and the assertion would pass on a tier that never runs
    it. That is the same class this whole file exists to reject: an assertion that stops
    measuring what it claims. Uniqueness is asserted too, so a second invocation cannot
    make ``index`` ambiguous again.
    """
    text = _text()
    invocation = "python3 scripts/ci/probe_leak_guard.py"
    assert invocation in text, (
        "a guard that blocks in CI but is never invoked locally lets the tree be pushed "
        "on the green of a tool that did not ask"
    )
    assert text.count(invocation) == 1, (
        "two invocations make the placement check read whichever comes first — pick one"
    )
    fast_exit_at = text.index('if [ "$TIER" = fast ]')
    assert text.index(invocation) < fast_exit_at, (
        "the leak must be named in --fast: the tier developers actually run before pushing"
    )
    assert text.index("require_file scripts/ci/probe_leak_guard.py") < fast_exit_at, (
        "a missing guard must be named a coverage loss inside the tier that runs it"
    )
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    assert "scripts/ci/probe_leak_guard.py" in contract["required_scripts"], (
        "deleting the guard must be named a coverage loss, not read as a passing gate"
    )


def test_the_mutation_guard_plants_locally_and_not_only_validates_its_spec():
    """Measured: the half that blocks in CI was the half never run locally.

    ``guard_mutation_guard.py`` has two halves. Bare, it validates the *specification*
    — every registered mutation names a real anchor and a real test. With ``--run`` it
    **plants** each defect and asserts the named test turns red. Only the second half
    measures anything; the first reads a document.

    ``preflight.sh`` called the bare form and ``preflight_required.json`` listed the
    script, so the contract was satisfied by name while nothing was ever planted. CI runs
    ``--run`` (``ci.yml:743``), so the two disagreed — and the disagreement shipped: a
    second check added to ``knowledge_relation_registry_guard.py`` fails in a temporary
    root, so ``test_zero_relations_checked_fails_closed`` began passing on a ``SystemExit``
    raised by *that* check instead of the gate it claims to guard. Mutation ``[6]``
    survived, ``--fast`` said ``إخفاقات=0``, and *Unit Tests* failed on run 96216401333.

    Planting all 265 mutations costs ~38 minutes and fits no tier, so the step is scoped
    to guards the change actually touched — 11 seconds for one guard, nothing when none
    were touched. That scoping is the reason it can live in ``--fast``, and ``--fast`` is
    the tier this must live in: it is the one developers run before pushing.

    The assertion is therefore placement *and* derivation. A hard-coded guard name would
    measure one guard forever and read as coverage for all of them, so the invocation must
    pass a variable — the same "green about a question never asked" this file rejects.
    """
    text = _text()
    invocation = "python3 scripts/ci/guard_mutation_guard.py --run --only"
    assert invocation in text, (
        "the planting half blocks in CI; a preflight that only validates the spec reports "
        "green on a tree CI rejects"
    )
    assert text.count(invocation) == 1, (
        "two invocations make the placement check read whichever comes first — pick one"
    )
    fast_exit_at = text.index('if [ "$TIER" = fast ]')
    assert text.index(invocation) < fast_exit_at, (
        "planting must run in --fast: the tier that was green when the defect was pushed"
    )
    planted = text[text.index(invocation) : text.index(invocation) + 120]
    assert '"$_g"' in planted, (
        "a hard-coded guard name measures one guard and is read as covering all of them — "
        "the target must be derived from what the change touched"
    )
    assert "python3 scripts/ci/guard_mutation_guard.py\n" in text, (
        "the spec-validating half is cheap and still wanted — this replaces neither half"
    )
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    assert "scripts/ci/guard_mutation_guard.py" in contract["required_scripts"], (
        "deleting the guard must be named a coverage loss, not read as a passing gate"
    )


def test_the_non_ascii_fixture_guard_runs_in_the_fast_tier_not_only_inside_the_suite():
    """Measured a fourth time — and the fourth time cost a full CI round.

    ``NON-ASCII-TEST-FIXTURE-PATH-BREAKS-C-LOCALE-01`` landed in #820, then #824, then in
    the guard written to stop it, and then in ``test_resilient_apt_install.py`` — all four
    with the same literal shape: an Arabic name for a file asserted to be *absent*, where
    the Arabic is decoration and not a property under test.

    The guard exists and blocks. But it is a pytest test, so it only runs inside step ٨أ —
    a suite measured at 11m27s, outside ``--fast``. The tree was therefore pushed on the
    green of a tool that never asked the question: a 53-minute CI round to learn something
    a 1.6-second step answers locally. That is exactly the class ٢ج was added for, one line
    above it — a cheap static guard locked inside an expensive tier.

    Placement is anchored on the **invocation**, never the bare path: the path also occurs
    in this rationale and in the contract, so ``index`` on the path could resolve to prose
    above the step while the executed line sits below the early exit — an assertion that
    stopped measuring what it claims. Uniqueness is asserted so a second invocation cannot
    make ``index`` ambiguous again.
    """
    text = _text()
    invocation = "python3 -m pytest -q tests_v9/test_non_ascii_fixture_path_guard.py"
    assert invocation in text, (
        "a guard that only runs inside the 11-minute suite cannot be what --fast measured"
    )
    assert text.count(invocation) == 1, (
        "two invocations make the placement check read whichever comes first — pick one"
    )
    assert text.index(invocation) < text.index('if [ "$TIER" = fast ]'), (
        "it must run in --fast: the tier developers actually run before pushing"
    )
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    assert "tests_v9/test_non_ascii_fixture_path_guard.py" in contract["required_tests"], (
        "deleting the guard must be named a coverage loss, not read as a passing gate"
    )


def test_the_locale_decoding_guard_runs_in_the_fast_tier_not_only_inside_the_suite():
    """نفسُ حُجّة ٢د، ومقيسةٌ على حادثةٍ بعينها لا على احتمال.

    ``GUARD-DIES-PRINTING-ITS-OWN-SUCCESS-UNDER-C-LOCALE-01``: الحارس قائمٌ ويحجب، وهو
    اختبارُ pytest فلا يعمل إلّا في ٨أ — جناحٌ مقيسُه ٣٦٢ث.

    والقياس على #886: مرّ ``--fast`` **أخضر** على شجرةٍ حمّرها الجناحُ الكامل — أربعةُ
    مواضع ``subprocess(text=True)`` بلا ``encoding``. والأدهى أنّ الصنف نفسه أُصلِح على
    #884 في الجلسة نفسها ثمّ أُعيد بتبنّي شيفرةٍ واردة: القراءةُ لم تمسكه، والمسحُ
    أمسكه بعد ستّ دقائق كان يكفيها ٤٫٦ث في هذه الطبقة.

    **والإرساء على الاستدعاء لا على المسار** — نفسُ درس ٢د: المسارُ يرد في هذا الشرح
    وفي العقد، فالإرساءُ عليه قد يُطابِق نثراً فوق الخطوة بينما السطرُ المنفَّذ تحت
    الخروج المبكر، فيصير التأكيدُ يقيس غيرَ ما يدّعي.

    **ويُثبَّت الحدُّ المُعلَن أيضاً:** الاختبارُ الحاجب وحده في الطبقة السريعة، لا
    الملفّ كلُّه — فلو استُبدِل بالملفّ لصار ١٧٫٧ث بدل ٤٫٦ث بلا قرارٍ معلَن.
    """
    text = _text()
    node = "tests_v9/test_text_encoding_locale.py::test_no_new_file_decodes_text_with_the_machines_locale"
    invocation = f"python3 -m pytest -q {node}"
    assert invocation in text, "حارسٌ لا يعمل إلّا داخل جناح ٣٦٢ث لا يمكن أن يكون ما قاسه `--fast`"
    assert text.count(invocation) == 1, "استدعاءان يجعلان فحصَ الموضع يقرأ أوّلَهما — اختر واحداً"
    assert text.index(invocation) < text.index('if [ "$TIER" = fast ]'), (
        "يجب أن يعمل في `--fast`: الطبقةُ التي يُشغّلها المطوّر قبل الدفع"
    )
    # الحدُّ مقصود: الملفُّ كلُّه ثلاثةُ أضعاف الكلفة، وحارسا التملّص يبقيان في ٨أ.
    #
    # **والفحصُ سطريٌّ لا مطابقةُ نصّ — وأوّلُ صياغةٍ لي هنا مرّت على العطل الذي كُتِبت
    # لمنعه.** كانت `"-q …locale.py " not in f"{text} "` تشترط **مسافةً** بعد المسار،
    # وسطرُ الاستدعاء ينتهي بسطرٍ جديد لا بمسافة. فزُرِع استدعاءُ الملفّ كلِّه **بجانب**
    # العقديّ فمرّ التأكيدُ صامتاً — والذيلُ المضاف `f"{text} "` لا يُنقِذ إلّا لو كان
    # الاستدعاءُ آخِرَ حرفٍ في الملفّ. أمسكها مراجعٌ آليّ على #888، وأُثبِتت بالزرع.
    #
    # والصياغةُ الحاليّة تقرأ **أسطرَ التنفيذ** (`run …`) وتشترط أن يحمل كلُّ ذكرٍ
    # للملفّ عقدةً (`::`) — فلا تتعلّق بما يلي المسار، ولا يُخفيها سطرٌ جديد.
    executed = [
        line
        for line in text.splitlines()
        if line.lstrip().startswith("run ") and "tests_v9/test_text_encoding_locale.py" in line
    ]
    assert len(executed) == 1, (
        f"استدعاءٌ منفَّذٌ واحدٌ لهذا الملفّ لا أكثر — وُجِد {len(executed)}: {executed}"
    )
    assert "tests_v9/test_text_encoding_locale.py::" in executed[0], (
        "الطبقةُ السريعة تحمل الاختبارَ الحاجب وحده — الملفّ كلُّه قرارُ كلفةٍ آخر"
    )
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    assert "tests_v9/test_text_encoding_locale.py" in contract["required_tests"], (
        "حذفُ الحارس يجب أن يُسمّى فقدَ تغطية، لا أن يُقرَأ بوّابةً مارّة"
    )


def test_the_duplicate_gap_row_guard_runs_in_the_fast_tier():
    """DUPLICATE-GAP-ROW-GUARD-ABSENT-FROM-PREFLIGHT-01 — الموضعُ، لا الوجود.

    صفّان بالمعرّف `SOIL-MOISTURE-UNIT-IDENTITY-01` عاشا في `gaps/registry.md` عبر
    التزامين (`e5b7f39e` ثمّ `a7d64adf`) ومرّ `--fast` أخضرَ عليهما، بينما
    `brain_duplicate_gap_identity_guard.py` **يراهما**. كان موصولاً في
    `no-report-only-change.yml` وحدَه — فالسؤالُ لم يُطرَح محلّيّاً قطّ، والتقطه
    المالكُ بالعين. نفسُ صنف ٠ج و٢د و٢و: حارسٌ قائمٌ لا يُستدعى في الطبقة التي
    يُشغّلها المطوّر قبل الدفع.

    الإرساءُ على **الاستدعاء** لا على المسار: المسارُ يرد في `require_file` وفي
    التعليق وفي العقد، فالإرساءُ عليه قد يُطابِق نثراً فوق الخروج المبكر.
    """
    text = _text()
    invocation = "python3 scripts/ci/brain_duplicate_gap_identity_guard.py"
    assert invocation in text, (
        "حارسٌ يحجب على PR ولا يُستدعى محلّيّاً يترك الشجرةَ تُدفَع على أخضرِ أداةٍ لم تسأله"
    )
    assert text.count(invocation) == 1, "استدعاءان يجعلان فحصَ الموضع يقرأ أوّلَهما — اختر واحداً"
    fast_exit_at = text.index('if [ "$TIER" = fast ]')
    assert text.index(invocation) < fast_exit_at, (
        "يجب أن يعمل في `--fast`: الطبقةُ التي يُشغّلها المطوّر قبل الدفع"
    )
    assert (
        text.index("require_file scripts/ci/brain_duplicate_gap_identity_guard.py") < fast_exit_at
    ), "غيابُ الحارس يجب أن يُسمّى تقلّصَ تغطية داخل الطبقة التي تُشغّله"
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    assert "scripts/ci/brain_duplicate_gap_identity_guard.py" in contract["required_scripts"], (
        "حذفُ الحارس يجب أن يُسمّى فقدَ تغطية، لا أن يُقرَأ بوّابةً مارّة"
    )


def _shipped_function(name: str) -> str:
    """يستخرج تعريفَ دالّةٍ من `preflight.sh` **المشحون** — لا نسخةً منه في الاختبار."""
    text = _text()
    start = text.index(f"\n{name}() {{") + 1
    end = text.index("\n}\n", start) + 3
    return text[start:end]


def _shipped_invocation(path: str) -> str:
    """أسطرُ التنفيذ التي تذكر المسار (مع سطرِ الاستمرار الذي يسبقها) — لا التعليقات."""
    lines = _text().splitlines()
    picked: list[str] = []
    for i, line in enumerate(lines):
        if line.lstrip().startswith("#") or path not in line:
            continue
        if i > 0 and lines[i - 1].rstrip().endswith("\\") and lines[i - 1] not in picked:
            picked.append(lines[i - 1])
        picked.append(line)
    assert picked, f"لا سطرَ تنفيذٍ يذكر {path}"
    return "\n".join(picked) + "\n"


_DUP_GUARD = "scripts/ci/brain_duplicate_gap_identity_guard.py"
_CLEAN_REGISTRY = "| GAP-AA-01 | حالة |\n| GAP-BB-01 | حالة |\n"
_DUPLICATE_REGISTRY = (
    "| GAP-AA-01 | حالة أولى |\n| GAP-BB-01 | فاصل |\n| GAP-AA-01 | حالة ثانية |\n"
)


def _run_shipped_step(tmp_path: Path, registry: str, *, with_guard: bool) -> tuple[int, int, str]:
    """يُشغّل `require_file`/`run` **المشحونتين** وسطرَ استدعاء ٦د **المشحون** في جذرٍ مؤقّت.

    الجذرُ يحمل نسخةً من الحارس الحقيقيّ (يحلّ جذرَه من موضع ملفّه) والملفّاتِ
    الأربعةَ التي يفحصها. المقيسُ عدّادا `failures`/`skipped` كما يقرؤهما الملخّص.
    """
    import shutil
    import subprocess as sp

    root = tmp_path / "root"
    (root / "scripts/ci").mkdir(parents=True)
    (root / "sahool-brain/gaps").mkdir(parents=True)
    (root / "sahool-brain/decisions").mkdir(parents=True)
    if with_guard:
        shutil.copy(ROOT / _DUP_GUARD, root / _DUP_GUARD)
    (root / "sahool-brain/gaps/registry.md").write_text(registry, encoding="utf-8")
    for other in ("sahool-brain/hot.md", "sahool-brain/log.md", "sahool-brain/decisions/ledger.md"):
        (root / other).write_text("# لا عناوين\n", encoding="utf-8")
    script = (
        "set -u\nfailures=0\nskipped=0\n"
        + _shipped_function("init_step_log")
        + "init_step_log\n"
        + _shipped_function("require_file")
        + _shipped_function("run")
        + _shipped_invocation(_DUP_GUARD)
        + 'printf \'COUNTS failures=%s skipped=%s\\n\' "$failures" "$skipped"\n'
    )
    python_dir = str(Path(sys.executable).parent)
    proc = sp.run(
        ["bash", "-s"],
        input=script,
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={
            "PATH": f"{python_dir}:/usr/bin:/bin",
            "PYTHONIOENCODING": "utf-8",
            "HOME": str(root),
            "TMPDIR": str(tmp_path),
        },
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    counts = re.search(r"COUNTS failures=(\d+) skipped=(\d+)", proc.stdout)
    assert counts, proc.stdout + proc.stderr
    return int(counts.group(1)), int(counts.group(2)), proc.stdout


def test_a_duplicate_registry_row_reddens_the_fast_tier(tmp_path):
    """شرطُ الإغلاق الأوّل: الشكلُ المقيس (صفّان غيرُ متلاصقين) يرفع `failures`."""
    failures, skipped, out = _run_shipped_step(tmp_path, _DUPLICATE_REGISTRY, with_guard=True)
    assert failures == 1, out
    assert skipped == 0, out
    assert "duplicate gap ROW" in out, "سببُ الحمرة يجب أن يظهر في مخرج الخطوة لا في ملفّ جانبيّ"


def test_a_missing_duplicate_guard_is_a_coverage_loss_not_a_skip(tmp_path):
    """شرطُ الإغلاق الثاني: حذفُ السكربت يُحسَب فشلاً مُسمًّى، لا تخطّياً ولا خطأَ تشغيل."""
    failures, skipped, out = _run_shipped_step(tmp_path, _DUPLICATE_REGISTRY, with_guard=False)
    assert failures == 1, out
    assert skipped == 0, "التخطّي يُقرأ «لم يُقَس»؛ الغيابُ تقلّصُ تغطيةٍ ويجب أن يُحمِّر"
    assert "سكربت بوّابة مفقود" in out, out
    assert "✗ فشل (" not in out, "فشلُ تشغيلٍ عامّ يُقرأ خطأً برمجيّاً لا تقلّصاً — الغيابُ يُسمّى باسمه"


def test_a_clean_registry_passes_the_shipped_step(tmp_path):
    """شرطُ الإغلاق الثالث: الحالةُ النظيفة تمرّ — وإلّا كان الحارس يُعطَّل في أوّل يوم."""
    failures, skipped, out = _run_shipped_step(tmp_path, _CLEAN_REGISTRY, with_guard=True)
    assert (failures, skipped) == (0, 0), out
    assert "✓" in out


def test_the_platform_module_budget_ratchet_runs_in_the_fast_tier():
    """PREFLIGHT-BLIND-TO-PLATFORM-SERVICE-TESTS-01 — الموضعُ لا الوجود، للمرّة الخامسة.

    وظيفةُ *Platform Unit Tests* المطلوبة تُشغّل `services/sahool-platform/tests`، ولم تكن
    أيُّ طبقةٍ هنا تُشغّله. مقيس على #985: `--fast` والافتراضيّةُ 0/0 محلّيّاً وCI أحمر
    لأنّ `api/request_dates.py` رفع عددَ وحدات المنصّة من 680 إلى 681 — راتشِتٌ يعدّ
    ملفّاتٍ بلا استيراد، أقلُّ من ثانية، وكان محبوساً في جناحٍ لا يُسأل. نفسُ صنف ٢د/٢و.
    الإرساءُ على الاستدعاء لا المسار (المسارُ يرد في العقد وفي التعليق).
    """
    text = _text()
    invocation = (
        "python3 -m pytest -q -p no:cacheprovider "
        "services/sahool-platform/tests/test_p0_platform_module_growth_guard.py"
    )
    assert invocation in text, "راتشِتٌ يحجب في CI ولا يُسأل محلّيّاً يترك الشجرةَ تُدفَع على أخضرٍ لم يقسه"
    assert text.count(invocation) == 1, "استدعاءان يجعلان فحصَ الموضع يقرأ أوّلَهما — اختر واحداً"
    assert text.index(invocation) < text.index('if [ "$TIER" = fast ]'), (
        "يجب أن يعمل في `--fast`: الطبقةُ التي يُشغّلها المطوّر قبل الدفع"
    )
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    assert (
        "services/sahool-platform/tests/test_p0_platform_module_growth_guard.py"
        in contract["required_tests"]
    ), "حذفُ الراتشِت يجب أن يُسمّى فقدَ تغطية، لا أن يُقرَأ بوّابةً مارّة"


@pytest.mark.parametrize(
    "invocation, script",
    [
        (
            "python3 scripts/ci/generate_service_inventory.py --check",
            "scripts/ci/generate_service_inventory.py",
        ),
        (
            "python3 scripts/release/validate_release_package.py --root .",
            "scripts/release/validate_release_package.py",
        ),
        (
            "python3 scripts/ci/platform_route_ownership_guard.py",
            "scripts/ci/platform_route_ownership_guard.py",
        ),
    ],
)
def test_the_commonest_generated_drift_is_caught_in_the_fast_tier(invocation, script):
    """PREFLIGHT-FAST-BLIND-TO-GENERATED-DRIFT-01 — الموضعُ لا الوجود.

    إحصاءُ 2026-11-13 (آخر ١٠٠٠ تشغيل PR مكتمل، ٧٠ وظيفة فاشلة): ٥٢ منها سقطت بثلاثة
    أصناف — جردُ خدماتٍ لم يُعَد توليدُه، وبصماتُ إصدارٍ بائتة، ومراسي أسطر
    `platform_extraction_map.json`. مكنسةُ ٧ تكشفها لكنّها ~٢٥٧ ث بعد الخروج المبكر، فمرّ
    `--fast` على خمسة رؤوسٍ أحمرت في CI دون ذكرها. هذه الثلاثة ~٩ ث للقراءة فقط.
    """
    text = _text()
    assert invocation in text, "صنفٌ أسقط أكثرَ وظائف الـPR ولا يُسأل في الطبقة التي تسبق الدفع"
    assert text.count(invocation) == 1, "استدعاءان يجعلان فحصَ الموضع يقرأ أوّلَهما — اختر واحداً"
    fast_exit_at = text.index('if [ "$TIER" = fast ]')
    assert text.index(invocation) < fast_exit_at, (
        "يجب أن يعمل في `--fast`: الطبقةُ التي يُشغّلها المطوّر قبل الدفع"
    )
    assert text.index(f"require_file {script}") < fast_exit_at, (
        "سكربتٌ مفقود يجب أن يُعَدّ فقدَ تغطية في الطبقة نفسها لا أن يُتخطّى صامتاً"
    )
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    assert script in contract["required_scripts"], (
        "حذفُه يجب أن يُسمّى فقدَ تغطية، لا أن يُقرَأ بوّابةً مارّة"
    )


def test_the_capability_reminder_matches_the_workflow_trigger():
    """الأداةُ تقول ما يفعله الـworkflow: `capability-governance.yml` يستمع لـ`edited` منذ
    #964، فتعديلُ المتن يُطلِق البوّابة من جديد. قالت `preflight.sh` العكسَ في موضعين، ومَن
    عمل به أعاد التشغيل يدويّاً فوق تشغيلٍ أطلقه التعديل (ازدواجٌ مقيس على #1401 و#1409)."""
    workflow = (ROOT / ".github/workflows/capability-governance.yml").read_text(encoding="utf-8")
    listens = bool(re.search(r"pull_request:\s*\n\s*types:\s*\[[^\]]*\bedited\b", workflow))
    text = _text()
    claims_not = "لا تستمع لـ edited" in text
    assert not (listens and claims_not), "الأداة تنفي ما يفعله الـworkflow: صحّح التذكير"
    assert not (not listens and not claims_not and "يستمع لـ edited" in text), (
        "الـworkflow لم يعد يستمع لـ edited: صحّح التذكير ليقول ذلك"
    )


def test_the_derived_pr_body_lines_are_printed_in_the_fast_tier_too():
    """PREFLIGHT-FAST-DOES-NOT-DERIVE-CAPABILITY-IMPACT-01 — الموضعُ لا الوجود.

    إحصاءُ 2026-11-13: ٨ من ٧٠ وظيفة PR فاشلة كانت `capability-registry` بمتنٍ بلا سطر
    `Capability-Impact` صحيح، والسطرُ المشتقّ لم يكن يُطبَع إلّا بعد الخروج المبكر.
    دالّةٌ واحدة تستدعيها الطبقتان، فلا يتباعد نصّاهما.
    """
    text = _text()
    fast_exit_at = text.index('if [ "$TIER" = fast ]')
    definition = text.index("suggest_pr_body_lines() {")
    assert definition < fast_exit_at, "الدالّة يجب أن تُعرَّف قبل أن تستدعيها الطبقة السريعة"
    body = text[definition : text.index("\n}\n", definition)]
    command = (
        'scripts/ci/pr_capability_impact_gate.py --base "$BASE" --head HEAD --allow-dirty-tree'
    )
    assert command in body, "السطرُ يُشتقّ من البوّابة نفسها: خرائطُ الأساس مع خرائط الرأس"
    assert "scripts/ci/railway_deploy_impact.py" in body
    calls = [
        i
        for i in range(len(text))
        if text.startswith("suggest_pr_body_lines\n", i)
        and not text.startswith("suggest_pr_body_lines() {", i)
    ]
    assert len(calls) == 2, "استدعاءٌ في الطبقة السريعة وآخر في الافتراضيّة"
    fast_block = text[fast_exit_at : text.index("exit 0", fast_exit_at)]
    assert "suggest_pr_body_lines" in fast_block, "يجب أن يُطبَع في `--fast`: الطبقةُ التي تسبق الدفع"
    assert text.count(command) == 1, "نسخةٌ ثانية من الاشتقاق تتباعد"


def test_the_platform_suite_runs_in_ci_form_in_the_default_tier():
    """الجناحُ كاملاً يُشغَّل كما تُشغّله CI (`services/sahool-platform` + `PYTHONPATH=.`)
    في الطبقة الافتراضيّة — بعد الخروج المبكر لأنّ كلفتَه في CI ~٩٠ ث لا تُناسب `--fast`."""
    text = _text()
    executed = [
        line
        for line in text.splitlines()
        if "cd services/sahool-platform && PYTHONPATH=. python3 -m pytest" in line
    ]
    assert len(executed) == 1, f"استدعاءٌ منفَّذٌ واحدٌ للجناح — وُجِد {len(executed)}: {executed}"
    assert text.index(executed[0]) > text.index('if [ "$TIER" = fast ]'), (
        "الجناحُ الكامل قرارُ كلفةٍ يخصّ الطبقةَ الافتراضيّة لا السريعة"
    )


def _extract_block(marker: str) -> str:
    """يستخرج كتلة heredoc مشحونة من preflight.sh بعلامتها — لا نسخةً منها."""
    text = _text()
    start_at = text.index(f"<<'{marker}'")
    start = text.index("\n", start_at) + 1
    end = text.index(f"\n{marker}", start)
    return text[start:end]


def _run_pin_block(
    tmp_path: Path, pin: str | None, *, write_requirements: bool = True
) -> subprocess.CompletedProcess[str]:
    (tmp_path / "services/sahool-platform/api").mkdir(parents=True)
    if write_requirements:
        requirements = ["httpx>=0.28", "pydantic==2.13.4"]
        if pin is not None:
            requirements.insert(1, f"fastapi=={pin}")
        (tmp_path / "services/sahool-platform/api/requirements.txt").write_text(
            "\n".join(requirements) + "\n", encoding="utf-8"
        )
    # The pin logic is under test, not the child's stderr encoding under C locale.
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-"],
        input=_extract_block("PINPY"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=tmp_path,
        env=env,
        timeout=120,
    )


def test_the_platform_suite_is_skipped_loudly_when_fastapi_differs_from_the_pin(tmp_path):
    """**الشرطُ مقيسٌ لا احتياط:** FastAPI 0.141 يُدرِج الراوترات كسولةً (`_IncludedRouter`)
    فيصير `app.routes` معتماً و٣٢ اختبارَ «مسارٌ مُسجَّل» تحمرّ لسببٍ بيئيّ، بينما CI يثبّت
    إصدارَ `api/requirements.txt`. الكتلةُ المشحونة تُشغَّل على متطلّباتٍ مُختلَقة: تطابقٌ ⇒ 0،
    اختلافٌ ⇒ غيرُ صفر — فيُعَدّ الجناحُ «لم يُقَس» بدل حمرةٍ تُقرأ شيفريّة."""
    import fastapi

    assert _run_pin_block(tmp_path / "match", fastapi.__version__).returncode == 0
    mismatch = _run_pin_block(tmp_path / "mismatch", "0.0.1")
    assert mismatch.returncode != 0, "إصدارٌ مختلفٌ يجب أن يُخرِج الجناحَ إلى التخطّي المُعلَن لا أن يُشغّله"
    assert "إصدارُ FastAPI المثبَّت" in mismatch.stderr
    text = _text()
    skip_at = text.index('echo "   ⊘ متخطّاة: ${pin_check_reason')
    assert "skipped=$((skipped + 1))" in text[skip_at : skip_at + 400], (
        "التخطّي يجب أن يُعَدّ في عدّاد المتخطّاة لا أن يُبتلَع"
    )


def test_the_platform_suite_skip_reason_names_non_version_pin_failures(tmp_path):
    missing_requirements = _run_pin_block(tmp_path / "missing-reqs", None, write_requirements=False)
    assert missing_requirements.returncode != 0
    assert "تعذّرت قراءة" in missing_requirements.stderr
    assert "إصدارُ FastAPI المثبَّت" not in missing_requirements.stderr


CONSTRAINTS = ROOT / "constraints-ci-tools.txt"


def _run_ruff_pin_block(
    tmp_path: Path,
    *,
    constraint_pins: list[str] | None,
    installed: str | None,
    workflow_install: str | None = "pip install -c constraints-ci-tools.txt ruff mypy PyYAML",
) -> subprocess.CompletedProcess[str]:
    """يُشغّل كتلةَ شرط ruff المشحونة على شجرةٍ مُختلَقة و`ruff` مُختلَق في `PATH`.

    `constraint_pins=None` ⇒ لا ملفّ قيودٍ أصلاً · `installed=None` ⇒ لا `ruff` في المسار ·
    `workflow_install=None` ⇒ `ci.yml` بلا سطر تثبيتٍ لـruff.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    if constraint_pins is not None:
        body = "# ملفُّ قيودٍ مُختلَق للقياس\n"
        body += "".join(f"ruff=={pin}\n" for pin in constraint_pins)
        (tmp_path / "constraints-ci-tools.txt").write_text(body, encoding="utf-8")

    (tmp_path / ".github/workflows").mkdir(parents=True)
    workflow = "jobs:\n  lint:\n    steps:\n"
    # تعليقٌ يذكر الأمرَ حرفيّاً — يجب ألّا يُعَدّ أمراً. وقع هذا فعلاً أثناء البناء.
    workflow += "      # ثبّت إصدار ruff: `pip install ruff` (طليق) يجلب أحدث إصدار\n"
    if workflow_install is not None:
        workflow += f"      - run: {workflow_install}\n"
    (tmp_path / ".github/workflows/ci.yml").write_text(workflow, encoding="utf-8")

    env = dict(os.environ)
    if installed is not None:
        binder = tmp_path / "bin"
        binder.mkdir(parents=True, exist_ok=True)
        shim = binder / "ruff"
        shim.write_text(f'#!/bin/sh\necho "ruff {installed}"\n', encoding="utf-8")
        shim.chmod(0o755)
        env["PATH"] = f"{binder}:{env['PATH']}"
    else:
        # مسارٌ خالٍ عمداً: الكتلةُ يجب أن تقول «تعذّر تشغيل ruff» لا أن تنهار.
        empty = tmp_path / "empty-bin"
        empty.mkdir(parents=True, exist_ok=True)
        env["PATH"] = str(empty)

    # Preserve Arabic error messages in the child even when the parent uses C locale.
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-"],
        input=_extract_block("RUFFPINPY"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=tmp_path,
        env=env,
        timeout=120,
    )


def test_the_lint_gate_is_skipped_loudly_when_ruff_differs_from_the_ci_pin(tmp_path):
    """**الشرطُ مقيسٌ لا احتياط، ومرّتين في هذه الشجرة.**

    كتلةُ §٢ الورقيّة كانت تحمل `pip install -q ruff==0.15.8`؛ ولمّا صارت §٢ سكربتاً
    سقط التثبيت، و`requirements-dev.txt` يُطلِقه (`ruff>=0.4.0`). و0.16 تُنسّق كتلَ
    الكود داخل Markdown فيقفز المفحوص ٣٣٣٣ ⇒ ٤٢٠٠: `log.md:4874` يسجّلها بـ0.16.0،
    وتكرّرت بـ0.16.7 على `98a61c5f` بينما CI خضراء على الشجرة نفسها. فالتطابقُ ⇒ 0،
    والاختلافُ ⇒ غيرُ صفر — تخطٍّ مُعلَن بدل حمرةٍ بيئيّة تُقرأ شيفريّة.
    """
    assert (
        _run_ruff_pin_block(
            tmp_path / "match", constraint_pins=["0.15.8"], installed="0.15.8"
        ).returncode
        == 0
    )

    mismatch = _run_ruff_pin_block(
        tmp_path / "mismatch", constraint_pins=["0.15.8"], installed="0.16.7"
    )
    assert mismatch.returncode != 0, "إصدارٌ مختلفٌ يجب أن يُخرِج اللِّنتَ إلى التخطّي المُعلَن"
    assert "إصدارُ ruff المثبَّت" in mismatch.stderr
    assert "0.16.7" in mismatch.stderr and "0.15.8" in mismatch.stderr, (
        "الرسالةُ تُسمّي الإصدارين — «غيرُ متطابق» وحدها لا تقول ما يُفعَل"
    )
    assert "pip install -c constraints-ci-tools.txt ruff" in mismatch.stderr, (
        "العلاجُ سطرٌ يُنسَخ لا استنتاج — ومن المصدر المشترَك لا بتثبيتٍ رابع"
    )


def test_the_ruff_pin_is_derived_from_the_shared_constraints_not_typed_into_the_tool():
    """الصنفُ الأوّل الذي يرفضه عقدُ هذا الملفّ: رقمٌ يُكتَب في السكربت يبيت.

    والمصدرُ **واحدٌ** تشترك فيه CI وملفّا المتطلّبات وسكربتُ الجناح الكامل — فأربعةُ
    أرقامٍ متطابقةٍ اليوم أربعةُ انحرافاتٍ غداً. ويُقاس بأنّ الكتلةَ تتبع ملفَّ القيود
    إلى قيمةٍ **مختلقة** لا تساوي المثبَّتَ في الشجرة.
    """
    block = _extract_block("RUFFPINPY")
    assert "constraints-ci-tools.txt" in block, "التثبيتُ يُشتقّ من المصدر المشترَك"

    real_pin = re.findall(
        r"^ruff==([0-9][0-9A-Za-z.]*)$", CONSTRAINTS.read_text(encoding="utf-8"), re.M
    )
    assert real_pin, "ملفُّ القيود فقد تثبيتَ ruff — العقدُ هنا يفترض وجودَه"
    assert real_pin[0] not in block, (
        f"إصدارُ ruff ({real_pin[0]}) مكتوبٌ في السكربت — نسخةٌ ثانية تنحرف عن المصدر"
    )


def test_every_place_that_installs_ruff_goes_through_the_shared_constraints():
    """الوحدةُ تُقاس على المستهلكين كلِّهم، لا على الملفّ الذي أُصلِح وحدَه.

    كان الإصدارُ مثبَّتاً في `ci.yml` وحدَها وثلاثةُ مستهلكين يُطلِقونه. فإن بقي واحدٌ
    طليقاً عاد العطلُ من بابه — ومن يُثبّت من ذلك الملفّ يقيس بغير ما يقيس به الحاجب.
    """
    consumers = {
        ".github/workflows/ci.yml": "- run: pip install -c constraints-ci-tools.txt ruff",
        "requirements-dev.txt": "-c constraints-ci-tools.txt",
        "tests_v9/requirements-test.txt": "-c ../constraints-ci-tools.txt",
        "run_full_test_suite.sh": "-c constraints-ci-tools.txt",
    }
    for relative, expected in consumers.items():
        text = (ROOT / relative).read_text(encoding="utf-8")
        assert expected in text, f"{relative} لا يُثبّت من المصدر المشترَك: ينقصه {expected!r}"

    # ولا مستهلكَ يستعيد تثبيتاً خاصّاً به إلى جانب القيد — نسخةٌ ثانية بثوبٍ آخر.
    for relative in consumers:
        text = (ROOT / relative).read_text(encoding="utf-8")
        commands = [ln.split("#", 1)[0] for ln in text.splitlines()]
        assert not [ln for ln in commands if re.search(r"\bruff==", ln)], (
            f"{relative} يحمل تثبيتَ ruff خاصّاً به — المصدرُ يجب أن يبقى واحداً"
        )

    # **وكتلةُ §٢ في الرنبوك مستهلكٌ خامس بحكم الأمر الواقع** — تُنسَخ وتُلصَق، وكانت
    # تحمل الرقمَ حرفيّاً. والمقيسُ **أوامرُها** لا نثرُها: §٣.٣ يروي العطلَ التاريخيّ
    # بذكر `pip install -q ruff==0.15.8` داخل نصٍّ، وذاك سردٌ لا وصفة.
    runbook = (ROOT / "docs/runbooks/CI_GATES_AND_PRE_PUSH_PROTOCOL.md").read_text(encoding="utf-8")
    pasteable = [ln.strip() for ln in runbook.splitlines() if ln.strip().startswith("pip install")]
    assert pasteable, "كتلةُ §٢ فقدت سطرَ تثبيت أدوات اللِّنت"
    assert not [ln for ln in pasteable if "ruff==" in ln], (
        f"كتلةُ §٢ تُملي رقماً يُنسَخ بدل المصدر المشترَك: {pasteable}"
    )


def test_the_constraints_file_must_still_govern_ci_or_the_comparison_is_void(tmp_path):
    """ملفُّ قيودٍ لا تُحيل إليه CI **إعلانٌ لا يحكم شيئاً**.

    بلا هذا البند تُعدَّل الوظيفةُ إلى `pip install ruff` طليقاً، ويبقى هذا السكربتُ
    يقارن المثبَّتَ بملفٍّ لا تقرؤه البوّابة — أخضرُ عن سؤالٍ لم يعد مطروحاً. وهو الصنفُ
    الذي يطارده هذا المستودع: إعلانٌ يصف حكماً لا يقع.
    """
    unconstrained = _run_ruff_pin_block(
        tmp_path / "unconstrained",
        constraint_pins=["0.15.8"],
        installed="0.15.8",
        workflow_install="pip install ruff mypy PyYAML",
    )
    assert unconstrained.returncode == 6
    assert "لم تعد تُثبّت ruff عبر" in unconstrained.stderr

    absent_install = _run_ruff_pin_block(
        tmp_path / "no-install",
        constraint_pins=["0.15.8"],
        installed="0.15.8",
        workflow_install=None,
    )
    assert absent_install.returncode == 6

    # **والتعليقُ ليس أمراً.** شجرةُ القياس تحمل سطرَ شرحٍ يذكر `pip install ruff`
    # حرفيّاً؛ مسحٌ نصّيٌّ خام يعدّه تثبيتاً طليقاً ويحجب على شرح. وقع هذا أثناء البناء.
    assert (
        _run_ruff_pin_block(
            tmp_path / "comment-only", constraint_pins=["0.15.8"], installed="0.15.8"
        ).returncode
        == 0
    )


def test_a_fabricated_pin_is_followed_so_the_upgrade_travels_on_its_own(tmp_path):
    """لو كان الرقمُ منسوخاً لمرّ هذا أخضرَ: القيدُ يقول `9.9.9` والمثبَّت `0.15.8`."""
    followed = _run_ruff_pin_block(
        tmp_path / "fabricated", constraint_pins=["9.9.9"], installed="0.15.8"
    )
    assert followed.returncode != 0
    assert "9.9.9" in followed.stderr


def test_the_ruff_pin_skip_reason_names_non_version_failures(tmp_path):
    """كلُّ سببٍ رمزُ خروجٍ خاصّ به — «غيرُ صفر» وحدها تُخفي أيَّ عطلٍ وقع."""
    missing_constraints = _run_ruff_pin_block(
        tmp_path / "no-constraints", constraint_pins=None, installed="0.15.8"
    )
    assert missing_constraints.returncode == 2
    assert "تعذّرت قراءة" in missing_constraints.stderr

    no_pin = _run_ruff_pin_block(tmp_path / "no-pin", constraint_pins=[], installed="0.15.8")
    assert no_pin.returncode == 3
    assert "لم يُعثر على تثبيت" in no_pin.stderr

    # تثبيتان مختلفان: الاختيارُ بينهما تخمين، والتخمينُ هو ما يُرفَض هنا.
    ambiguous = _run_ruff_pin_block(
        tmp_path / "ambiguous", constraint_pins=["0.15.8", "0.16.7"], installed="0.15.8"
    )
    assert ambiguous.returncode == 5
    assert "متعدّدة" in ambiguous.stderr

    absent = _run_ruff_pin_block(tmp_path / "absent", constraint_pins=["0.15.8"], installed=None)
    assert absent.returncode == 4
    assert "إصدارُ ruff المثبَّت" not in absent.stderr


def test_the_ruff_skip_is_counted_and_gates_the_fix_branch_too():
    """`--fix` أخطرُ من الفحص: `ruff format .` بإصدارٍ أحدث **يكتب** في تلك الملفّات.

    فالشرطُ يجب أن يسبق الفرعين معاً، لا أن يحرس `--check` ويترك الكتابةَ طليقة.
    """
    text = _text()
    gate_at = text.index('if [ "$ruff_pin_rc" -eq 0 ]')
    skip_at = text.index('echo "   ⊘ متخطّاة: ${ruff_pin_reason')
    assert text.index('run "١ب) ruff format ."') > gate_at, (
        "فرعُ الكتابة يجب أن يقع داخل الشرط — وإلّا نسّق إصدارٌ غيرُ مثبَّت شجرتَك"
    )
    assert text.index('run "١أ) ruff check ."') > gate_at
    assert text.index('run "١ب) ruff format ."') < skip_at
    assert "skipped=$((skipped + 2))" in text[skip_at : skip_at + 400], (
        "بوّابتان لم تُقاسا ⇒ يُعَدّان اثنتين؛ التخطّي المُبتلَع يُقرأ نجاحاً"
    )


def test_the_commit_claim_step_says_it_reads_committed_messages_only():
    """Measured: its green ran before the commit it was read as clearing.

    ``brain_commit_claim_guard`` reads commit *messages* in ``base..HEAD``. Running the
    preflight before committing therefore measures a range that does not contain the
    message about to be written — so ``٦ج ✓`` means "what is committed is clean", never
    "your message will pass". A commit whose subject carried ``CI-HOST-PSQL:`` — a
    truncated prefix of a registered identifier — passed that green and then failed the
    blocking ``guard`` job in CI.

    Same class as the Capability-Impact reminder already in this tool: derive it after
    committing or do not derive it. So the step must say so where its result is printed.
    """
    text = _text()
    claim_at = text.index("brain_commit_claim_guard.py")
    tail = text[claim_at:]
    assert "المُلتزَمة" in tail[:1200], (
        "٦ج must state that it reads committed messages — a green measured on a range "
        "without the message reads as clearing the message"
    )


def test_exit_codes_use_the_form_the_runbook_proved():
    """`[ $rc -ne 0 ] && echo …` as a function's last statement returns 1 on success.

    That is a measured defect in this repository's own verification scripts, and §2 of
    the runbook documents the correct shape. The preflight must not reintroduce it.
    """
    text = _text()
    assert "|| rc=$?" in text
    assert re.search(r"if \[ \"\$rc\" -ne 0 \]", text), "read the captured status, not $?"
    body = text.split("run() {", 1)[1].split("\n}", 1)[0]
    assert body.rstrip().endswith("return 0"), (
        "run() must end with an explicit `return 0` so a failing gate does not become "
        "the function's return value"
    )


def test_the_runbook_points_at_this_script():
    """A committed script nobody is told about is the decorative-gate class again."""
    runbook = (ROOT / "docs/runbooks/CI_GATES_AND_PRE_PUSH_PROTOCOL.md").read_text(encoding="utf-8")
    claude_md = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert "scripts/ci/preflight.sh" in runbook
    assert "scripts/ci/preflight.sh" in claude_md, (
        "CLAUDE.md is what a new session reads; an unindexed runbook section is unread"
    )


def test_the_required_list_is_data_not_lines_in_the_tool():
    """A list buried in a script goes stale silently — the class killed twice today."""
    text = _text()
    assert "preflight_required.json" in text
    assert "REQUIRED_TESTS=" not in text, "the list must live in the contract, not here"


def test_the_requirements_contract_validates():
    """Schema, version, relative paths, no duplicates, and every path exists."""
    data = json.loads(CONTRACT.read_text(encoding="utf-8"))

    assert data["schema"] == "sahool.preflight_required"
    # `version` is a field of its own so the schema name survives evolution; folding it
    # into the name ("...v1") forces a rename on every change and breaks every reader.
    assert isinstance(data["version"], int) and data["version"] >= 1

    listed: list[str] = []
    for key in ("required_tests", "required_scripts"):
        entries = data[key]
        assert entries, f"{key} must not be empty — an empty contract asserts nothing"
        for path in entries:
            assert not Path(path).is_absolute(), f"{key}: absolute path {path!r}"
            assert not path.startswith("../"), f"{key}: escapes the repository: {path!r}"
            assert (ROOT / path).exists(), f"{key}: declared but missing: {path}"
        listed += entries
    assert len(listed) == len(set(listed)), "duplicate entries in the contract"

    for tool in data["optional_tools"]:
        assert {"command", "gate"} <= set(tool), f"optional tool missing keys: {tool}"


def test_no_operational_key_goes_unread():
    """A declared key nobody consumes looks like coverage and is nothing.

    This is the same class as a registered module that never executes, and it is the
    reason to check known keys rather than enforce a name prefix. A prefix rule
    (`everything must start with required_`) was the first proposal; it rejects
    `optional_tools` — deliberately non-blocking — and rejects `adjudicated_on`, which
    `claim_base_guard` *requires* of every `decided` artifact under docs/architecture/.
    A rule that forbids what governance mandates is not a stricter rule, it is a wrong
    one. Known-keys instead: prose may be added freely, operational keys may not.
    """
    data = json.loads(CONTRACT.read_text(encoding="utf-8"))
    operational = {"required_tests", "required_scripts", "optional_tools"}
    metadata = {"schema", "version", "adjudicated_on"}

    unread = {
        key
        for key in data
        if key not in operational | metadata and not key.endswith(("_ar", "_en", "_note"))
    }
    assert not unread, f"keys nobody reads — declare a consumer or drop them: {sorted(unread)}"
    script = _text()
    for key in operational & set(data):
        assert key in script or key == "optional_tools", (
            f"{key!r} is declared in the contract but the preflight never reads it"
        )


def test_the_contract_lives_with_hand_written_contracts_not_generated_ones():
    """`governance/` holds generated closures; editing there invites editing output.

    Placement is a real decision, not filing: `docs/architecture/` is where the
    hand-authored contracts already are (route placement, non-secret keys, db ownership).
    """
    assert CONTRACT.parent.name == "architecture"
    assert (ROOT / "governance/generated").exists(), (
        "the rationale assumes governance/ is generated output; re-check if that changed"
    )


def test_the_sweep_is_called_with_an_explicit_check_flag():
    """Relying on a tool's default means its meaning can change without touching us."""
    text = _text()
    assert "verify_all_generated.py --check" in text
    sweep = (ROOT / "scripts/ci/verify_all_generated.py").read_text(encoding="utf-8")
    assert '"--check"' in sweep, "the flag the preflight relies on must exist upstream"


def test_regeneration_is_followed_by_a_verification_pass():
    """`--fix` exiting zero says "finished", not "converged"."""
    text = _text()
    fix_at = text.index("verify_all_generated.py --fix")
    assert "verify_all_generated.py --check" in text[fix_at:], (
        "a --fix branch that never re-checks proves nothing about convergence"
    )


def test_the_runbook_carries_a_field_verification_date():
    """A living document without a review date is treated as fact long after it rots."""
    runbook = (ROOT / "docs/runbooks/CI_GATES_AND_PRE_PUSH_PROTOCOL.md").read_text(encoding="utf-8")
    assert re.search(r"آخر تحقّق ميدانيّ:\s*\d{4}-\d{2}-\d{2}", runbook)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__]))


def _extract_mutpy() -> str:
    """يستخرج كتلة تقصير ٣ج **المشحونة** من preflight.sh — لا نسخةً منها.

    نسخةٌ في الاختبار تُقاس بدل الشيفرة الحقيقيّة تعود خضراء بعد أن تنحرف
    الكتلةُ الأصليّة — فالاستخراجُ من النصّ المشحون هو ما يجعل التكذيب تكذيباً.
    """
    text = _text()
    marker = text.index("<<'MUTPY'")
    start = text.index("\n", marker) + 1
    end = text.index("\nMUTPY", start)
    return text[start:end]


def _scoped_targets(repo: Path, base: str) -> set[str]:
    import subprocess as sp

    proc = sp.run(
        [sys.executable, "-", base],
        input=_extract_mutpy(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=repo,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    return set(proc.stdout.split())


def _seed_repo(tmp_path: Path) -> Path:
    """مستودعٌ مُختلَق بسجلٍّ يحمل القسمين — تجهيزةُ اختبارٍ لا دليلاً."""
    import subprocess as sp

    repo = tmp_path / "repo"
    (repo / "docs/architecture").mkdir(parents=True)
    (repo / "scripts/x").mkdir(parents=True)
    (repo / "tests_v9").mkdir()
    registry = {
        "mutated": {
            "foo_guard.py": {
                "mutations": [{"expect": "t", "find": "a", "replace": "b", "why": "w"}],
                "test": "tests_v9/test_foo_guard.py",
            }
        },
        "behavioural": {
            # مفتاحُ بياناتٍ وصفيّة قيمتُه نصّ — مشحونٌ في السجلّ الحقيقيّ، وقد
            # أسقطَ الكتلةَ كاملةً بصمتٍ (stderr مبتلَع) قبل التحصين.
            "$why_ar": "metadata string, not an entry",
            "scripts/x/behave.py": {
                "mutations": [{"expect": "t", "find": "a", "replace": "b", "why": "w"}],
                "test": "tests_v9/test_behave.py",
            },
            # الشاهدُ هنا على الطفرة المفردة لا على المدخل — الصيغتان مشحونتان
            # في السجلّ الحقيقيّ، والتصعيدُ يجب أن يلتقطهما معاً.
            "scripts/x/behave_two.py": {
                "mutations": [
                    {
                        "expect": "t",
                        "find": "a",
                        "replace": "b",
                        "why": "w",
                        "test": "tests_v9/test_behave.py",
                    }
                ],
            },
        },
    }
    (repo / "docs/architecture/guard_mutation_registry.json").write_text(
        json.dumps(registry), encoding="utf-8"
    )
    for f in (
        "scripts/x/behave.py",
        "scripts/x/behave_two.py",
        "scripts/ci_foo_guard_src.txt",
        "tests_v9/test_behave.py",
        "tests_v9/test_foo_guard.py",
    ):
        (repo / f).parent.mkdir(parents=True, exist_ok=True)
        (repo / f).write_text("original\n", encoding="utf-8")
    # بيئةُ git معزولةٌ بنمط المستودع المعتمد: HOME داخل الجذر المؤقّت
    # وGIT_CONFIG_NOSYSTEM يقطعان إعدادات المضيف، وPATH ثابتٌ لا موروث.
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(repo),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    for cmd in (["git", "init", "-q"], ["git", "add", "-A"], ["git", "commit", "-q", "-m", "seed"]):
        sp.run(cmd, cwd=repo, env=env, check=True, capture_output=True)
    return repo


def test_a_changed_behavioural_source_is_planted_even_when_the_registry_is_untouched(tmp_path):
    """PREFLIGHT-3J-BLIND-TO-BEHAVIOURAL-SOURCES-01 — شكلُ العطل مُثبَّتٌ حرفيّاً.

    القسمُ السلوكيّ يحمل طفراتٍ تحجب في CI مثل ``mutated`` سواء، وكانت كتلةُ
    التقصير تقرأ ``mutated`` وحدَه: مصدرٌ سلوكيّ متغيّر — وسجلُّه **غيرُ متغيّر** —
    كان يطبع «لا حارسَ مسّه التغيير» ويمرّ بلا زرع. هذا الاختبار يشغّل الكتلةَ
    المشحونةَ نفسَها على مستودعٍ مُختلَق ويطالبها بالهدف.
    """
    repo = _seed_repo(tmp_path)
    (repo / "scripts/x/behave.py").write_text("changed\n", encoding="utf-8")
    targets = _scoped_targets(repo, "HEAD")
    assert "scripts/x/behave.py" in targets, (
        "مصدرٌ سلوكيّ متغيّر بلا تغيير في السجلّ يجب أن يُزرَع — «لا حارسَ مسّه التغيير» هنا ادّعاءٌ كاذب"
    )
    assert "foo_guard.py" not in targets, "التقصير يبقى تقصيراً — لا زرعَ لِما لم يُمَسّ"


def test_a_changed_witness_escalates_every_target_it_witnesses_for(tmp_path):
    """اختبارٌ يشهد لهدفين سلوكيّين: تعديلُه يُصعِّدهما معاً لا آخِرَهما ترجيحاً."""
    repo = _seed_repo(tmp_path)
    (repo / "tests_v9/test_behave.py").write_text("changed\n", encoding="utf-8")
    targets = _scoped_targets(repo, "HEAD")
    assert {"scripts/x/behave.py", "scripts/x/behave_two.py"} <= targets, (
        "قاموسُ شاهد→هدفٍ أخيرُ الترجيح يُظلِّل هدفاً صامتاً — الشاهدُ المشترك يشهد للكلّ"
    )


def test_an_untouched_tree_still_plants_nothing(tmp_path):
    """الاتجاه الآخر: التوسيع لا يُحوِّل التقصير إلى مسحٍ كامل."""
    repo = _seed_repo(tmp_path)
    assert _scoped_targets(repo, "HEAD") == set()


def test_a_second_preflight_in_the_same_worktree_exits_3_before_measuring_anything(tmp_path):
    """LESSON-CONCURRENT-PREFLIGHT-CONTAMINATION-01 — عقدُ القفل يُقاس بعمليّة لا بنصّ.

    يُمسَك `preflight.lock` في `.git` لمستودعٍ مؤقّت ثمّ يُطلَق السكربتُ الحقيقيّ من داخله
    (`--show-toplevel` يجعل المستودعَ المؤقّت شجرتَه فلا يمسّ شجرةَ العمل الفعليّة ولا
    يتصادم مع preflight يعمل فيها). المطلوب: رمزُ 3 ورسالةٌ تسمّي القفلَ **قبل** أيّ بوّابة
    — فلو رُوجِع واصفُ الملفّ أو المسارُ أو الرمز لانكسر هذا لا نصٌّ يُبحَث عنه (Copilot على #1000).
    """
    import fcntl

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    lock_path = repo / ".git" / "preflight.lock"
    with lock_path.open("w") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = subprocess.run(
            ["bash", str(SCRIPT), "--fast", "--no-fetch"],
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
    assert result.returncode == 3, result.stdout + result.stderr
    # `--git-dir` من داخل الجذر يُرجِع `.git` نسبيّاً — يكفي اسمُ القفل لا مسارُه المطلق.
    assert "preflight.lock" in result.stderr, result.stderr
    assert "── " not in result.stdout, "لا بوّابة تُقاس بعد رفض القفل"


# ── سجلُّ الخطوة لكلّ تشغيلة — الوجهُ العابرُ للأشجار من LESSON-CONCURRENT-PREFLIGHT-CONTAMINATION-01 ──
#
# القفلُ أعلاه لكلّ شجرة عمل، بينما كان كلُّ `run` يكتب إلى `/tmp/preflight_step.log` الثابت.
# فتشغيلتان في شجرتين (أو وكيلان على الجهاز نفسه) تكتبان الملفَّ نفسه: خطوةٌ ساقطة تطبع
# ذيلَ تشغيلةٍ **أخرى** فيُقرأ سببُ حمرتها من مخرجٍ ليس لها، وتشغيلةٌ مقتولة تترك الملفّ
# خلفها. يُقاس هنا بالمقدّمة **المشحونة** — كلُّ ما يسبق أوّلَ خطوة: الجذر · القفل ·
# سجلُّ الخطوة وفخُّه · الدوالّ — لا بنسخةٍ منها في الاختبار، وفي مستودعٍ مؤقّت لكلّ تشغيلة
# (القفلُ لكلّ شجرة، فالتزامنُ المقيس هو تزامنُ شجرتين).

_CONCURRENT_RUNS = 20

# خطوةٌ تطبع علامتَها ثمّ تنتظر حتّى تكتب **كلُّ** التشغيلات علامتَها، ثمّ تسقط فيُطبَع
# ذيلُها. الحاجزُ يجعل التداخلَ حتميّاً لا رهنَ توقيت: لا تقرأ تشغيلةٌ ذيلَها قبل أن تكون
# كلُّ الكتابات قد وقعت. وسقفُ الانتظار (٩٩) يمنع تعليقاً إن لم تبدأ تشغيلةٌ أصلاً، ويُبلَّغ
# «barrier timed out» باسمه لا تلوّثاً: تشغيلةٌ لم تجتز الحاجز لا تقيس شيئاً عن السجلّ.
_BARRIER_STEP = (
    'printf "%s\\n" "$1"; : > "$2/$1"; n=0; '
    'while [ "$(ls "$2" | wc -l)" -lt "$3" ]; do '
    'n=$((n + 1)); [ "$n" -gt 3000 ] && exit 99; sleep 0.01; done; exit 1'
)

# خطوةٌ تُعلِن بدءَها بملفّ ثمّ تنام — فتُقتَل التشغيلةُ وسطها لا قبلها ولا بعدها.
_KILLED_STEP = ': > "$1"; exec sleep 30'


def _shipped_prologue() -> str:
    """كلُّ ما يسبق أوّلَ خطوةٍ في `preflight.sh` **المشحون**، حرفيّاً."""
    text = _text()
    return text[: text.index('echo "═══ preflight (')]


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    return path


def _env_with_this_python(**extra: str) -> dict[str, str]:
    """The environment with the interpreter running these tests first on PATH.

    preflight checks the `python3` that PATH selects before any gate. A test that runs the
    whole script for another purpose must not depend on which `python3` the caller's PATH
    starts with (S1 invokes the venv by path, with a system python3 first).
    """
    env = {
        **os.environ,
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ.get('PATH', '')}",
        **extra,
    }
    if sys.prefix != sys.base_prefix:
        env["VIRTUAL_ENV"] = sys.prefix
    else:
        env.pop("VIRTUAL_ENV", None)
    return env


def _fast_with_python(repo: Path, bin_dir: Path, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SCRIPT), "--fast", "--no-fetch"],
        cwd=repo,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "PYTHONPATH": "",
            "PYTHONNOUSERSITE": "1",
            "VIRTUAL_ENV": "",
            **env,
        },
        capture_output=True,
        encoding="utf-8",
        timeout=120,
    )


def test_preflight_names_missing_pytest_before_running_any_gate(tmp_path):
    import venv

    empty = tmp_path / "venv without pytest"
    venv.EnvBuilder(with_pip=False).create(empty)
    result = _fast_with_python(_git_repo(tmp_path / "repo"), empty / "bin", VIRTUAL_ENV=str(empty))
    assert result.returncode == 4
    assert str(empty / "bin/python3") in result.stderr
    assert "PREFLIGHT_ENV_ERROR" in result.stderr and "No module named 'pytest'" in result.stderr
    assert "tests_v9/requirements-test.txt" in result.stderr
    assert "── " not in result.stdout


def test_preflight_rejects_a_python_outside_the_activated_environment(tmp_path):
    result = _fast_with_python(
        _git_repo(tmp_path / "repo"), Path(sys.executable).parent, VIRTUAL_ENV=str(tmp_path)
    )
    assert result.returncode == 4
    assert "PREFLIGHT_ENV_ERROR" in result.stderr and "sys.prefix=" in result.stderr
    assert "── " not in result.stdout


def test_preflight_rejects_an_unsupported_python_before_loading_pytest(tmp_path):
    # Exercise the version boundary on CI runners that have only one Python.
    (tmp_path / "sitecustomize.py").write_text(
        "import sys\nsys.version_info = (3, 10, 0, 'final', 0)\n", encoding="utf-8"
    )
    result = _fast_with_python(
        _git_repo(tmp_path / "repo"), Path(sys.executable).parent, PYTHONPATH=str(tmp_path)
    )
    assert result.returncode == 4
    assert "PREFLIGHT_ENV_ERROR" in result.stderr and "Python >= 3.11" in result.stderr
    assert "── " not in result.stdout


def test_preflight_requires_the_plugins_used_by_the_mutation_tests(tmp_path):
    result = _fast_with_python(
        _git_repo(tmp_path / "repo"),
        Path(sys.executable).parent,
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        PYTEST_PLUGINS="",
    )
    assert result.returncode == 4
    assert "PREFLIGHT_ENV_ERROR" in result.stderr and "--no-cov" in result.stderr
    assert "── " not in result.stdout


def test_preflight_rejects_a_python_shim_that_only_returns_success(tmp_path):
    shim = tmp_path / "python3"
    shim.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    shim.chmod(0o755)
    result = _fast_with_python(_git_repo(tmp_path / "repo"), tmp_path)
    assert result.returncode == 4 and "PREFLIGHT_ENV_ERROR" in result.stderr
    assert "── " not in result.stdout


def test_preflight_uses_the_selected_python_and_reports_a_real_failing_guard(tmp_path):
    repo = _git_repo(tmp_path / "repo")
    guard = Path("tests_v9/test_non_ascii_fixture_path_guard.py")
    (repo / guard.parent).mkdir()
    (repo / guard).write_bytes((ROOT / guard).read_bytes())
    (repo / guard.parent / "test_probe.py").write_text(
        'p = tmp_path / "غير-ascii"\n', encoding="utf-8"
    )
    result = _fast_with_python(
        repo, Path(sys.executable).parent, VIRTUAL_ENV=sys.prefix, PYTEST_ADDOPTS="--collect-only"
    )
    assert result.returncode == 1 and "PREFLIGHT_ENV_ERROR" not in result.stderr
    assert str(Path(sys.executable).parent / "python3") in result.stderr
    assert "٢د) non_ascii_fixture_path (1)" in result.stdout
    assert "test_probe.py:1" in result.stdout


def _step_logs_in(tmpdir: Path) -> list[str]:
    return sorted(p.name for p in tmpdir.iterdir() if p.name.startswith("preflight_step"))


def test_concurrent_runs_each_print_only_their_own_step_log(tmp_path):
    """عشرون تشغيلةً متزامنة في عشرين شجرة: كلٌّ يطبع ذيلَه هو، وبالشكل نفسه.

    على المسار المشترك تبقى في الملفّ علامةُ آخرِ كاتب وحدها، فتطبع تسعَ عشرةَ تشغيلةً
    ذيلَ غيرها. وبعد انتهاء الكلّ لا يبقى في `$TMPDIR` سجلُّ خطوة.
    """
    import shlex

    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    barrier = tmp_path / "barrier"
    barrier.mkdir()
    env = {**os.environ, "TMPDIR": str(tmpdir)}
    markers = [f"OWN-STEP-OUTPUT-{i:02d}" for i in range(_CONCURRENT_RUNS)]
    procs = []
    for i, marker in enumerate(markers):
        repo = _git_repo(tmp_path / f"repo{i:02d}")
        script = tmp_path / f"run{i:02d}.sh"
        script.write_text(
            _shipped_prologue()
            + f'run "خطوةٌ ساقطة" sh -c {shlex.quote(_BARRIER_STEP)} _ {marker} '
            + f"{shlex.quote(str(barrier))} {_CONCURRENT_RUNS}\n",
            encoding="utf-8",
        )
        procs.append(
            subprocess.Popen(
                ["bash", str(script)],
                cwd=repo,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
        )
    contaminated = []
    timed_out = []
    for marker, proc in zip(markers, procs, strict=True):
        out, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, out + err
        if "   ✗ فشل (99)" in out.splitlines():
            timed_out.append(marker)
            continue
        expected = ["── خطوةٌ ساقطة", "   ✗ فشل (1)", f"     {marker}"]
        if out.splitlines() != expected:
            contaminated.append((marker, out.splitlines()[2:]))
    assert not timed_out, (
        f"barrier timed out: {len(timed_out)}/{_CONCURRENT_RUNS} تشغيلةً انتظرت نحو ٣٠ث ولم تكتب "
        f"كلُّ التشغيلات علامتَها، فلا يقيس هذا شيئاً عن سجلّ الخطوة: {timed_out}"
    )
    assert not contaminated, (
        f"{len(contaminated)}/{_CONCURRENT_RUNS} تشغيلةً طبعت ذيلاً ليس لها — "
        f"أوّلُها: {contaminated[0]}"
    )
    assert _step_logs_in(tmpdir) == [], "سجلُّ الخطوة يُحذَف عند الخروج لا يبقى خلف التشغيلة"


def test_a_failing_run_keeps_its_exit_code_and_leaves_no_step_log(tmp_path):
    """السكربتُ الحقيقيّ كاملاً في شجرةٍ فارغة: يسقط بـ١ (الفخُّ لا يبتلع الرمز) ولا يُبقي سجلّاً."""
    repo = _git_repo(tmp_path / "repo")
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    result = subprocess.run(
        ["bash", str(SCRIPT), "--fast", "--no-fetch"],
        cwd=repo,
        env=_env_with_this_python(TMPDIR=str(tmpdir)),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert result.returncode == 1, result.stdout[-2000:] + result.stderr[-2000:]
    assert "   ✗ فشل (" in result.stdout, "خطوةٌ ساقطة واحدةٌ على الأقلّ تطبع ذيلَ سجلّها"
    assert _step_logs_in(tmpdir) == [], _step_logs_in(tmpdir)


@pytest.mark.parametrize("signame", ["SIGINT", "SIGTERM"])
def test_a_killed_run_removes_its_step_log_and_still_dies_by_the_signal(tmp_path, signame):
    """تشغيلةٌ مقتولة وسط خطوة: السجلُّ كان في `$TMPDIR` أثناءها ويُحذَف بعدها، والموتُ بالإشارة نفسها.

    الفخُّ على EXIT وحده لا يُبدِّل موتاً بإشارةٍ خروجاً عاديّاً: bash يُشغّله ثمّ يقتل نفسه
    بالإشارة ذاتها، فيرى المستدعي رمزَ الإشارة (`returncode == -sig`) لا صفراً. وتُعاد الإشارتان إلى
    افتراضيّهما في الابن لأنّ عمليّةً خلفيّة تُورِّث SIGINT مُتجاهَلة، وbash لا يفخّ ما ورثه مُتجاهَلاً.
    """
    import shlex
    import signal
    import time

    sig = getattr(signal, signame)
    repo = _git_repo(tmp_path / "repo")
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    started = tmp_path / "started"
    script = tmp_path / "run.sh"
    script.write_text(
        _shipped_prologue()
        + f'run "خطوةٌ تُقتَل" sh -c {shlex.quote(_KILLED_STEP)} '
        + f"_ {shlex.quote(str(started))}\n"
        + 'echo "AFTER-THE-KILLED-STEP"\n',
        encoding="utf-8",
    )

    def _default_signals() -> None:
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)

    proc = subprocess.Popen(
        ["bash", str(script)],
        cwd=repo,
        env={**os.environ, "TMPDIR": str(tmpdir)},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        start_new_session=True,
        preexec_fn=_default_signals,
    )
    try:
        deadline = time.monotonic() + 30
        while not started.exists():
            assert proc.poll() is None, proc.communicate()
            assert time.monotonic() < deadline, "الخطوةُ لم تبدأ خلال ٣٠ث"
            time.sleep(0.01)
        during = _step_logs_in(tmpdir)
        os.killpg(proc.pid, sig)
        out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
    assert len(during) == 1, f"سجلُّ الخطوة يجب أن يكون في $TMPDIR أثناء الخطوة: {during}"
    assert proc.returncode == -sig, (proc.returncode, out, err)
    assert "AFTER-THE-KILLED-STEP" not in out, out
    assert _step_logs_in(tmpdir) == [], "تشغيلةٌ مقتولة لا تترك سجلَّ خطوتها خلفها"


# ── LESSON-READ-SUMMARY-NOT-TAIL-01 ─────────────────────────────────────────────
#
# المقيس: أُبلِغ «إخفاقٌ واحد» والخلاصةُ تقول ٢ — قُرِئ الذيلُ وفُلتِر باسمٍ متوقَّع، وكان
# الذيلُ «أصلِح ما فوق» بلا أسماء. الخاصّيّة: **الذيلُ هو الخلاصة** — كلُّ ساقطٍ باسمه ثمّ
# سطرُ العدد آخِراً، فلا يُرى واحدٌ من اثنين أيّاً كان طولُ الذيل المقروء.


def _run_shipped_tail(tmp_path: Path, tier: str) -> list[str]:
    import subprocess as sp

    script = (
        "set -uo pipefail\nfailures=0\nskipped=0\nfailed_steps=()\n"
        + _shipped_function("init_step_log")
        + "init_step_log\n"
        + _shipped_function("require_file")
        + _shipped_function("run")
        + _shipped_function("print_tail_summary")
        + 'run "٢أ) بوّابةٌ أولى تسقط" false\n'
        + 'run "٣) بوّابةٌ تمرّ" true\n'
        + 'require_file "scripts/ci/gone_guard.py" "٦ج) بوّابةٌ اختفى سكربتها"\n'
        + 'run "٩) checksum mismatch" false\n'
        + 'echo "سطرٌ طويلٌ من خطوةٍ لاحقة يدفع ما فوقه خارج الذيل"\n'
        + f'print_tail_summary "{tier}"\n'
    )
    proc = sp.run(
        ["bash", "-s"],
        input=script,
        cwd=tmp_path,
        env={**os.environ, "TMPDIR": str(tmp_path)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return [line for line in proc.stdout.splitlines() if line.strip()]


@pytest.mark.parametrize("tier", ["", "fast"])
def test_the_tail_names_every_failure_and_ends_with_the_count(tmp_path, tier):
    lines = _run_shipped_tail(tmp_path, tier)
    assert lines[-1] == (
        "═══ fast: إخفاقات=3 · متخطّاة=0 ═══" if tier else "═══ إخفاقات: 3 · متخطّاة: 0 ═══"
    ), lines[-6:]
    tail = lines[-4:-1]
    assert tail == [
        "   ✗ ٢أ) بوّابةٌ أولى تسقط (1)",
        "   ✗ ٦ج) بوّابةٌ اختفى سكربتها — سكربت بوّابة مفقود",
        "   ✗ ٩) checksum mismatch (1)",
    ], lines[-6:]


def test_every_failure_site_records_its_name():
    """كلُّ موضعٍ يرفع العدّاد يُسجّل اسماً — وإلّا عاد العددُ يسبق الأسماء في الذيل."""
    text = _text()
    raises = text.count("failures=$((failures + 1))")
    names = text.count("failed_steps+=(")
    assert raises == names and raises >= 5, (raises, names)
    assert text.rstrip().splitlines()[-2] == 'print_tail_summary ""'


# ── The opt-in pre-push hook ────────────────────────────────────────────────
# The 2026-11-13 calibration census found 36 of 51 failed PR runs on one branch pushed
# repeatedly, each caught by `--fast` had it been run. The hook only makes running it the
# default for whoever opts in; these tests pin that it calls the real tier, blocks on a
# failure, and stays out of the way where it has nothing to measure.

HOOK = ROOT / ".githooks/pre-push"
ZERO_SHA = "0" * 40


def _hook_sandbox(tmp_path: Path, preflight_exit: int) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    (repo / "scripts/ci").mkdir(parents=True)
    calls = tmp_path / "calls.txt"
    stub = repo / "scripts/ci/preflight.sh"
    stub.write_text(
        f'#!/usr/bin/env bash\necho "$@" >> "{calls}"\nexit {preflight_exit}\n', encoding="utf-8"
    )
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    for cmd in (["git", "init", "-q"], ["git", "add", "-A"], ["git", "commit", "-qm", "init"]):
        subprocess.run(cmd, cwd=repo, check=True, env=env)
    return repo, calls


def _run_hook(repo: Path, stdin: str, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(HOOK), "origin", "url"],
        cwd=repo,
        input=stdin,
        text=True,
        encoding="utf-8",
        capture_output=True,
        env={**os.environ, **env},
        timeout=60,
    )


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()


def test_the_pre_push_hook_is_executable_and_runs_the_fast_tier(tmp_path):
    assert os.access(HOOK, os.X_OK), (
        "chmod +x .githooks/pre-push — git ignores a hook it cannot execute"
    )
    repo, calls = _hook_sandbox(tmp_path, 0)
    head = _head(repo)
    result = _run_hook(repo, f"refs/heads/x {head} refs/heads/x {ZERO_SHA}\n")
    assert result.returncode == 0, result.stderr
    assert calls.read_text(encoding="utf-8").split() == ["--fast"]


def test_a_failing_preflight_blocks_the_push(tmp_path):
    repo, calls = _hook_sandbox(tmp_path, 1)
    head = _head(repo)
    result = _run_hook(repo, f"refs/heads/x {head} refs/heads/x {ZERO_SHA}\n")
    assert result.returncode != 0
    assert calls.exists()


@pytest.mark.parametrize("case", ["delete_only", "skip_env"])
def test_the_hook_steps_aside_when_there_is_nothing_to_measure_or_it_is_waived(tmp_path, case):
    repo, calls = _hook_sandbox(tmp_path, 1)
    head = _head(repo)
    if case == "delete_only":
        result = _run_hook(repo, f"(delete) {ZERO_SHA} refs/heads/x {head}\n")
    else:
        result = _run_hook(
            repo, f"refs/heads/x {head} refs/heads/x {ZERO_SHA}\n", SKIP_PREFLIGHT="1"
        )
        assert "SKIP_PREFLIGHT" in result.stderr, "a waived run must say so, never pass silently"
    assert result.returncode == 0, result.stderr
    assert not calls.exists()


def test_pushing_a_ref_other_than_head_is_announced(tmp_path):
    repo, _ = _hook_sandbox(tmp_path, 0)
    result = _run_hook(repo, f"refs/heads/x {'1' * 40} refs/heads/x {ZERO_SHA}\n")
    assert result.returncode == 0
    assert "غير HEAD" in result.stderr


def test_the_runbook_documents_how_to_opt_in():
    runbook = (ROOT / "docs/runbooks/CI_GATES_AND_PRE_PUSH_PROTOCOL.md").read_text(encoding="utf-8")
    assert "git config core.hooksPath .githooks" in runbook
    assert "core.hooksPath .githooks" in HOOK.read_text(encoding="utf-8")
