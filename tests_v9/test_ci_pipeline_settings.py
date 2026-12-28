"""شريحة CI-PERF-01 — الثلاثة الآمنة بمواصفة المالك، وبوّابةُ قبولها مقافلُ هذا الملفّ.

كلٌّ منها يسدّ عطلاً قِيس هنا: جولاتُ PR بائتة تحجز عدّاءات بعد دفعةٍ فوقها ·
`Unit Tests` بلا سقفٍ فتعليقُها انتظارٌ صامت ٦ ساعات (الذروة المقيسة ٤٠–٤٢ دقيقة) ·
وكلّ وظيفةٍ تُنزّل التبعيّات من الصفر.

وتُقرأ الإعدادات **من المُحلِّل لا كنصّ** — الفحص النصّيّ يحمرّ على التعليقات
الشارحة (`TEXT-GUARD-ANCHORED-IN-THE-WRONG-FILE-01`، وقعنا فيه مرّتين).
"""

from __future__ import annotations

import itertools
import json
import pathlib
import re
import subprocess

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _ci() -> dict:
    return yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))


def test_frontend_e2e_covers_both_engines_and_preserves_each_report() -> None:
    """Both compiled engines are blocking checks within the existing required job."""
    job = _ci()["jobs"]["frontend-e2e"]
    browser_steps = [step for step in job["steps"] if step.get("run") == "npx playwright test"]
    assert len(browser_steps) == 2
    assert {step["env"]["PW_MAP_ENGINE"] for step in browser_steps} == {
        "maplibre",
        "leaflet",
    }
    reports = []
    for step in browser_steps:
        assert step["working-directory"] == "frontend"
        assert not step.get("continue-on-error"), "either engine's failure must fail the job"
        assert "if" not in step, "both engines must run on every successful setup"
        reports.append(step["env"]["PLAYWRIGHT_HTML_OUTPUT_DIR"])
    assert len(set(reports)) == 2, "one engine's HTML report would overwrite the other"
    uploads = [step for step in job["steps"] if "actions/upload-artifact@" in step.get("uses", "")]
    assert len(uploads) == 1 and uploads[0]["if"] == "always()"
    upload_root = pathlib.PurePosixPath(uploads[0]["with"]["path"])
    for report in reports:
        assert pathlib.PurePosixPath("frontend", report).is_relative_to(upload_root)


def test_stale_pr_runs_are_cancelled_but_every_main_push_keeps_its_record() -> None:
    """الإلغاء على الـPR وحدها — وmain لا تُلغى **ولا تصطفّ**.

    صيغةُ `group` الأولى (`workflow-ref`) لم تكن تُلغي main لكنّها كانت
    **تُصفّفها**: مجموعةٌ واحدة لكلّ الدفعات، والإلغاء معطَّل ⇒ تشغيلٌ ينتظر
    تشغيلاً. وتشغيلات main موضوعُ الاعتماد اللاحق (`certify-run` على
    `workflow_run: completed`)، فلكلّ دفعةٍ سجلُّها الفوريّ: `run_id` في المجموعة
    يجعل كلَّ تشغيل main وحدةً مستقلّة، ورقمُ الـPR يجمع تحديثاتها فيُلغى الأقدم.
    """
    concurrency = _ci().get("concurrency")

    assert concurrency, "لا كتلة concurrency — عادت جولات الـPR البائتة تحجز العدّاءات"
    group = " ".join(str(concurrency["group"]).split())
    assert "format('ci-pr-{0}', github.event.pull_request.number)" in group, (
        "بلا رقم الـPR في المجموعة لا يُلغى تحديثُها الأقدم"
    )
    assert "github.run_id" in group, (
        "بلا run_id تتشارك دفعاتُ main مجموعةً واحدة فتصطفّ — أو تُلغى إن قُلِب الشرط"
    )
    assert " ".join(str(concurrency["cancel-in-progress"]).split()) == (
        "${{ github.event_name == 'pull_request' }}"
    ), "إلغاءٌ غير مشروطٍ بالـPR يبتلع سجلّات main التي يقرؤها الاعتماد"


def test_the_longest_job_has_the_decided_ceiling_not_a_six_hour_default() -> None:
    """السقف ٩٠ قرارُ مالكٍ فوق قياسٍ (الذروة ٥٩.٠) — وتغييرُه تعديلٌ واعٍ لا انجراف.

    **رُفِع من ٦٠ إلى ٩٠ بقياسٍ لا بتخمين — ``MUT-SWEEP-TIMEOUT-01``:** على #882
    أنهت الوظيفةُ عند ٥٩:٠٢ مقابل سقف ٦٠، أي بفارق **٥٨ ثانية**؛ والأساسُ على
    ``1cb3f278`` كان ٤٦:٠٦. والسببُ مقيس: السجلّ انتقل من ٣٨٤ إلى ٤٠١ طفرةً مُعلَنة،
    و``MUT-PRE0`` فوقها فعّلت ٨ مواصفاتٍ كانت محسوبةً في ٣٨٤ **ولا تُشغَّل قطّ**.

    وكانت الذروةُ المكتوبة هنا ٤٠.٣ — رقمٌ بائتٌ يصف كوناً أصغر ممّا يُشغَّل، فيُقرأ
    الهامشُ أوسعَ ممّا هو. فتُكتَب الأرقام بما قِيس وبتاريخه.

    والحدُّ البنيويّ ليس الرفع: نقلُ المكنسة إلى وظيفةٍ مستقلّة — ومعه شرطُه المكتوب
    في ``tests_v9/test_mutation_sweep_headroom.py``. ويبقى الخفضُ لاحقاً بقياس P95
    عبر جولات، لا بتخمين.
    """
    jobs = _ci()["jobs"]
    # الجناح في وظيفتين منذ ٢٧ ديسمبر ٢٠٢٦؛ والسقفُ المقرَّر يبقى على كلٍّ منهما كما هو.
    for key in UNIT_PARTS:
        timeout = jobs[key].get("timeout-minutes")
        assert timeout == 90, (
            f"السقف {timeout} ≠ 90 المقرَّر — إن كان تغييراً مقيساً فحدِّث هذا القفل معه"
        )
    assert jobs[UNIT_REPORT].get("timeout-minutes") == 15


def test_pip_caches_are_bound_to_each_jobs_actual_dependency_file() -> None:
    """لا نمطَ شاملاً كونيّاً، ولا كاشَ بلا ملفٍّ يُقاس عليه.

    الربط بملفّ الوظيفة **الفعليّ** (مقيسٌ من خطواتها): مفتاحُ `unit-tests` يتغيّر
    عند تغيّر `tests_v9/requirements-test.txt` — بوّابة قبول الشريحة نصّاً. ووظيفتان
    بلا ملفّ متطلّبات (`lint` · `platform-structure-inspector`) بلا كاش أصلاً:
    مفتاحٌ بلا ملفّ يفشل الالتقاط، وليس «كاش أكثر = أفضل».
    """
    jobs = _ci()["jobs"]
    cached, uncached = {}, []
    for job_name, job in jobs.items():
        for step in job.get("steps", []):
            if "actions/setup-python" not in str(step.get("uses", "")):
                continue
            with_ = step.get("with") or {}
            if with_.get("cache") == "pip":
                cached[job_name] = str(with_.get("cache-dependency-path", ""))
            else:
                uncached.append(job_name)

    for key in (*UNIT_PARTS, UNIT_REPORT):
        assert cached.get(key, "").strip() == "tests_v9/requirements-test.txt", (
            f"مفتاح {key} يجب أن يتغيّر عند تغيّر ملفّها الفعليّ وحده"
        )
    for job_name, path in cached.items():
        assert path.strip(), f"{job_name}: cache بلا cache-dependency-path يلتقط غير المقصود"
        # رفعته مراجعةٌ آليّة وقِيس: `services/*/requirements.txt` طابق ٢٩ ملفّاً
        # والبوّابة تستهلك ١٩ — فأيّ نجمةٍ التقاطٌ بالعرَض لا بالقياس، لا `**` وحدها.
        assert "*" not in path, (
            f"{job_name}: نمطٌ نجميّ يُبطل المفتاح على ملفّاتٍ خارج ما تستهلكه الوظيفة"
        )
    assert set(uncached) == {"platform-structure-inspector", "lint"}, (
        f"وظائف بلا كاش خارج المقيس: {sorted(uncached)}"
    )


def test_check_names_survive_the_slice_and_unit_tests_is_a_singleton() -> None:
    """حماية الفرع تشترط `Unit Tests` **بالاسم الحرفيّ** — والمصفوفة تشتقّ أسماءً.

    بوّابة القبول نصّاً: لا `strategy.matrix` ولا تغييرَ أسماء. وقُرِئت أسماءُ
    القائمة المطلوبة من سجلّ `branch_protection_contract_guard` (endpoint الحماية
    نفسه ردّ 403 على قراءةٍ مباشرة) — فالمغامرة بالأسماء بلا أساس قياسٍ ممنوعة.
    """
    jobs = _ci()["jobs"]

    assert jobs["unit-tests"]["name"] == "Unit Tests"
    assert "strategy" not in jobs["unit-tests"], "مصفوفةٌ هنا تُيتّم اسمَ الفحص المطلوب"
    # **مصدرٌ واحد** — `REQUIRED-CHECKS-DRIFT-IS-INVISIBLE-IN-BOTH-DIRECTIONS-01`:
    # كانت القائمة مكتوبةً هنا بأربعة عشر اسماً، تُقارَن بأسماء وظائف `ci.yml` **ولا
    # تُقارَن بالمُنفَذ فعلاً**. والمقيس على تشغيل 97630483312: الـRuleset يفرض **١٥**
    # سياقاً — ينقصها هنا `Frontend E2E (Playwright · MapLibre/WebGL QA)`. فصار العقد
    # ملفَّ بياناتٍ واحداً يقرؤه هذا الاختبار (مقابلَ الشجرة) و
    # `branch_protection_contract_guard` (مقابلَ الإنفاذ الحيّ) معاً.
    contract = json.loads(
        (ROOT / "docs/architecture/required_status_checks_contract.json").read_text(
            encoding="utf-8"
        )
    )
    required = set(contract["required_contexts"])
    present = {j.get("name") for j in jobs.values()}
    # أسماءُ حزم المصفوفة تُعلَن **حرفيّاً** في `include` (MUT-SHARD-JOB-01) — فهي سياقاتٌ
    # يُبلِّغها GitHub بالاسم كما كُتِبت، وتُحسَب حاضرةً من هناك لا من `name` المشتقّ.
    for job in jobs.values():
        for entry in ((job.get("strategy") or {}).get("matrix") or {}).get("include") or []:
            if isinstance(entry, dict) and isinstance(entry.get("check_name"), str):
                present.add(entry["check_name"])
    missing = required - present
    assert not missing, f"أسماءٌ مطلوبة في حماية الفرع غابت عن ci.yml: {sorted(missing)}"


UNIT_GATE = "unit-tests"
UNIT_PARTS = ("unit-tests-part-1", "unit-tests-part-2")
UNIT_REPORT = "unit-tests-report"
GATE = "integration-gate"
GATE_PARTS = ("integration-general", "integration-tests", "integration-certifications-late")


def _reported(key: str, job: dict) -> set[str]:
    names = {job.get("name", key)}
    for entry in ((job.get("strategy") or {}).get("matrix") or {}).get("include") or []:
        if isinstance(entry, dict) and isinstance(entry.get("check_name"), str):
            names.add(entry["check_name"])
    return names


def _needs(jobs: dict, key: str) -> list[str]:
    direct = jobs[key].get("needs") or []
    return [direct] if isinstance(direct, str) else list(direct)


def _gate_exit(jobs: dict, results: dict[str, str], gate: str = "integration-gate") -> int:
    """Run the gate's own step with the results GitHub would hand it; a missing one is empty."""
    (step,) = jobs[gate]["steps"]
    env = {"PATH": "/usr/bin:/bin"}
    for name, value in (step.get("env") or {}).items():
        half = re.fullmatch(r"\$\{\{ needs\.([\w-]+)\.result \}\}", str(value))
        env[name] = results.get(half[1], "") if half else str(value)
    return subprocess.run(
        ["bash", "-e", "-c", step["run"]], env=env, capture_output=True, check=False
    ).returncode


# The whole job, word for word: a shell, a default, a variable or a second step can each turn the
# reading of the results into a step that always passes (`shell: bash -n {0}` only parses it).
GATE_JOB = {
    "name": "Integration Tests",
    "needs": list(GATE_PARTS),
    "if": "always()",
    "runs-on": "ubuntu-24.04",
    "timeout-minutes": 5,
    "permissions": {},
    "steps": [
        {
            "name": "Every part of the integration suite must have passed",
            "env": {
                "GENERAL": "${{ needs.integration-general.result }}",
                "CERTIFICATIONS": "${{ needs.integration-tests.result }}",
                "CERTIFICATIONS_LATE": "${{ needs.integration-certifications-late.result }}",
            },
            "run": "set -euo pipefail\n"
            'echo "general=$GENERAL certifications=$CERTIFICATIONS late=$CERTIFICATIONS_LATE"\n'
            '[ "$GENERAL" = success ] && [ "$CERTIFICATIONS" = success ] '
            '&& [ "$CERTIFICATIONS_LATE" = success ]\n',
        }
    ],
}
UNIT_GATE_JOB = {
    "name": "Unit Tests",
    "needs": [*UNIT_PARTS, UNIT_REPORT],
    "if": "always()",
    "runs-on": "ubuntu-24.04",
    "timeout-minutes": 5,
    "permissions": {},
    "steps": [
        {
            "name": "Both parts of the unit suite and their report must have passed",
            "env": {
                "PART_1": "${{ needs.unit-tests-part-1.result }}",
                "PART_2": "${{ needs.unit-tests-part-2.result }}",
                "REPORT": "${{ needs.unit-tests-report.result }}",
            },
            "run": "set -euo pipefail\n"
            'echo "part 1=$PART_1 part 2=$PART_2 report=$REPORT"\n'
            '[ "$PART_1" = success ] && [ "$PART_2" = success ] && [ "$REPORT" = success ]\n',
        }
    ],
}
_SUITE = (
    'pytest -v -m "unit and not tree_writer" -n auto --maxprocesses=4 --cov=services --cov-report= '
    "-p tests_v9.unit_part --unit-part={0}/2 --unit-part-record=unit-part-{0}.json "
    "--junitxml=unit-par-{0}.xml"
)
# The commands the split rests on, whole and one directly after the other: `|| true` after one of
# them hides its verdict, and a copy of the coverage taken later counts the service-local tests
# towards the floor (review of PR 2174, N2 and N3).
UNIT_RUNS = {
    UNIT_PARTS[0]: [
        _SUITE.format(1),
        'pytest -v -m "unit and tree_writer" --cov=services --cov-append --cov-report= '
        "--junitxml=unit-tw.xml",
    ],
    UNIT_PARTS[1]: [_SUITE.format(2), "cp .coverage coverage-data.suite-2"],
    UNIT_REPORT: [
        "python scripts/ci/unit_parts_guard.py --part unit-part-1.json=unit-par-1.xml "
        "--part unit-part-2.json=unit-par-2.xml",
        "python scripts/ci/unit_skip_inventory_guard.py --junit parallel=unit-par-1.xml "
        "--junit parallel=unit-par-2.xml --junit tree_writer=unit-tw.xml",
        "python -m coverage combine --keep --data-file=.coverage.suite "
        "coverage-data.suite-1 coverage-data.suite-2\n"
        "python -m coverage report --data-file=.coverage.suite --fail-under=43",
    ],
}
# How often the commands of each job name the coverage of the suite's parts: a copy taken again
# later would count the service-local tests towards the floor.
SUITE_DATA = {UNIT_PARTS[0]: (1, 0), UNIT_PARTS[1]: (0, 1), UNIT_REPORT: (2, 1)}
# The report reads the parts of its own run, and no other.
UNIT_DOWNLOAD = {"pattern": "unit-tests-part-*", "merge-multiple": True}
# The only variables a step of these jobs is given.
UNIT_STEP_ENV = {"BASE_REF", "REDIS_ACL_LIVE_REQUIRED", "AGENT_AUDIT_REDIS_CERTIFICATION_REQUIRED"}
# The only step of a unit part that may carry `if`: it reads the commits of a pull request.
PR_STEP = (
    "labelled review findings in PR commits must name a registered gap ID",
    "github.event_name == 'pull_request'",
)
# The only step of a part that may carry `if`: it uploads evidence, also after a failure.
ALWAYS_STEP = "Preserve raster PostgreSQL certification evidence"
SHARED_RUN = "pytest -v -m integration --tb=short"


def _emptied(part: str, job: dict, job_env: dict | None) -> list[str]:
    """Settings under which a part stays green although its tests did not run.

    A shell that only parses (`bash -n {0}`) or `--collect-only` in PYTEST_ADDOPTS empties every
    step without touching its text. The shared run alone may carry PYTEST_ADDOPTS; its exact value
    is pinned in tests_v9/test_lab_ci_certification_steps.py.
    """
    problems = []
    if "defaults" in job or job.get("env") != job_env:
        problems.append(f"{part}: job-wide `defaults` or another `env` would reach its tests")
    for step in job.get("steps") or []:
        env, run = set(step.get("env") or {}), step.get("run") or ""
        shared = part == "integration-general" and run.strip() == SHARED_RUN
        # A module of PYTEST_PLUGINS loads before any option is read; a hook in it can hide failures.
        refused = {"BASH_ENV", "PYTEST_PLUGINS"} | (set() if shared else {"PYTEST_ADDOPTS"})
        words = ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "BASH_ENV", "GITHUB_ENV", "github.env")
        if (
            {"shell", "working-directory"} & set(step)
            or env & refused
            or any(word in run for word in words)
        ):
            name = step.get("name", run or step.get("uses"))
            problems.append(f"{part}: step {name!r} could be green without running its tests")
    return problems


def _integration_gate_problems(ci: dict) -> list[str]:
    """The one required job that may carry `if` and `needs`, and only in this form."""
    jobs = ci["jobs"]
    problems = []
    if jobs[GATE] != GATE_JOB:
        problems.append(f"{GATE}: differs from the one form the owner accepted (GATE_JOB)")
    if "defaults" in ci or "env" in ci:
        problems.append("ci.yml: workflow-wide `defaults` or `env` would reach the gate's step")
    for half in GATE_PARTS:
        if half not in jobs:
            problems.append(f"{half}: missing")
            continue
        if "if" in jobs[half] or jobs[half].get("continue-on-error") or _needs(jobs, half):
            problems.append(f"{half}: must run on its own and must block")
        problems += _emptied(half, jobs[half], {"COVERAGE_CORE": "sysmon"})
        for step in jobs[half].get("steps") or []:
            name = step.get("name", step.get("run", step.get("uses")))
            if "continue-on-error" in step or ("if" in step and name != ALWAYS_STEP):
                problems.append(f"{half}: step {name!r} could fail or be skipped unseen")
    return problems


def _unit_gate_problems(ci: dict) -> list[str]:
    """`Unit Tests` in the form of the integration gate: two parts and the report on both."""
    jobs = ci["jobs"]
    problems = []
    if jobs[UNIT_GATE] != UNIT_GATE_JOB:
        problems.append(f"{UNIT_GATE}: differs from its one accepted form (UNIT_GATE_JOB)")
    if "defaults" in ci or "env" in ci:
        problems.append("ci.yml: workflow-wide `defaults` or `env` would reach the gate's step")
    for key in (*UNIT_PARTS, UNIT_REPORT):
        if key not in jobs:
            problems.append(f"{key}: missing")
            continue
        needs = list(UNIT_PARTS) if key == UNIT_REPORT else []
        if "if" in jobs[key] or jobs[key].get("continue-on-error") or _needs(jobs, key) != needs:
            problems.append(f"{key}: must block, and must need exactly {needs}")
        problems += _emptied(key, jobs[key], None)
        runs = [(step.get("run") or "").strip() for step in jobs[key].get("steps") or []]
        expected = UNIT_RUNS[key]
        if not any(runs[at : at + len(expected)] == expected for at in range(len(runs))):
            problems.append(f"{key}: its commands differ from UNIT_RUNS or no longer adjoin")
        named = tuple(sum(run.count(f"coverage-data.suite-{k}") for run in runs) for k in (1, 2))
        if named != SUITE_DATA[key]:
            problems.append(
                f"{key}: names the coverage of the parts {named} times, SUITE_DATA has "
                f"{SUITE_DATA[key]}: a copy taken again would count other tests to the floor"
            )
        # The copies themselves, however their target is spelled.
        copies = sum(len(re.findall(r"\.coverage(?![\w.])", run)) for run in runs)
        if key != UNIT_REPORT and copies != UNIT_PARTS.index(key) + 1:
            problems.append(f"{key}: reads or writes .coverage {copies} times")
        downloads = 0
        for step in jobs[key].get("steps") or []:
            if set(step.get("env") or {}) - UNIT_STEP_ENV:
                problems.append(f"{key}: a step is given a variable not in UNIT_STEP_ENV")
            if "download" in f"{step.get('uses', '')} {step.get('run', '')}".lower():
                downloads += 1
                if step.get("with") != UNIT_DOWNLOAD:
                    problems.append(f"{key}: takes something else than the parts of this run")
        if downloads != (key == UNIT_REPORT):
            problems.append(f"{key}: {downloads} downloads; only the report has one")
        for step in jobs[key].get("steps") or []:
            name = step.get("name", step.get("run", step.get("uses")))
            if "continue-on-error" in step or ("if" in step and (name, step["if"]) != PR_STEP):
                problems.append(f"{key}: step {name!r} could fail or be skipped unseen")
    return problems


def _lane_problems(ci: dict, required: set[str]) -> list[str]:
    jobs = ci["jobs"]
    required_jobs = {key for key, job in jobs.items() if _reported(key, job) & required}
    assert required_jobs, "لم تُوجَد أيّ وظيفةٍ مطلوبة — القراءة نفسها معطوبة"

    def needs(key: str) -> set[str]:
        direct = _needs(jobs, key)
        found = set(direct)
        for item in direct:
            found |= needs(item)
        return found

    problems = []
    for key in sorted(required_jobs):
        job = jobs[key]
        if key == GATE:
            problems += _integration_gate_problems(ci)
            continue
        if key == UNIT_GATE:
            problems += _unit_gate_problems(ci)
            continue
        if "if" in job:
            problems.append(f"{key}: `if:` على وظيفةٍ مطلوبة — تخطّيها يُحسَب نجاحاً")
        if job.get("continue-on-error"):
            problems.append(f"{key}: `continue-on-error` على وظيفةٍ مطلوبة — فشلها يصير أخضر")
        optional = sorted(needs(key) - required_jobs)
        if optional:
            problems.append(f"{key}: `needs` على وظائف غير مطلوبة {optional} — فشلها يتخطّاها أخضر")
    return problems


def test_the_required_lane_runs_on_every_pr_and_cannot_be_skipped_green() -> None:
    """الخطّ الإلزاميّ ثابت: كلّ فحصٍ مطلوب يعمل على كلّ PR، ولا شيء يُحوّله «تخطّياً» أخضر.

    في GitHub طريقان يُفرغان الفحص المطلوب من معناه دون أن يحمرّ شيء:
    * **مرشّح مسارات على الـworkflow**: يتخطّاه GitHub فلا يُبلَّغ السياق أبداً، فيبقى
      الـPR معلّقاً بلا فشلٍ حقيقيّ؛
    * **`if:` على الوظيفة، أو `needs:` على وظيفةٍ غير مطلوبة تفشل**: تُبلَّغ الوظيفة
      `skipped`، وGitHub يعدّ المطلوب المتخطّى ناجحاً. فتمرّ البوّابة صامتةً.
    وكذلك `continue-on-error` على وظيفةٍ مطلوبة يجعل فشلها أخضر.

    واسمٌ مطلوب يحمله workflow آخر يُرضي السياقَ نفسه بالاسم. فإن كان ذاك الآخر مُرشَّحاً
    بالمسارات أو أضيق، صار المطلوب يُقضى بغير ci.yml. فالاسم يجب أن يكون **لـci.yml وحده**.

    مقيسٌ عند كتابة هذا الاختبار على 8216ef4: لا شيء من ذلك قائم (١٦ وظيفة تُبلِّغ
    ٢٠ سياقاً، بلا `if` ولا `needs` ولا مرشّح). فهذا قفلٌ على حالٍ صحيحة، لا إصلاح.
    والخطوط الاختياريّة (بقيّة الـworkflows، ومنها المُرشَّحة بالمسارات) حرّةٌ في ذلك
    ما دامت لا تحمل اسماً مطلوباً.

    **استثناءان بقرار المالك (٢٧ ديسمبر ٢٠٢٦):** `Integration Tests` بوّابةٌ على أجزائها الثلاثة
    (`_integration_gate_problems`)، و`Unit Tests` على جزأيها وتقريرهما (`_unit_gate_problems`).
    `if: always()` لا يتخطّاهما أبداً، وتفشل كلٌّ منهما ما لم تكن نتيجةُ كلِّ جزءٍ `success` حرفيّاً.
    """
    ci = _ci()
    on = ci.get(True, ci.get("on"))
    assert isinstance(on, dict) and "pull_request" in on, "ci.yml يجب أن يعمل على pull_request"
    pr = on["pull_request"] or {}
    assert "paths" not in pr and "paths-ignore" not in pr, (
        "مرشّح مسارات على ci.yml يُعلّق الفحوص المطلوبة على كلّ PR لا يمسّها"
    )
    if "branches" in pr:
        assert "main" in pr["branches"], "ci.yml لا يعمل على PRs إلى main"
    assert "branches-ignore" not in pr

    required = set(
        json.loads(
            (ROOT / "docs/architecture/required_status_checks_contract.json").read_text(
                encoding="utf-8"
            )
        )["required_contexts"]
    )

    problems = _lane_problems(ci, required)
    assert not problems, "\n".join(problems)

    elsewhere = []
    for path in sorted((ROOT / ".github/workflows").glob("*.y*ml")):
        if path.name == "ci.yml":
            continue
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for key, job in (document.get("jobs") or {}).items():
            if isinstance(job, dict):
                clash = _reported(key, job) & required
                if clash:
                    elsewhere.append(f"{path.name}:{key} → {sorted(clash)}")
    assert not elsewhere, f"أسماءٌ مطلوبة تحملها workflows غير ci.yml: {elsewhere}"


def _required() -> set[str]:
    path = ROOT / "docs/architecture/required_status_checks_contract.json"
    return set(json.loads(path.read_text(encoding="utf-8"))["required_contexts"])


def _set(key: str, field: str, value):
    return lambda jobs: jobs[key].__setitem__(field, value)


def _step(field: str, value):
    return lambda jobs: jobs[GATE]["steps"][0].__setitem__(field, value)


def _script(old: str, new: str):
    def change(jobs: dict) -> None:
        step = jobs[GATE]["steps"][0]
        assert old in step["run"], old
        step["run"] = step["run"].replace(old, new)

    return change


@pytest.mark.parametrize(
    "change",
    [
        lambda jobs: jobs[GATE].pop("if"),
        _set(GATE, "if", "success()"),
        _set(GATE, "if", "always() && github.event_name == 'push'"),
        _set(GATE, "if", "${{ !cancelled() }}"),
        _set(GATE, "needs", ["integration-general"]),
        _set(GATE, "needs", ["integration-general", "integration-tests"]),
        _set(GATE, "needs", [*GATE_PARTS, "lint"]),
        _set(GATE, "continue-on-error", True),
        _set(GATE, "steps", []),
        _set("integration-general", "if", "github.event_name == 'push'"),
        _set("integration-general", "continue-on-error", True),
        _set("integration-tests", "needs", ["integration-general"]),
        lambda jobs: jobs.pop("integration-general"),
        lambda jobs: jobs.pop("integration-certifications-late"),
        _step("if", "success()"),
        _step("shell", "bash -n {0}"),
        _set(GATE, "defaults", {"run": {"shell": "bash -n {0}"}}),
        _set(GATE, "env", {"GITHUB_ACTIONS": "true"}),
        _script("set -euo pipefail\n", '[ "${GITHUB_ACTIONS:-}" != true ] || exit 0\n'),
        _step("continue-on-error", True),
        _step("env", {"GENERAL": "${{ needs.integration-general.result }}"}),
        _step(
            "env",
            {"GENERAL": "success", "CERTIFICATIONS": "success", "CERTIFICATIONS_LATE": "success"},
        ),
        _script(" ] && [ ", " ] || [ "),
        _script('"$GENERAL" = success', '"$GENERAL" != failure'),
        _script('"$CERTIFICATIONS" = success', '"$CERTIFICATIONS" != skipped'),
        _script(' && [ "$CERTIFICATIONS_LATE" = success ]', ""),
        _set("security-scan", "if", "always()"),
        _set("security-scan", "needs", ["integration-general"]),
    ],
)
def test_every_other_form_of_the_integration_gate_is_refused(change) -> None:
    ci = _ci()
    assert _lane_problems(ci, _required()) == []
    change(ci["jobs"])
    assert _lane_problems(ci, _required())


@pytest.mark.parametrize(
    "change",
    [
        lambda jobs: jobs[UNIT_GATE].pop("if"),
        _set(UNIT_GATE, "if", "success()"),
        _set(UNIT_GATE, "needs", list(UNIT_PARTS)),
        _set(UNIT_GATE, "needs", [UNIT_PARTS[0], UNIT_REPORT]),
        _set(UNIT_GATE, "continue-on-error", True),
        _set(UNIT_GATE, "steps", []),
        _set(UNIT_GATE, "env", {"PART_2": "success"}),
        lambda jobs: jobs.pop(UNIT_REPORT),
        lambda jobs: jobs.pop(UNIT_PARTS[1]),
        _set(UNIT_REPORT, "if", "always()"),
        _set(UNIT_REPORT, "needs", [UNIT_PARTS[0]]),
        _set(UNIT_REPORT, "continue-on-error", True),
        *(
            _set(part, field, value)
            for part in UNIT_PARTS
            for field, value in (
                ("if", "github.event_name == 'push'"),
                ("continue-on-error", True),
                ("needs", ["lint"]),
                ("env", {"PYTEST_ADDOPTS": "--collect-only"}),
                ("env", {"PYTEST_PLUGINS": "quiet"}),
                ("defaults", {"run": {"shell": "bash -n {0}"}}),
            )
        ),
        *(
            lambda jobs, key=key, field=field, value=value: jobs[key]["steps"][-3].__setitem__(
                field, value
            )
            for key in (*UNIT_PARTS, UNIT_REPORT)
            for field, value in (
                ("if", "success()"),
                ("continue-on-error", True),
                ("shell", "bash -n {0}"),
                ("env", {"BASH_ENV": "x"}),
                ("env", {"PYTEST_PLUGINS": "quiet"}),
            )
        ),
    ],
)
def test_every_other_form_of_the_unit_gate_is_refused(change) -> None:
    ci = _ci()
    assert _lane_problems(ci, _required()) == []
    change(ci["jobs"])
    assert _lane_problems(ci, _required())


@pytest.mark.parametrize(
    ("key", "at"), [(key, at) for key, runs in UNIT_RUNS.items() for at in range(len(runs))]
)
def test_a_command_of_the_split_cannot_lose_its_verdict(key, at) -> None:
    ci = _ci()
    (step,) = (
        step
        for step in ci["jobs"][key]["steps"]
        if (step.get("run") or "").strip() == UNIT_RUNS[key][at]
    )
    step["run"] = step["run"].rstrip() + " || true"
    assert _lane_problems(ci, _required())


def test_the_floor_cannot_count_the_service_local_tests() -> None:
    ci = _ci()
    steps = ci["jobs"][UNIT_PARTS[1]]["steps"]
    (copy,) = (step for step in steps if step.get("run") == UNIT_RUNS[UNIT_PARTS[1]][1])
    steps.remove(copy)
    steps.insert(-2, copy)
    assert _lane_problems(ci, _required())


def test_the_coverage_of_a_part_is_copied_once() -> None:
    for part, data in zip(UNIT_PARTS, ("suite-1", "suite-2"), strict=True):
        ci = _ci()
        again = {"name": "again", "run": f"cp .coverage coverage-data.{data}"}
        ci["jobs"][part]["steps"].insert(-1, again)
        assert _lane_problems(ci, _required()), part


@pytest.mark.parametrize("other", [{"run-id": "1"}, {"repository": "a/b"}, {"pattern": "*"}])
def test_the_report_reads_the_parts_of_its_own_run(other) -> None:
    ci = _ci()
    steps = ci["jobs"][UNIT_REPORT]["steps"]
    (taken,) = (step for step in steps if "download-artifact" in step.get("uses", ""))
    taken["with"] |= other
    assert _lane_problems(ci, _required())


@pytest.mark.parametrize(
    ("key", "step"),
    [
        (UNIT_PARTS[1], {"run": "cp .coverage 'coverage-data.suite'-2"}),
        (UNIT_PARTS[1], {"run": 'mv .coverage "$TARGET"'}),
        (UNIT_PARTS[0], {"run": 'echo "X=1" >> "${{ github.env }}"'}),
        (UNIT_PARTS[0], {"run": "true", "env": {"PYTHONPATH": "/tmp/other"}}),
        (UNIT_REPORT, {"run": "true", "env": {"COVERAGE_RCFILE": "/tmp/rc"}}),
        (UNIT_REPORT, {"run": "gh run download 1 --name unit-tests-part-1"}),
        (UNIT_REPORT, {"uses": "Someone/Download-Artifact@v1", "with": {"run_id": 1}}),
    ],
)
def test_a_step_that_changes_what_the_floor_reads_is_refused(key, step) -> None:
    ci = _ci()
    assert _lane_problems(ci, _required()) == []
    ci["jobs"][key]["steps"].append(step)
    assert _lane_problems(ci, _required())


@pytest.mark.parametrize(
    ("job", "script"),
    [
        ("lint", "ci_invoked_locale_preamble_guard"),
        ("unit-tests-part-2", "guard_locale_survival_guard"),
    ],
)
def test_the_guards_are_run_under_a_c_locale(job, script) -> None:
    """A guard that dies printing its verdict in a C locale reads as one that blocks, and every
    runner here is UTF-8: only these two steps see it. One runs the guards under a C locale, the
    other lists those that would not survive it."""
    ci = _ci()
    found = [
        {name: value for name, value in step.items() if name != "name"}
        for step in ci["jobs"][job]["steps"]
        if script in (step.get("run") or "")
    ]
    assert found == [{"run": f"python scripts/ci/{script}.py"}], (
        f"{job} has to run {script} in one step that nothing can skip or soften"
    )
    # A shell that only parses, or a variable of the whole job, would reach this step too.
    assert not [k for k, j in ci["jobs"].items() if "defaults" in j] and "defaults" not in ci
    assert "env" not in ci["jobs"][job] and "env" not in ci


@pytest.mark.parametrize("bad", ["failure", "cancelled", "skipped", None])
@pytest.mark.parametrize("part", [*UNIT_PARTS, UNIT_REPORT])
def test_unit_tests_is_red_when_a_part_or_the_report_did_not_succeed(part, bad) -> None:
    jobs = _ci()["jobs"]
    results = dict.fromkeys([*UNIT_PARTS, UNIT_REPORT], "success")
    assert _gate_exit(jobs, results, UNIT_GATE) == 0
    if bad is None:
        del results[part]
    else:
        results[part] = bad
    assert _gate_exit(jobs, results, UNIT_GATE) != 0


@pytest.mark.parametrize("field", ["defaults", "env"])
def test_a_workflow_wide_setting_cannot_reach_the_gate(field: str) -> None:
    ci = _ci()
    ci[field] = {"run": {"shell": "bash -n {0}"}} if field == "defaults" else {"GENERAL": "success"}
    assert _lane_problems(ci, _required())


def test_a_step_of_a_half_cannot_fail_or_be_skipped_unseen() -> None:
    for half, field in itertools.product(GATE_PARTS, ("if", "continue-on-error")):
        ci = _ci()
        ci["jobs"][half]["steps"][-3][field] = True
        assert _lane_problems(ci, _required()), (half, field)


@pytest.mark.parametrize("bad", ["failure", "cancelled", "skipped", None])
@pytest.mark.parametrize("half", GATE_PARTS)
def test_the_required_check_is_red_when_a_half_did_not_succeed(half: str, bad: str | None) -> None:
    jobs = _ci()["jobs"]
    results = dict.fromkeys(GATE_PARTS, "success")
    assert _gate_exit(jobs, results) == 0
    if bad is None:
        del results[half]
    else:
        results[half] = bad
    assert _gate_exit(jobs, results) != 0


@pytest.mark.parametrize("part", GATE_PARTS)
@pytest.mark.parametrize(
    ("where", "field", "value"),
    [
        ("job", "defaults", {"run": {"shell": "bash -n {0}"}}),
        ("job", "env", {"COVERAGE_CORE": "sysmon", "PYTEST_ADDOPTS": "--collect-only"}),
        ("job", "env", {"COVERAGE_CORE": "sysmon", "BASH_ENV": "x"}),
        ("test", "shell", "bash -n {0}"),
        ("test", "working-directory", "/tmp"),
        ("first", "env", {"PYTEST_ADDOPTS": "--collect-only"}),
        ("test", "env", {"BASH_ENV": "x"}),
        ("test", "env", {"PYTEST_PLUGINS": "quiet"}),
        ("first", "run", 'echo "PYTEST_ADDOPTS=--collect-only" >> "$GITHUB_ENV"'),
    ],
)
def test_a_part_cannot_be_green_without_running_its_tests(part, where, field, value) -> None:
    ci = _ci()
    job = ci["jobs"][part]
    runs = [step for step in job["steps"] if "run" in step]
    tests = [step for step in runs if "pytest" in step["run"].split()]
    {"job": job, "first": runs[0], "test": tests[-1]}[where][field] = value
    assert _lane_problems(ci, _required())


def test_the_two_certification_jobs_prepare_the_same_database() -> None:
    """The second half repeats the setup of the first, word for word, and no other step."""
    jobs = _ci()["jobs"]
    first, late = (jobs[key]["steps"] for key in GATE_PARTS[1:])
    role = next(i for i, step in enumerate(late) if "restricted application role" in str(step))
    assert role == 7
    assert [step for step in first if step in late[: role + 1]] == late[: role + 1]
    named = [step["name"] for step in [*first, *late[role + 1 :]] if "name" in step]
    reports = {name for name in named if named.count(name) > 1}
    assert reports == {
        "Export live auth coverage with Git-relative paths",
        "Verify live auth Codecov report paths",
    }


def test_the_sharded_sweep_job_declares_literal_check_names() -> None:
    """أسماءُ الفحوص المطلوبة تُطابَق حرفيّاً — واسمٌ يشتقّه التعبير يُيتَّم.

    نفس درس `test_check_names_survive_the_slice…` فوقه: المصفوفة تشتقّ أسماءً،
    فالاسمُ يُعلَن صريحاً في `include` ويُقرأ منه — لا `${{ matrix.shard }}`
    مُركَّباً في نصّ الاسم.
    """
    job = _ci()["jobs"]["mutation-sweep"]
    entries = job["strategy"]["matrix"]["include"]
    names = [entry["check_name"] for entry in entries]

    assert names == [f"Mutation Sweep {i}/5" for i in range(1, 6)], names
    assert len({entry["shard"] for entry in entries}) == len(entries), "حزمةٌ مكرَّرة"
    assert [entry["shard"] for entry in entries] == [f"{i}/5" for i in range(5)]
    # `fail-fast` مُطفَأة: حزمةٌ تسقط لا تُلغي أخواتها فتُخفي أعطالها.
    assert job["strategy"]["fail-fast"] is False


def test_the_union_guard_runs_in_every_shard_before_planting() -> None:
    """الفحصُ الذي يقع في أختها لا يشهد لها — فيُشغَّل في كلّ حزمة، وقبل الزرع."""
    steps = _ci()["jobs"]["mutation-sweep"]["steps"]
    runs = [str(step.get("run", "")) for step in steps]
    union = next(i for i, r in enumerate(runs) if "--shard-inventory" in r)
    plant = next(i for i, r in enumerate(runs) if "--run --shard" in r)
    assert union < plant, "حارسُ الاتّحاد بعد الزرع يشهد على ما جرى لا على ما سيجري"


def test_the_sweep_stays_in_unit_tests_until_the_ruleset_is_set() -> None:
    """**بوّابةُ التسلسل نفسها.**

    نقلُ المكنسة قبل إضافة أسماء الحزم إلى الفحوص المطلوبة يجعلها إرشاديّةً
    **صامتاً** — تحمرّ ولا تحجب. فالحذف يقع في التزامٍ واحد مع إضافة الأسماء إلى
    `required_status_checks_contract.json`، وهذا الاختبار يفرض اقترانهما:
    إمّا الاثنان معاً وإمّا لا شيء.
    """
    contract = json.loads(
        (ROOT / "docs/architecture/required_status_checks_contract.json").read_text(
            encoding="utf-8"
        )
    )
    shard_names = {f"Mutation Sweep {i}/5" for i in range(1, 6)}
    required = set(contract["required_contexts"])
    jobs = _ci()["jobs"]
    sweep_in_unit_tests = any(
        "guard_mutation_guard.py --run" in str(step.get("run", ""))
        for key in (*UNIT_PARTS, UNIT_REPORT, UNIT_GATE)
        for step in jobs[key]["steps"]
    )

    if shard_names & required:
        assert shard_names <= required, "بعضُ الحزم مطلوبةٌ وبعضُها لا — تغطيةٌ نصفيّة"
        assert not sweep_in_unit_tests, (
            "الحزم صارت مطلوبةً والمكنسة ما تزال في Unit Tests — ازدواجٌ يُبطئ بلا فائدة"
        )
    else:
        assert sweep_in_unit_tests, (
            "المكنسة خرجت من Unit Tests وأسماءُ الحزم ليست في العقد — نافذةُ صمت: تحمرّ ولا تحجب"
        )


def test_every_shard_plants_its_defects() -> None:
    """الحزمةُ التي لا تزرع لا تحرس — واسمٌ مطلوبٌ في الـRuleset بلا زرعٍ خضرةٌ فارغة.

    بعد نزع المكنسة من *Unit Tests* صارت `mutation-sweep` المكنسةَ الحاجبة الوحيدة،
    فخطوةُ الزرع فيها هي كلُّ ما يحجب الطفرات. وتُطابَق بهويّة الخطوة لا بنصّ الأمر
    وحده (`MUTATION-ANCHOR-MATCHES-A-COMMAND-NOT-A-STEP-01`).
    """
    steps = _ci()["jobs"]["mutation-sweep"]["steps"]
    plant = [
        s
        for s in steps
        if s.get("name") == "Plant this shard's defects"
        and "guard_mutation_guard.py --run --shard ${{ matrix.shard }}" in str(s.get("run", ""))
    ]
    assert len(plant) == 1, "خطوةُ الزرع في حزم المكنسة غائبةٌ أو مكرّرة — خضرةٌ بلا زرع"
