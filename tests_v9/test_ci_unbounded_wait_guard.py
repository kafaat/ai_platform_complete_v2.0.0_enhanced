"""القاعدتان لـ`CI-UNBOUNDED-PROVISIONING-WAIT-01` — كلٌّ مُكذَّبةٌ وحدها.

قِيس في تشغيل 32073296568 أنّ `Integration Tests` علقت 112 دقيقة ثمّ بقيت معلَّقة،
والحصرُ يضع التعليق داخل `apt-get`: السحب اكتمل ومعرّفا الحاويتين طُبِعا، ولم يظهر
سطرُ جاهزيّةٍ واحد — والحلقة مسقوفة فلا تُفسّره.

**ولماذا حالتان لا واحدة:** القاعدتان تسقطان لأسبابٍ مختلفة وتُصلَح كلٌّ وحدها.
اختبارٌ يجمعهما كان سيمرّ على نكوصِ إحداهما ما دامت الأخرى قائمة — وهو صنف
«حارسٌ يُبلِغ عن سؤالٍ لم يطرحه».

يُنسَخ `.github/workflows` إلى مستودعٍ اصطناعيّ ويُزرَع العطل فيه، فلا تُمَسّ الشجرة
القانونيّة ولا يُقاس الحارسُ بشجرةٍ أُصلِحت سلفاً.
"""

from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.security]

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "scripts/ci/ci_unbounded_wait_guard.py"
spec = importlib.util.spec_from_file_location("ci_unbounded_wait_guard", PATH)
assert spec and spec.loader
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)


def _sandbox(tmp_path, monkeypatch):
    """يُنسَخ **الموضعان** — الـworkflows وسكربتات `scripts/ci` — لأنّ الحارس يمسحهما.

    نسخُ أحدهما وحده كان سيُنتِج سرابَ تغطية: الطفرة تُزرَع حيث لا يُقاس.
    """
    dst = tmp_path / ".github/workflows"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(ROOT / ".github/workflows", dst)
    scripts = tmp_path / "scripts/ci"
    scripts.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(ROOT / "scripts/ci", scripts)
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "WORKFLOWS", dst)
    return dst


def test_the_current_tree_has_no_unbounded_provisioning_wait():
    assert mod.findings() == []


def test_an_unbounded_apt_get_is_blocked(tmp_path, monkeypatch):
    """يُزرَع الشكل الذي كان قائماً قبل `#868` حرفيّاً — لا شكلاً مصطنعاً.

    وموضعه اليوم **السكربت** لا الـworkflow: نقلُ الكتلة إلى
    `resilient_apt_install.sh` أخرج `apt-get` من ملفّات الـworkflows كلّها، فلو بقي
    مدى الحارس عليها وحدها لصار هذا الاختبار يزرع حيث لا يُقاس — **سرابَ تغطية**.
    """
    _sandbox(tmp_path, monkeypatch)
    sh = tmp_path / "scripts/ci/resilient_apt_install.sh"
    text = sh.read_text(encoding="utf-8")
    bounded = 'sudo timeout -k 10 "$APT_TIMEOUT" apt-get update -qq'
    assert bounded in text, "المرساة انحرفت — أعد قراءة دالّة attempt"
    sh.write_text(text.replace(bounded, "sudo apt-get update -qq", 1), encoding="utf-8")
    assert any("apt-get بلا `timeout`" in x for x in mod.findings()), mod.findings()


def test_a_db_job_without_a_job_timeout_is_blocked(tmp_path, monkeypatch):
    wf = _sandbox(tmp_path, monkeypatch) / "ci.yml"
    text = wf.read_text(encoding="utf-8")
    marker = (
        "  integration-tests:\n"
        "    permissions:\n"
        "      contents: read\n"
        "      packages: read\n"
        "    name: Integration Certifications\n"
        "    runs-on: ubuntu-24.04\n"
        "    # سقف صارم: المدّة الطبيعيّة المقيسة وصلت ~٣٠ دقيقة مع اتّساع خطوات الشهادات الحيّة\n"
        "    # (تشغيلان 49931347641 و49934337963 أُلغيا عند الخطوة ٦٩ بعد نجاح ٦٨ خطوة اختبار)؛\n"
        "    # رفع السقف إلى ٤٥ يمنع الإلغاء الكاذب ويبقي حمايةً من التجمّد (٦ ساعات افتراضيّاً).\n"
        "    timeout-minutes: 45\n"
    )
    assert marker in text, "المرساة انحرفت — أعد قراءة ترويسة الوظيفة"
    wf.write_text(
        text.replace(
            marker,
            "  integration-tests:\n    name: Integration Certifications\n    runs-on: ubuntu-24.04\n",
            1,
        ),
        encoding="utf-8",
    )
    assert any("بلا `timeout-minutes`" in x for x in mod.findings()), mod.findings()


def test_a_tool_that_calls_apt_from_inside_itself_must_be_bounded(tmp_path, monkeypatch):
    """القاعدة ② تبحث عن `apt-get` **نصّاً**، فأفلت منها من يستدعيه من جوفه.

    مقيس على هذا المستودع: `npx playwright install --with-deps` علق **٨٠+ دقيقة** في
    التشغيل 32160054946 وحجب PR شجرتُه خضراء، بينما نجحت الخطوة نفسها على **الرأس
    نفسه بالبايت** في التشغيل الشقيق 32160058172 في دقيقتين وخمس وخمسين ثانية. ولم
    تكن وظيفته تُقيم حاوية قاعدة، فلم تطلب ① سقفاً لها ⇒ **بلا حدَّين معاً**.
    """
    _sandbox(tmp_path, monkeypatch)
    # المرساة تتبع الشيفرة: الاستدعاء انتقل من `ci.yml` إلى السكربت الصامد حين
    # عُمِّم علاج APT عليه. وتركُها على الموضع القديم يجعل الاختبار يزرع حيث لا يُقاس.
    sh = tmp_path / "scripts/ci/resilient_playwright_install.sh"
    text = sh.read_text(encoding="utf-8")
    bounded = 'timeout -k 10 "$PW_TIMEOUT" npx playwright install'
    assert bounded in text, "المرساة انحرفت — أعد قراءة حلقة المحاولات"
    sh.write_text(text.replace(bounded, "npx playwright install", 1), encoding="utf-8")
    assert any("يستدعي apt-get من جوفه" in x for x in mod.findings()), mod.findings()


def test_a_job_that_provisions_over_the_network_without_a_cap_is_blocked(tmp_path, monkeypatch):
    """السقف مطلوبٌ لكلّ تجهيزٍ شبكيّ، لا لحاويات القواعد وحدها."""
    wf = _sandbox(tmp_path, monkeypatch) / "ci.yml"
    text = wf.read_text(encoding="utf-8")
    head = text.index("  frontend-e2e:")
    steps = text.index("    steps:", head)
    wf.write_text(
        text[:head]
        + "  frontend-e2e:\n"
        + "    name: Frontend E2E (Playwright · MapLibre/WebGL QA)\n"
        + "    runs-on: ubuntu-24.04\n"
        + text[steps:],
        encoding="utf-8",
    )
    f = mod.findings()
    assert any("frontend-e2e" in x and "timeout-minutes" in x for x in f), f
    # والرسالة تسمّي **ما وُجِد**: حارسٌ وسّع مداه وأبقى نصّه يُدين «حاوية قاعدة»
    # في وظيفةٍ لا حاوية فيها يوجّه قارئه إلى إصلاحٍ خاطئ. والعلامة المُسمّاة تتبع
    # الشيفرة أيضاً — صارت `scripts/ci/resilient_` بعد أن انتقل `--with-deps` إلى
    # السكربت، فيُقبَل أيٌّ منهما ما دامت الرسالة تسمّي علامةً حقيقيّة لا صنفاً افتراضاً.
    assert any(("--with-deps" in x or "scripts/ci/resilient_" in x) for x in f), f
    assert not any("frontend-e2e" in x and "حاوية قاعدة" in x for x in f), f


def test_an_unreadable_workflow_fails_closed_instead_of_being_skipped(tmp_path, monkeypatch):
    wf = _sandbox(tmp_path, monkeypatch) / "ci.yml"
    wf.write_text("jobs: [ this is not: valid yaml", encoding="utf-8")
    assert any("تعذّرت قراءة الـYAML" in x for x in mod.findings()), (
        "وثيقةٌ لا تُقرأ تُخرِج وظائفها من القياس كلّه — و«لم يُقَس» ليس «مرّ»"
    )


def test_the_host_side_readiness_probe_is_deliberately_not_forbidden(tmp_path, monkeypatch):
    """حدٌّ مُعلَن: القاعدة الثالثة حُذِفت لأنّ القياس كذّبها، لا لأنّها نُسيت.

    فرضتُ أوّلاً «اسأل الجاهزيّة داخل الحاوية»، فسقط التجهيز في تشغيل 32125050692:
    `pg_isready` عبر مقبس يونكس يقول «accepting connections» أثناء طور التهيئة —
    نقطةُ دخول صورة postgres تُشغّل خادماً مؤقّتاً ثمّ تُعيد تشغيله — فكسرت الحلقة
    وسقط الفحص النهائيّ. والاستجواب من المضيف عبر TCP هو المقياس الصحيح.

    هذا الاختبار يمنع إعادة القاعدة بحسن نيّة: من يُضيفها يجب أن يُبطِله عمداً،
    فيقرأ السبب قبل أن يُعيد العطل.
    """
    workflows = tmp_path / ".github/workflows"
    workflows.mkdir(parents=True)
    scripts = tmp_path / "scripts/ci"
    scripts.mkdir(parents=True)
    (workflows / "ci.yml").write_text(
        "jobs:\n"
        "  readiness:\n"
        "    timeout-minutes: 5\n"
        "    steps:\n"
        "      - run: pg_isready -h localhost -p 5432\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "WORKFLOWS", workflows)
    ci = (workflows / "ci.yml").read_text(encoding="utf-8")
    assert "pg_isready -h localhost" in ci, "الاستجواب من المضيف هو العقد المقيس"
    assert mod.findings() == [], "الحارس لا يجوز أن يُدين الاستجواب من المضيف"


def test_moving_apt_into_a_script_does_not_move_it_out_of_the_guard(tmp_path, monkeypatch):
    """الإصلاح الذي يفتح ثغرة — مقيس على هذه الشريحة نفسها.

    نُقِلت كتلة APT من ثلاث `run:` متطابقة إلى سكربتٍ واحد (مكسبٌ حقيقيّ: لا انحراف
    بين نسخٍ، ومنطقٌ يُختبَر). ولو بقي مدى الحارس على `.github/workflows` وحدها لكان
    النقل قد **أخرج الأمر من القياس** بلا أن يُنقِص سطراً من الحارس — وهو نفس درس ③
    بصيغةٍ أخرى: حدٌّ مربوطٌ بموضعٍ يفوته من ينتقل عنه.
    """
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "apt-get install -y -qq postgresql-client && break" not in ci, (
        "الكتلة المكرّرة أُزيلت — وإلّا فهذا الاختبار يقيس شجرةً أخرى"
    )
    scanned = sorted((ROOT / "scripts/ci").glob("*.sh"))
    assert any("apt-get" in p.read_text(encoding="utf-8") for p in scanned), (
        "APT يعيش في سكربت الآن؛ إن لم يعد كذلك فأعد النظر في هذا العقد"
    )
    _sandbox(tmp_path, monkeypatch)
    sh = tmp_path / "scripts/ci/resilient_apt_install.sh"
    sh.write_text(
        sh.read_text(encoding="utf-8").replace(
            'sudo timeout -k 10 "$APT_TIMEOUT" apt-get install -y -qq "$@"',
            'sudo apt-get install -y -qq "$@"',
            1,
        ),
        encoding="utf-8",
    )
    f = mod.findings()
    assert any("resilient_apt_install.sh" in x for x in f), f
