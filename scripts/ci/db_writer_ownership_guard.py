#!/usr/bin/env python3
"""`OWNERSHIP-CONTRACT-DECLARED-BUT-NEVER-MEASURED-01`: عقدٌ يُعلَن ولا يُقاس.

`docs/architecture/db_ownership.yml` يعلن لكلّ جدولٍ مالكاً وكُتّاباً وقُرّاءً —
**ولا شيء في الشجرة كان يقارن ما يُعلَن بما يقع**. فبقي العقدُ وثيقةَ نيّة، وانحرف
الكودُ عنه بصمت.

**العطلُ الذي وُجِد لأجله، مقيساً:** `db_ownership.yml:24` يعلن
``actuator_command_outbox`` مملوكاً لـ``actuator-service`` وكاتبُه هو وحده،
و``sahool-platform`` **قارئاً**. والمقيس أنّ ``sahool-platform`` يكتبه
(``phase_runtime_store.py``) وأنّ **لا قارئ له في كامل الشجرة**. والمثلُ في
``iot_command_dispatch`` — يكتبه ويقرؤه ويطالِبه ``sahool-platform`` وحده، بينما
العقدُ يعلنه قارئاً فقط. عطلان لم يكشفهما شيءٌ آليّ لأنّ **الفحص لم يكن موجوداً**.

**والقياسُ لا يُدين ما أذِن به العقدُ صراحةً:** الكتابةُ مشروعةٌ إن كانت الخدمةُ في
``writers``، **أو** كانت ``mirror`` الجدولِ — وهو جسرٌ انتقاليٌّ موثَّق
(``status: interim-bridge``) لا انحراف. فحارسٌ يخلط الاستثناءَ الموثَّقَ بالانحراف
يُنذِر كذباً، ويُدرَّب الناسُ على تجاهله، فيموت وهو أخضر.

**والكشفُ من شجرة البناء لا من النصّ** (درس
درسٌ مقيسٌ في #951): بحثٌ نصّيٌّ في
كامل الملفّ يتّهم التعليقَ الذي يشرح *لماذا* هُجِر مسارٌ، فيصير توثيقُ الإصلاح
مُبطِلاً له. هنا تُفحَص **سلاسلُ SQL الحرفيّة وحدَها**.

**والكتابةُ يُعرِّفها النحوُ لا الكلمة** (``A-WRITE-REGEX-CAPTURES-SQL-KEYWORDS-AS-TABLES-01``،
قِيس 2026-09-21): كلُّ لفظةٍ تلي ``UPDATE`` كانت تُسجَّل جدولاً، فادّعت المصنوعةُ كتابةَ
جداولَ اسمُها ``set`` و``skip`` و``the`` — من ``DO UPDATE SET`` و``FOR UPDATE SKIP LOCKED``
(قراءةٌ بقفل) ومن نثرِ التوثيق. الشرحُ المقيس عند ``_WRITE``.

**وأساسٌ ينزل ولا يصعد** (درس ``AN-EXEMPTION-LIST-WITH-NO-DESCENDING-CEILING-01``):
الراتشِت يفشل في الاتّجاهين — مخالفةٌ جديدة **ومدخلٌ بائتٌ لم يعد منحرفاً**. إعفاءٌ
بلا سقفٍ نازل ليس ديناً مؤجَّلاً بل شطبٌ صامت.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]


def with_carried_stamp(path, document: dict) -> dict:
    """ختمُ ``measured_on`` يتبع الحمولة لا HEAD (``deterministic_time.with_carried_stamp``).

    الاستيرادُ **كسولٌ عند الكتابة** لا عند التحميل: شواهدُ تنسخ هذا الملفّ وحده إلى شجرةٍ
    مؤقّتة وتُحمّله محرّكاً للقراءة (``build_main_inventory``) — واستيرادٌ عند التحميل أسقطها
    ``ENGINE_UNLOADABLE`` (CI على #1124). وفي نسخةٍ معزولةٍ بلا الوحدة يبقى السلوكُ السابق
    (ختمٌ طازج)؛ في المستودع الوحدةُ موجودةٌ دائماً.
    """
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    try:
        from deterministic_time import with_carried_stamp as carry
    except ImportError:
        return document
    return carry(path, document)


CONTRACT = ROOT / "docs" / "architecture" / "db_ownership.yml"
BASELINE = ROOT / "docs" / "architecture" / "db_writer_ownership_baseline.json"
# الفرزُ: لكلّ مخالفةٍ في الأساس أبعادٌ مقيسةٌ بالمحرّك نفسِه وصنفٌ مشتقٌّ بقاعدةٍ معلَنة —
# يُولَّد مع الأساس بـ`--generate` ويُقاس بياتُه في `findings()`. تصنيفٌ لا حكمٌ ولا حلّ.
TRIAGE = ROOT / "docs" / "architecture" / "db_writer_ownership_triage.json"

# `INSERT INTO` · `UPDATE` · `DELETE FROM` — و`ONLY` اختياريّة (PostgreSQL).
#
# **الكلمةُ وحدَها لا تُعرِّف الكتابة — النحوُ يُعرِّفها** (`A-WRITE-REGEX-CAPTURES-SQL-
# KEYWORDS-AS-TABLES-01`, قِيس 2026-09-21). كان يكفي أن تلي كلمةَ `UPDATE` أيُّ لفظةٍ
# لتُسجَّل جدولاً، وحرفيّاتُ SQL تُلتقَط من **كلّ** سلسلةٍ طولُها ≥ `_MIN_SQL_LEN` —
# وفيها نصُّ التوثيق. فأنتج الماسحُ ٢٤ مفتاحاً جدولُه لفظةٌ لا جدول: `set` من
# `ON CONFLICT … DO UPDATE SET`، و`skip`/`of` من `FOR UPDATE SKIP LOCKED` و`FOR UPDATE OF o`
# (وكلاهما **قراءةٌ بقفل** لا كتابة)، و`or` من `BEFORE UPDATE OR DELETE` في DDL مُقتبَس،
# و`the`/`to`/`a`/`one`/`must`/`of` من جملٍ إنجليزيّةٍ في docstrings («update **the** water
# ledger idempotently» · «revoking INSERT/UPDATE/DELETE from **the** platform role»).
#
# وليس هذا ضجيجاً تجميليّاً: المصنوعةُ تقول «هذه الخدمةُ تكتب هذا الجدول»، فادّعت كتابةَ
# جداولَ اسمُها `set` و`the`. ومن قرأها يقرأ دعوى كتابةٍ لا وجود لها — وهو الصنفُ نفسُه
# الذي سُجِّل هنا باسم `SCANNER-COUNTS-A-PATH-LITERAL-AS-A-USAGE-01`.
#
# فصار لكلّ عبارةٍ **شرطُ استمرارٍ نحويّ** يفرضه معيار SQL أصلاً: بعد جدولِ `UPDATE`
# تلزم `SET` (مع كنيةٍ اختياريّة)، وبعد `INSERT INTO` تلزم قائمةُ أعمدةٍ أو مصدرُ صفوف،
# وبعد `DELETE FROM` يلزم فاصلٌ نحويٌّ أو نهايةُ الجملة. فلا يُلتقَط `DO UPDATE SET` (ليس
# رأسَ عبارة) ولا `FOR UPDATE …` (قراءة) ولا نثرٌ.
#
# **والقياسُ قبل/بعد على الشجرة نفسِها (`0606bb67`):** ٢٧٩ → ٢٥٥ مفتاحاً، الفاقدُ ٢٤
# **كلُّها** لفظاتٌ لا جداول، و**صفرٌ** مكتسَب، و`survey()` ثابتٌ عند ٧١ — أي أنّ الشدَّ
# لم يُسقِط موضعَ كتابةٍ حقيقيّاً ولا حرّك الراتشِت الحاجب.
#
# **وحدُّ صدقٍ يبقى مُعلَناً:** نثرٌ يُحاكي النحوَ حرفاً بحرف ما يزال يمرّ — سطرُ
# توثيقٍ مثل «- INSERT into event_outbox  (same transaction)» يُقرأ عبارةً صحيحة. الشدُّ
# يُضيّق البابَ ولا يُغلِقه، والتمييزُ الكاملُ يحتاج مُحلِّلَ SQL لا نمطاً.
_WRITE = re.compile(
    r"""\b(?:
        INSERT\s+INTO\s+(?:ONLY\s+)?(?P<insert>[a-z_][a-z0-9_]*)\s*
            (?=\(|VALUES\b|SELECT\b|DEFAULT\s+VALUES\b|OVERRIDING\b|AS\b|WITH\b|TABLE\b)
      | UPDATE\s+(?:ONLY\s+)?(?P<update>[a-z_][a-z0-9_]*)\s+
            (?:(?:AS\s+)?[a-z_][a-z0-9_]*\s+)?(?=SET\b)
      | DELETE\s+FROM\s+(?:ONLY\s+)?(?P<delete>[a-z_][a-z0-9_]*)\s*
            (?:(?:AS\s+)?[a-z_][a-z0-9_]*\s*)?(?=$|[;)]|WHERE\b|USING\b|RETURNING\b)
    )""",
    re.IGNORECASE | re.VERBOSE,
)
# أقصرُ من هذا لا يحمل عبارةَ SQL كاملة — يقلّل الضجيج بلا إسقاطِ حالةٍ حقيقيّة.
_MIN_SQL_LEN = 12


def _matched_table(match: re.Match[str]) -> str:
    """الجدولُ من الفرع الذي طابق — فرعٌ واحدٌ يلتقط في كلّ مطابقة.

    بدونها كان `group(1)` يقرأ فرعَ `INSERT` وحدَه فيُعيد `None` لكلّ `UPDATE`/`DELETE`.
    """
    table = match.group("insert") or match.group("update") or match.group("delete")
    if table is None:  # pragma: no cover — لا فرعَ بلا التقاط في هذا النمط
        raise AssertionError(f"مطابقةٌ بلا جدول: {match.group(0)!r}")
    return table


_SKIP_PARTS = ("/.git/", "/node_modules/", "/tests/", "/test_", "/.venv/", "/site-packages/")

_SERVICE_ROOTS = ("scripts", "migrations", "shared", "agents", "bots")

# هويّةُ الخدمة في العقد هي اسمُها في compose لا اسمُ مجلّدها: `services/odoo-bridge/` يُبنى
# خدمةً باسم `sahool-erp-bridge` (`docker-compose.v9.yml`، و`ODOO_BRIDGE_URL` «legacy env alias»)،
# والعقدُ وخريطةُ الاستخراج يسمّيانها `erp-bridge`. بلا هذا الربط كان **المالكُ نفسُه** يُدان
# بالكتابة إلى جداوله (قِيس 2026-09-21: مدخلان في الأساس، `odoo_sync_log`/`odoo_sync_state`).
# يُثبِته `test_the_directory_identity_map_is_backed_by_compose` — لا اسمٌ هنا بلا كتلة compose.
_DIRECTORY_IDENTITY = {"odoo-bridge": "erp-bridge"}


def _service_of(rel: Path) -> str:
    """الخدمةُ من المسار: ``services/<اسم>/…`` أو الجذرُ العلويّ — والاسمُ هويّةُ compose."""
    parts = rel.parts
    if not parts:
        return "?"
    if parts[0] == "services" and len(parts) > 1:
        return _DIRECTORY_IDENTITY.get(parts[1], parts[1])
    if parts[0] in _SERVICE_ROOTS:
        return parts[0]
    return parts[0]


# These records have one authoritative writer even while legacy decision
# tables are in shadow mode. A widened YAML grant must not mask a second writer.
_EXCLUSIVE_WRITERS = {
    "irrigation_water_sources": "sahool-platform",
    "field_irrigation_source_assignments": "sahool-platform",
    "irrigation_water_quality_samples": "sahool-platform",
    "decision_execution_plans": "decision-service",
    "decision_dispatch_authorizations": "decision-service",
    "decision_execution_requests": "decision-service",
}


def load_contract() -> dict[str, Any]:
    """العقدُ يُقرأ من مفتاح ``tables``، ويُتحقَّق أنّه غيرُ فارغ.

    **هذا الشرطُ ليس تجميلاً.** أوّلُ صياغةٍ لهذا الحارس قرأت جذرَ YAML بدل
    ``tables``، فصار كلُّ جدولٍ «غيرَ مُصرَّحٍ عنه» وأبلغ الحارسُ **صفرَ مخالفات**
    على شجرةٍ تحمل خمساً وسبعين. حارسٌ يمرّ صفراً كاذباً أسوأُ من غيابه: يُقرَأ
    ضماناً ويُسجَّل تغطية.
    """
    raw = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    tables = raw.get("tables") if isinstance(raw, dict) and "tables" in raw else raw
    if not isinstance(tables, dict) or len(tables) < 100:
        raise SystemExit(
            f"OWNERSHIP_CONTRACT_UNREADABLE: {CONTRACT} أعطى "
            f"{len(tables) if isinstance(tables, dict) else 'لا شيء'} جدولاً — "
            "الحارسُ كان سيمرّ صفراً كاذباً، فيفشل صراحةً بدلاً من ذلك"
        )
    for table, owner in _EXCLUSIVE_WRITERS.items():
        if table not in tables:
            continue  # Partial contracts are used by isolated scanner tests.
        rule = tables[table]
        if (
            not isinstance(rule, dict)
            or rule.get("owner") != owner
            or rule.get("writers") != [owner]
        ):
            raise SystemExit(
                f"EXCLUSIVE_WRITER_REQUIRED: {table} must be owned and written only by {owner}"
            )
    return tables


def _write_allowed(table: str, service: str, contract: dict[str, Any]) -> bool:
    meta = contract.get(table)
    if not isinstance(meta, dict):
        return True  # جدولٌ خارج العقد — لا يُدان بما لم يُعلَن عنه
    if service in (meta.get("writers") or []):
        return True
    # جسرٌ انتقاليٌّ موثَّق: `mirror` + `status: interim-bridge` إذنٌ صريح لا انحراف.
    return meta.get("mirror") == service


_SQLITE_IMPORT_ROOTS = {"sqlite3", "aiosqlite"}
_POSTGRES_IMPORT_ROOTS = {"asyncpg", "psycopg", "psycopg2", "pg8000"}


class _AstEvidence:
    """Index relevant nodes once per parsed file; preserve ast.walk ordering.

    This is invocation-local scanner evidence, not a cross-run source cache. The
    four relevant node types are exactly the ones consumed by backend, write,
    read, and table-name-value scanners. Nested f-string subtree exclusion still
    uses the original AST descendants and identity, not a lexical approximation.
    """

    def __init__(self, tree: ast.AST):
        self.nodes = tuple(
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom, ast.JoinedStr))
            or (isinstance(node, ast.Constant) and isinstance(node.value, str))
        )


_ScanTree = ast.AST | _AstEvidence


def _evidence_nodes(tree: _ScanTree):
    return tree.nodes if isinstance(tree, _AstEvidence) else ast.walk(tree)


def _import_roots(tree: _ScanTree) -> set[str]:
    """Top-level imported module names; aliases do not change backend identity."""
    roots: set[str] = set()
    for node in _evidence_nodes(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".", 1)[0])
    return roots


def _db_backend(tree: _ScanTree) -> str:
    """Conservative backend evidence: unknown remains PostgreSQL-scan in-scope."""
    roots = _import_roots(tree)
    sqlite = bool(roots & _SQLITE_IMPORT_ROOTS)
    postgres = bool(roots & _POSTGRES_IMPORT_ROOTS)
    if sqlite and not postgres:
        return "sqlite"
    if postgres:
        return "postgres"
    return "unknown"


def _sql_literals(tree: _ScanTree):
    for node in _evidence_nodes(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if len(node.value) >= _MIN_SQL_LEN:
                yield node.value


def _python_sources(base: Path):
    """(المسارُ النسبيّ، الشجرةُ النحويّة) لكلّ ملفّ بايثون داخل نطاق المسح — مصدرٌ واحد للماسحَين."""
    for path in sorted(base.rglob("*.py")):
        rel = path.relative_to(base)
        posix = "/" + rel.as_posix()
        if any(part in posix for part in _SKIP_PARTS) or rel.parts[0] == "tests":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError, OSError):
            continue
        yield rel, tree


def _write_operations(rel: Path, tree: _ScanTree):
    service = _service_of(rel)
    for sql in _sql_literals(tree):
        for match in _WRITE.finditer(sql):
            key = f"{_matched_table(match).lower()}::{service}"
            yield key, match.group().split()[0].upper()


def _write_keys(rel: Path, tree: _ScanTree):
    for key, _ in _write_operations(rel, tree):
        yield key


OperationCounts = dict[str, dict[str, dict[str, int]]]


def write_sites(root: Path | None = None) -> dict[str, list[str]]:
    return _write_inventory(root)[0]


def _write_inventory(
    root: Path | None = None, *, sources=None
) -> tuple[dict[str, list[str]], OperationCounts]:
    """{"<جدول>::<خدمة>": [ملفّات]} لكلّ كتابةٍ **مقيسة** — مأذونةً كانت أو لا.

    **المسحُ واحدٌ والترشيحُ بعدَه، عمداً.** كان هذا المسحُ يُسقِط المأذونَ به في
    موضع الالتقاط فلا يبقى منه أثر، بينما هو نفسُه الدليلُ الذي يرفع حافّةً مُعلَنةً
    من `declared` إلى `resolved` في جرد المكوّنات. فمَن أراد ذلك الدليلَ كان أمامه
    أن يكتب ماسحاً ثانياً — بنمطِ كتابةٍ ثانٍ وقواعدِ استثناءٍ ثانية — فينحرف الجوابان
    عن سؤالٍ واحد. والانحرافُ هنا صامت: لا شيء يُظهِره حتّى يُقارَن العددان بيدٍ.

    فصار المسحُ يُعيد ما رآه كاملاً، و`survey` مُرشِّحاً فوقه. ولا يقدر أحدُهما أن
    يرى ما لا يراه الآخر.

    **وحدُّه مُعلَن:** حرفيّاتُ SQL في بايثون وحدَها. لا `.sql` ولا ORM ولا استعلامٌ
    مُركَّبٌ في وقت التشغيل — فغيابُ موضعٍ هنا **ليس** نفياً لوجود كاتب.

    **وما يُستبعَد يُرى لا يُبتلَع:** ملفٌّ خلفيّتُه SQLite وحدَها (دليلٌ موجب: مستورِدُ
    SQLite بلا مستورِد PostgreSQL) خارجُ عقد PostgreSQL، فيُسقَط هنا — ويُعاد ما أُسقِط
    منه بالمواضع والدليل في `excluded_write_sites()`. و«مجهول» يبقى داخل النطاق.
    """
    base = ROOT if root is None else root
    counts: OperationCounts = {}
    found: dict[str, set[str]] = {}
    for rel, tree in _python_sources(base) if sources is None else sources:
        # PostgreSQL ownership contract: only positive SQLite-only evidence excludes a file.
        # Unknown is deliberately in-scope; absence of a driver import is not an exemption.
        if _db_backend(tree) == "sqlite":
            continue
        for key, operation in _write_operations(rel, tree):
            path = rel.as_posix()
            found.setdefault(key, set()).add(path)
            table = key.split("::", 1)[0]
            bucket = counts.setdefault(table, {}).setdefault(path, {})
            bucket[operation] = bucket.get(operation, 0) + 1
    return {key: sorted(files) for key, files in sorted(found.items())}, counts


def excluded_write_sites(
    root: Path | None = None, contract: dict[str, Any] | None = None, *, sources=None
) -> dict[str, dict[str, Any]]:
    """ما أسقطه `write_sites()` لأنّ خلفيّتَه SQLite وحدَها — بالمواضع والدليل، لا بالعدد.

    استبعادٌ صامت يجعل انخفاضَ الأساس يُقرأ إصلاحاً وهو تغييرُ نطاق (72 → 71 عند
    #1055). فكلُّ مفتاحٍ أُسقِط يُعاد هنا مع الملفّات ومستورِدات SQLite التي كانت
    الدليلَ، وحالةِ العقد (أَكان الإسقاطُ سيغيّر الراتشِت أم لا). القاعدةُ قاعدةُ
    `_db_backend` نفسُها؛ لا مرشّحَ ثانٍ.
    """
    base = ROOT if root is None else root
    contract = load_contract() if contract is None else contract
    out: dict[str, dict[str, Any]] = {}
    for rel, tree in _python_sources(base) if sources is None else sources:
        if _db_backend(tree) != "sqlite":
            continue
        roots = _import_roots(tree)
        for key in _write_keys(rel, tree):
            table, service = key.split("::", 1)
            entry = out.setdefault(
                key,
                {
                    "files": set(),
                    "reason": "sqlite_only_backend",
                    "evidence": {
                        "driver_imports": sorted(roots & _SQLITE_IMPORT_ROOTS),
                        "postgres_driver_imports": sorted(roots & _POSTGRES_IMPORT_ROOTS),
                    },
                    "contract_state": (
                        "outside_contract"
                        if not isinstance(contract.get(table), dict)
                        else "authorised"
                        if _write_allowed(table, service, contract)
                        else "not_authorised"
                    ),
                },
            )
            entry["files"].add(rel.as_posix())
    return {key: {**entry, "files": sorted(entry["files"])} for key, entry in sorted(out.items())}


def survey(*, contract=None, sites=None) -> dict[str, list[str]]:
    """{"<جدول>::<خدمة>": [ملفّات]} لكلّ كتابةٍ لم يأذن بها العقد."""
    contract = load_contract() if contract is None else contract
    sites = write_sites() if sites is None else sites
    return {
        key: files
        for key, files in sites.items()
        if not _write_allowed(key.split("::", 1)[0], key.split("::", 1)[1], contract)
    }


def _head_sha() -> str:
    """رأسُ الشجرة الذي قِيس عليه الأساس — أو ``unknown`` إن تعذّر (لا رمي، ولا اختلاق).

    قيمةٌ مختلقةٌ كانت ستُنتِج ختماً يبدو صادقاً ولا يُحيل إلى شيء؛ و``unknown``
    تُبقي الفجوةَ مرئيّةً لـ``claim_base_guard`` بدل أن تُخفيها.

    و``measured_on`` **إشارةُ إسناد** لا سلطةَ طزاجة: يقول أين قِيس الأساس، لا أنّ
    القياسَ ما زال صالحاً — السلطةُ للماسح حين يُعاد تشغيله.
    """
    import subprocess

    try:
        proc = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    sha = (proc.stdout or "").strip()
    return sha if proc.returncode == 0 and len(sha) == 40 else "unknown"


def _baseline() -> dict[str, list[str]]:
    if not BASELINE.is_file():
        return {}
    return json.loads(BASELINE.read_text(encoding="utf-8")).get("violations", {})


def legacy_scope_findings(
    contract: dict[str, Any] | None = None,
    sites: dict[str, list[str]] | None = None,
    *,
    counts: OperationCounts | None = None,
) -> list[str]:
    """Check observed transition debt without adding a writer permission or waiver.

    The same write_sites scanner supplies the evidence. Exact file membership
    catches growth within an already-baselined table/service pair as well as a
    retired path left in the transition description. Runtime ownership remains
    unresolved until the owner cutover and database acceptance are completed.
    """
    contract = load_contract() if contract is None else contract
    if counts is None or sites is None:
        scanned, measured_counts = _write_inventory()
        sites = scanned if sites is None else sites
        counts = measured_counts if counts is None else counts
    problems = []
    for table, meta in sorted(contract.items()):
        if not isinstance(meta, dict) or "legacy_write_scope" not in meta:
            continue
        prefix = f"legacy_write_scope: {table}:"
        scope = meta["legacy_write_scope"]
        if not isinstance(scope, dict):
            problems.append(f"{prefix} expected a non-authorizing observation object")
            continue
        if (
            scope.get("status") != "pending_owner_cutover"
            or scope.get("authorizes_writes") is not False
        ):
            problems.append(
                f"{prefix} observation must remain pending and must not authorize writes"
            )
        if meta.get("writers") != [meta.get("owner")] or meta.get("mirror") is not None:
            problems.append(
                f"{prefix} observation cannot broaden writers or grant a mirror exception"
            )
        if scope.get("evidence_scope") != "python_sql_literals":
            problems.append(f"{prefix} evidence scope must match the scanner")
        for field in ("finding_ids", "closure_criteria"):
            values = scope.get(field)
            if (
                not isinstance(values, list)
                or not values
                or not all(isinstance(value, str) and value.strip() for value in values)
            ):
                problems.append(f"{prefix} missing or invalid {field}")
        declared = scope.get("observed_writer_sites")
        if (
            not isinstance(declared, dict)
            or not declared
            or not all(
                isinstance(writer, str)
                and writer
                and isinstance(files, list)
                and files
                and all(isinstance(path, str) and path for path in files)
                and len(files) == len(set(files))
                for writer, files in declared.items()
            )
        ):
            problems.append(f"{prefix} invalid observed_writer_sites")
            continue
        expected_counts = scope.get("observed_operations")
        actual_counts = counts.get(table, {})
        if not (
            isinstance(expected_counts, dict)
            and expected_counts
            and all(
                isinstance(ops, dict)
                and ops
                and all(type(n) is int and n > 0 for n in ops.values())
                for ops in expected_counts.values()
            )
        ):
            problems.append(f"{prefix} invalid observed_operations")
        elif expected_counts != actual_counts:
            problems.append(f"{prefix} SQL operation counts changed: {actual_counts}")
        observed = {
            key.split("::", 1)[1]: files
            for key, files in sites.items()
            if key.split("::", 1)[0] == table
        }
        for writer in sorted(set(declared) | set(observed)):
            expected, actual = set(declared.get(writer, [])), set(observed.get(writer, []))
            if actual - expected:
                problems.append(f"{prefix} new sites for {writer}: {sorted(actual - expected)}")
            if expected - actual:
                problems.append(f"{prefix} stale sites for {writer}: {sorted(expected - actual)}")
    return problems


def findings() -> list[str]:
    contract = load_contract()
    sites, counts, excluded, raw_reads = _scan_snapshot(ROOT, contract)
    current, base = survey(contract=contract, sites=sites), _baseline()
    out: list[str] = []
    for key in sorted(set(current) - set(base)):
        files = " · ".join(current[key])
        out.append(f"مخالفةٌ جديدة: {key} ⇒ {files}")
    # الراتشِت ينزل: مدخلٌ بائتٌ يُقرَأ ديناً قائماً وقد سُدِّد.
    for key in sorted(set(base) - set(current)):
        out.append(f"مدخلٌ بائتٌ في الأساس لم يعد منحرفاً — احذفه: {key}")
    out.extend(
        triage_drift(
            rows=triage_rows(contract=contract, sites=sites, violations=base),
            excluded=excluded,
        )
    )
    out.extend(read_findings(read_survey(contract=contract, sites=sites, scan=raw_reads)))
    out.extend(legacy_scope_findings(contract=contract, sites=sites, counts=counts))
    return out


# ── الفرز: أبعادٌ مقيسة وصنفٌ مشتقّ — لكلّ مخالفةٍ في الأساس ─────────────────────

TRIAGE_CATEGORIES = (
    "owner-name-not-in-tree",  # العقدُ يسمّي مالكاً لا مجلّدَ له ولا هويّةَ compose تربطه
    "tooling-writer",  # الكاتبُ سكربتٌ لا خدمة
    "dual-writer",  # رُصد المالكُ بين الكُتّاب ومعه كاتبٌ آخر
    "owner-never-writes",  # لم يُرصد للمالك موضعُ كتابةٍ في نطاق الماسح
)

# لقطةُ نشر Railway من المراجعة الخارجيّة 2026-09-20
# (docs/evidence/railway_audit_review_20260920.md) — **مؤرَّخةٌ لا حيّة**: وجودُ الخدمة
# فيها ليس إذناً بتحويل الكتابة إليها وقتَ الانتقال. تُحمَل في كلّ صفٍّ كائنَ
# `deployment_evidence` مؤرَّخاً، و`cutover_ready` فيه `false` دائماً: الجاهزيّةُ تُقاس
# حيّةً وقتَ الانتقال (D9) لا تُشتقّ من لقطة.
_DEPLOYMENT_EVIDENCE_OBSERVED_ON = "2026-09-20"
_DEPLOYMENT_EVIDENCE_SOURCE = "docs/evidence/railway_audit_review_20260920.md"
_DEPLOYED_RAILWAY_20260920 = frozenset(
    {
        "sahool-platform",
        "auth",
        "tts-service",
        "guardrails-engine",
        "notification",
        "field-management-service",
        "raster-service",
        "vegetation-analysis-service",
    }
)


def owner_dir_in_tree(owner: str | None, root: Path | None = None) -> bool:
    """مجلّدُ المالك تحت ``services/`` — بهويّة compose (`_DIRECTORY_IDENTITY`) لا بالاسم الحرفيّ وحده."""
    base = ROOT if root is None else root
    directories = [d for d, identity in _DIRECTORY_IDENTITY.items() if identity == owner] or [
        str(owner)
    ]
    return any((base / "services" / d).is_dir() for d in directories)


def writer_kind(files: list[str]) -> str:
    first = files[0] if files else ""
    if first.startswith("scripts/e2e/"):
        return "e2e-script"
    if first.startswith("scripts/"):
        return "ops-script"
    if first.startswith("agents/"):
        return "agent"
    if "/routers/" in first:
        return "service-router"
    if "worker" in first:
        return "worker"
    return "service-module"


def derive_category(*, owner_dir_in_tree: bool, writer: str, owner_writes_table: bool) -> str:
    """القاعدةُ الوحيدة التي تُنتِج الصنف — دالّةٌ على أبعادٍ مقيسة، لا اختيار.

    **والصنفُ لا يحمل عددَ الكُتّاب**: `owner-never-writes` يقول إنّ المالكَ لم يُرصد،
    لا إنّ الكاتبَ المخالف وحيد. عددُ الكُتّاب بُعدٌ مستقلّ (`measured_writer_count` ·
    `multiple_non_owner_writers`) — كان الوصفُ يخلطهما فقال «الكاتبُ الوحيد» عن
    `weather_signals` وله كاتبان مرصودان (كشفه المالك بالقراءة، 2026-09-21).
    """
    if not owner_dir_in_tree:
        return "owner-name-not-in-tree"
    if writer == "scripts":
        return "tooling-writer"
    if owner_writes_table:
        return "dual-writer"
    return "owner-never-writes"


def remedy(category: str, non_owner_writer_count: int) -> tuple[str, str]:
    """(العلاجُ المقترَح، صاحبُ القرار) — نصٌّ مشتقٌّ من الصنف وعدد الكُتّاب، لا من صفٍّ بعينه.

    «لم يُرصد» لا «لا يكتب»: نطاقُ الماسح حرفيّاتُ SQL في بايثون وحدَها، فغيابُ الموضع
    ليس نفياً. ولا يُوصَف كاتبٌ بأنّه الوحيد إلّا حين يكون عددُ الكُتّاب غيرِ المالك واحداً.
    """
    scope = "لم يُرصد للمالك المُعلَن موضعُ كتابةٍ في نطاق الماسح (حرفيّاتُ SQL في بايثون؛ غيابُ الموضع ليس نفياً)"
    if category == "owner-never-writes":
        if non_owner_writer_count > 1:
            # صاحبُ القرار المالكُ — لكنّ قرارَه مشروطٌ بمراجعةٍ هندسيّة تسبقه، وهذا في النصّ
            # لا في قيمةٍ ثالثة: مفرداتُ `decision_owner` اثنتان كي لا يتشعّب الحقلُ بلا سقف.
            return (
                f"{scope}، ورُصد {non_owner_writer_count} كُتّابٍ غيرِ المالك لهذا الجدول — لا يجوز "
                "وصفُ أيٍّ منهم بالكاتب الوحيد. تعدّدُ كتابةٍ يحتاج مراجعةً هندسيّةً (من يكتب ماذا "
                "ومتى، وهل يتنافسان) قبل أيّ قرارِ ملكيّة. الخياران بعدها: استخراجٌ إلى المالك بواجهةٍ "
                "يملكها (نمطُ البند ٣، إن كان منشوراً)، أو إعادةُ إعلانٍ يرفضها "
                "`ownership_extraction_alignment_guard` ما دام المالكُ هدفَ استخراجٍ حيّ.",
                "owner",
            )
        return (
            f"{scope}، والكاتبُ المرصودُ الوحيدُ هو المخالف. الخياران: (أ) استخراجُ الكتابة إلى "
            "المالك بواجهةٍ يملكها ثمّ استدعاؤها (نمطُ البند ٣) — ممكنٌ فقط إن كان المالكُ منشوراً "
            "وقتَ الانتقال لا في لقطةٍ قديمة؛ (ب) إعادةُ إعلان الكاتب مالكاً/كاتباً إن لم يعد الاستخراجُ "
            "مقصوداً — يرفضه `ownership_extraction_alignment_guard` ما دام المالكُ هدفَ استخراجٍ حيّ، "
            "فهو قرارُ مالكٍ لا سطر.",
            "owner",
        )
    if category == "dual-writer":
        return (
            f"رُصد المالكُ بين الكُتّاب ومعه {non_owner_writer_count} كاتبٌ غيرُه — تعارضُ كتابةٍ "
            "حقيقيّ. العلاج: توجيهُ كتابة غيرِ المالك عبر واجهةٍ يملكها المالك (نمطُ البند ٣) أو "
            "جسرٌ انتقاليٌّ موثَّق (`mirror` + `status: interim-bridge`) بسقفٍ نازل. وتشغيلُ الكاتب بدور "
            "مالك الجدول في PostgreSQL ليس حلّاً: ملكيّةُ الخدمة في العقد غيرُ ملكيّة الجدول وصلاحيّاتِ "
            "الدور وسياساتِ RLS.",
            "engineering",
        )
    if category == "tooling-writer":
        return (
            "الكاتبُ سكربتُ تشغيلٍ/e2e لا خدمة. العلاج: نقلُه تحت أدوات المالك أو إعلانُه جسراً "
            "موثَّقاً بسقف. ونقلُ الملفّ وحدَه لا يُثبِت انتقالَ سلطة الكتابة ولا صحّةَ المعاملة — "
            "تُختبَر الصلاحيّاتُ الفعليّة وعزلُ المستأجرين.",
            "engineering",
        )
    return (
        "العقدُ يسمّي مالكاً لا مجلّدَ له ولا هويّةَ compose تربطه. العلاج: تصحيحُ الاسم في العقد "
        "أو إضافةُ الربط في `_DIRECTORY_IDENTITY` بدليلٍ من compose.",
        "owner",
    )


def triage_rows(
    contract: dict[str, Any] | None = None,
    sites: dict[str, list[str]] | None = None,
    violations: dict[str, list[str]] | None = None,
    root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """صفوفُ الفرز من المحرّك نفسِه: العقد + `write_sites()` + الأساس. حتميّةٌ من الشجرة."""
    contract = load_contract() if contract is None else contract
    sites = write_sites(root) if sites is None else sites
    violations = _baseline() if violations is None else violations
    writers_of: dict[str, set[str]] = {}
    for key in sites:
        table, service = key.split("::", 1)
        writers_of.setdefault(table, set()).add(service)
    rows: dict[str, dict[str, Any]] = {}
    for key, files in sorted(violations.items()):
        table, writer = key.split("::", 1)
        meta = contract.get(table) if isinstance(contract.get(table), dict) else {}
        owner = meta.get("owner")
        writers = sorted(writers_of.get(table, set()))
        non_owner = [w for w in writers if w != owner]
        in_tree = owner_dir_in_tree(owner, root)
        owner_writes = owner in writers
        category = derive_category(
            owner_dir_in_tree=in_tree, writer=writer, owner_writes_table=owner_writes
        )
        text, decision = remedy(category, len(non_owner))
        rows[key] = {
            "table": table,
            "writer": writer,
            "files": files,
            "declared_owner": owner,
            "declared_writers": meta.get("writers"),
            "owner_dir_in_tree": in_tree,
            "measured_writers_of_table": writers,
            "measured_writer_count": len(writers),
            "non_owner_writers": non_owner,
            "multiple_non_owner_writers": len(non_owner) > 1,
            "owner_writes_table": owner_writes,
            "writer_kind": writer_kind(files),
            "category": category,
            "remedy": text,
            "decision_owner": decision,
            "status": "triaged",
            "deployment_evidence": {
                "observed_on": _DEPLOYMENT_EVIDENCE_OBSERVED_ON,
                "source": _DEPLOYMENT_EVIDENCE_SOURCE,
                "owner_deployed": owner in _DEPLOYED_RAILWAY_20260920,
                "writer_deployed": writer in _DEPLOYED_RAILWAY_20260920,
                "cutover_ready": False,
                "freshness": "historical_snapshot",
            },
        }
        if "legacy_write_scope" in meta:
            # Observation is surfaced alongside measured writers; it never enters
            # _write_allowed and never turns a triaged violation into a resolution.
            rows[key]["legacy_write_scope"] = meta["legacy_write_scope"]
    return rows


def triage_document(
    rows: dict[str, dict[str, Any]], excluded: dict[str, dict[str, Any]] | None = None
) -> dict[str, Any]:
    by_category: dict[str, int] = {}
    for row in rows.values():
        by_category[row["category"]] = by_category.get(row["category"], 0) + 1
    excluded = excluded_write_sites() if excluded is None else excluded
    return {
        "$comment": (
            "فرزُ مخالفات ملكيّة الكتابة: كلُّ صفٍّ مقيسٌ بمحرّك db_writer_ownership_guard نفسِه "
            "(write_sites + العقد + الأساس)، والصنفُ مشتقٌّ بقاعدةٍ صريحة (derive_category في الحارس) "
            "لا مختار، وعددُ الكُتّاب بُعدٌ مستقلٌّ عن الصنف. المصنوعةُ تصنّف ولا تحكم ولا تحلّ: "
            "status=triaged لكلّ صفّ. تُولَّد مع الأساس بـ--generate ويُقاس بياتُها صفّاً صفّاً في --check. "
            "'owner_writes_table: false' تعني «لم يُرصد موضع» بحدّ الماسح (حرفيّاتُ SQL في بايثون؛ "
            "ملفّاتُ SQLite-only خارج النطاق وتُرى في excluded_write_sites) لا «لا يكتب». "
            "'deployment_evidence' لقطةٌ مؤرَّخة من مراجعةٍ خارجيّة لا حالةٌ حيّة، وcutover_ready فيها false دائماً."
        ),
        "baseline": BASELINE.relative_to(ROOT).as_posix(),
        "measured_on": _head_sha(),
        "category_vocabulary": list(TRIAGE_CATEGORIES),
        "counts": {
            "total": len(rows),
            "by_category": by_category,
            "multiple_non_owner_writers": sum(
                1 for r in rows.values() if r["multiple_non_owner_writers"]
            ),
            "excluded_write_sites": len(excluded),
            "excluded_by_contract_state": {
                state: sum(1 for e in excluded.values() if e["contract_state"] == state)
                for state in ("not_authorised", "authorised", "outside_contract")
            },
        },
        "rows": rows,
        "excluded_write_sites": excluded,
    }


def _stored_triage() -> dict[str, Any] | None:
    if not TRIAGE.is_file():
        return None
    return json.loads(TRIAGE.read_text(encoding="utf-8"))


def triage_drift(*, rows=None, excluded=None) -> list[str]:
    """الفرزُ المخزَّن يجب أن يساوي ما يُشتقّ من الشجرة الآن — صفّاً صفّاً، لا عدداً.

    والمستبعَدُ جزءٌ من القياس: استبعادٌ يظهر أو يزول أو يغيّر دليلَه بلا إعادة توليد
    انحرافٌ مثلُ صفٍّ بائت.
    """
    stored = _stored_triage()
    if stored is None:
        return [f"مصنوعةُ الفرز غائبة: {TRIAGE.relative_to(ROOT)} — أعِد --generate"]
    stored_rows = stored.get("rows") or {}
    current = triage_rows() if rows is None else rows
    out: list[str] = []
    for key in sorted(set(current) - set(stored_rows)):
        out.append(f"مخالفةٌ بلا فرز: {key} — أعِد --generate")
    for key in sorted(set(stored_rows) - set(current)):
        out.append(f"فرزٌ بائت لمخالفةٍ زالت: {key} — أعِد --generate")
    for key in sorted(set(current) & set(stored_rows)):
        if current[key] != stored_rows[key]:
            changed = sorted(f for f in current[key] if current[key][f] != stored_rows[key].get(f))
            out.append(f"فرزٌ بائت: {key} — تغيّر {', '.join(changed)} — أعِد --generate")
    stored_excluded = stored.get("excluded_write_sites") or {}
    current_excluded = excluded_write_sites() if excluded is None else excluded
    for key in sorted(set(current_excluded) ^ set(stored_excluded)):
        out.append(f"استبعادٌ لا يطابق الشجرة: {key} — أعِد --generate")
    for key in sorted(set(current_excluded) & set(stored_excluded)):
        if current_excluded[key] != stored_excluded[key]:
            out.append(f"استبعادٌ بائت (تغيّر الدليل أو المواضع): {key} — أعِد --generate")
    return out


def generate_triage(*, rows=None, excluded=None) -> None:
    rows = triage_rows() if rows is None else rows
    excluded = excluded_write_sites() if excluded is None else excluded
    TRIAGE.write_text(
        json.dumps(
            with_carried_stamp(TRIAGE, triage_document(rows, excluded)),
            ensure_ascii=False,
            indent=1,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        f"كُتِب {TRIAGE.relative_to(ROOT)} — {len(rows)} صفّاً مفروزاً · {len(excluded)} موضعاً مستبعَداً"
    )


# ── جهةُ القراءة: `readers` المُعلَنون مقابل القراءة المقيسة ────────────────────────
#
# العقدُ يعلن لكلّ جدولٍ مالكاً وكُتّاباً **وقُرّاءً**، وكان الحارسُ يقيس الكتابةَ وحدها —
# فبقي حقلُ ``readers`` وثيقةَ نيّة. وشقُّ M-03 الأوّل قراءةٌ لا كتابة: ``actuator_command_outbox``
# يُكتَب و**لا قارئ له** في كامل الشجرة، و``sahool-platform`` مُعلَنٌ قارئَه وهو كاتبُه.
# ذلك كشفه فحصٌ يدويّ لأنّ قياسَ القراءة لم يكن موجوداً. فصار يُقاس هنا ثلاثُ مجموعات،
# كلٌّ منها راتشِتٌ يفشل في الاتّجاهين، مخزّنةً تحت ``reads`` في الأساس نفسِه:
#
# - ``undeclared``: خدمةٌ تقرأ جدولاً وليست مالكَه ولا من كُتّابه ولا قُرّائه ولا ``mirror``ـه،
#   والجدولُ لا يعلن ``readers: ["*"]``.
# - ``declared_reader_unobserved``: قارئٌ مُعلَنٌ لم يُرصَد له موضعُ قراءة.
# - ``written_never_read``: جدولٌ في العقد له موضعُ كتابةٍ مرصود وصفرُ موضعِ قراءةٍ من أيّ خدمة.
# - ``read_never_written`` (W4-07): عكسُه — جدولٌ يُقرأ وصفرُ موضعِ كتابةٍ مرصودٍ له. كان يمرّ من
#   كلّ فحص: لا كتابةَ تُخالَف، وقراءةُ المالك مأذونة، و``written_never_read`` يشترط كاتباً.
#   ``crop_root_policies`` شاهدُه: يُقرأ في ``canonical_root_zone_profile.py`` ولا كاتبَ له إلّا اختبار،
#   فكلُّ طلبٍ يعود ``validated_crop_root_policy_missing``.
# - ``unreferenced`` (W4-07): جدولٌ في العقد بلا قراءةٍ مرصودة ولا كتابة — سقفٌ بالهويّة لا بالعدد،
#   ينزل ولا يصعد.
# - ``declared_writer_unobserved`` (W4-07، **مُبلَّغٌ لا حاجب**): كاتبٌ مُعلَنٌ لجدولٍ يُقرأ ولا موضعَ
#   كتابةٍ مرصودٌ له. يُخزَّن ويُطبَع عدُّه ليُرى اتّجاهه؛ يصير حاجباً بندأً مستقلّاً حين يصغر بالمواءمة.
#
# **وحدُّ العمى مقيسٌ لا مذكور:** موضعُ SQL يُركَّب اسمُ جدوله وقتَ التشغيل
# (``f"… FROM {table}"`` · ``"… FROM %s"`` · ``.format``) لا يُرى جدولُه ساكناً، فيُعدّ في
# ``dynamic_table_sql_sites`` بالملفّ والعدد — ويتغيّر فيفشل الفحصُ كي لا يتّسع العمى صامتاً.
# والعدُّ يشمل ``INSERT INTO {table}`` و``UPDATE {table}``: هو عمى ماسح الكتابة أيضاً.
# واسمُ جدولٍ يُمرَّر قيمةً (``table="iot_command_dispatch"``) إلى مُساعدٍ يبني SQL يُرفَق بصفّ
# ``written_never_read`` في ``table_name_value_sites`` — فـ«صفرُ قارئ» هناك «لم يُرصَد» لا «لا قارئ».
# ولا ORM في الشجرة (صفرُ ``__tablename__``)، ولا تُقرأ ``.sql`` ولا دوالُّ PL/pgSQL والمشغِّلات.
#
# **والقراءةُ يُعرِّفها النحوُ لا الكلمة** كما الكتابة: ``FROM``/``JOIN`` يليها اسمٌ ليس استدعاءَ
# دالّة (``FROM unnest(``)، في نصٍّ فيه رأسُ عبارة SQL (``SELECT`` أو كتابةٌ يعرفها ``_WRITE``)،
# وليس ``DELETE FROM`` (كتابة) ولا ``IS DISTINCT FROM`` (مقارنة). ويُقصَر على جداول العقد: لا
# قرّاءَ مُعلَنين لجدولٍ خارجه يُقارَن بهم — فلا تُسجَّل ``the`` من «rows from the ledger».
# و**نصُّ f-string يُقرأ كاملاً** بثقبٍ مكانَ كلّ قيمةٍ مُدرَجة: ``f"SELECT {cols} FROM t"``
# تنقسم في شجرة البناء أجزاءً، فقراءةُ الأجزاء وحدَها تفصل ``FROM t`` عن رأس عبارته.
_READ = re.compile(
    r"""\b(?:FROM|JOIN)\s+(?:ONLY\s+)?(?:(?:public|core)\.)?"?(?P<read>[a-z_][a-z0-9_]*)"?
        (?![a-z0-9_.(]|\s*\()""",
    re.IGNORECASE | re.VERBOSE,
)
_NOT_A_READ_BEFORE = re.compile(r"\b(?:DELETE|DISTINCT)\s+$", re.IGNORECASE)
_SELECT_HEAD = re.compile(r"\bSELECT\b", re.IGNORECASE)
# حسّاسٌ لحالة الأحرف عمداً: «failed to read from {path}» رسالةُ سجلّ لا SQL.
_DYNAMIC_TABLE = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE)\s+(?:ONLY\s+)?(?:\{[^{}]*\}|%s\b|%\(\w+\)s)"
)
_DYNAMIC_HEAD = re.compile(r"\b(?:SELECT|INSERT|UPDATE|DELETE)\b")
_HOLE = "{…}"
# حيث يُعدّ تمريرُ اسم الجدول قيمةً قرينةَ قراءةٍ ديناميكيّة — شيفرةُ الخدمات لا أدواتُ الحراسة.
_RUNTIME_ROOTS = ("services", "shared", "agents", "bots")


def _sql_texts(tree: _ScanTree):
    """كلُّ نصٍّ ≥ ``_MIN_SQL_LEN``: الحرفيّاتُ كما هي، وكلُّ f-string نصّاً واحداً بثقوب."""
    inside: set[int] = set()
    for node in _evidence_nodes(tree):
        if isinstance(node, ast.JoinedStr):
            inside.update(id(part) for value in node.values for part in ast.walk(value))
    for node in _evidence_nodes(tree):
        if id(node) in inside:
            continue
        if isinstance(node, ast.JoinedStr):
            text = "".join(
                v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else _HOLE
                for v in node.values
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        else:
            continue
        if len(text) >= _MIN_SQL_LEN:
            yield text


def _read_tables(sql: str):
    """أسماءُ الجداول المقروءة في نصٍّ واحد — بشرط رأسِ العبارة وبلا ``DELETE FROM``."""
    if not (_SELECT_HEAD.search(sql) or _WRITE.search(sql)):
        return
    for match in _READ.finditer(sql):
        if _NOT_A_READ_BEFORE.search(sql, max(0, match.start() - 16), match.start()):
            continue
        yield match.group("read").lower()


def _identity(name: str) -> str:
    """الاسمُ المُعلَن بهويّة compose — العقدُ يسمّي بعضَ القرّاء باسم المجلّد (``odoo-bridge``)."""
    return _DIRECTORY_IDENTITY.get(name, name)


def read_scan(
    root: Path | None = None, contract: dict[str, Any] | None = None, *, sources=None
) -> tuple[dict[str, list[str]], dict[str, int], dict[str, list[str]]]:
    """(قراءاتٌ ``{"<جدول>::<خدمة>": [ملفّات]}``، مواضعُ SQL بجدولٍ ديناميكيّ ``{ملفّ: عدد}``،
    ملفّاتُ الخدمات التي تحمل اسمَ جدولٍ قيمةً ``{جدول: [ملفّات]}``) — مسحٌ واحد.

    نطاقُه نطاقُ ``write_sites()`` بعينه (``_python_sources`` + استبعادُ SQLite-only)، فلا يرى
    أحدُهما ملفّاً لا يراه الآخر.
    """
    base = ROOT if root is None else root
    contract = load_contract() if contract is None else contract
    reads: dict[str, set[str]] = {}
    dynamic: dict[str, int] = {}
    named: dict[str, set[str]] = {}
    for rel, tree in _python_sources(base) if sources is None else sources:
        if _db_backend(tree) == "sqlite":
            continue
        service, path = _service_of(rel), rel.as_posix()
        for text in _sql_texts(tree):
            if _DYNAMIC_HEAD.search(text):
                hits = len(_DYNAMIC_TABLE.findall(text))
                if hits:
                    dynamic[path] = dynamic.get(path, 0) + hits
            for table in _read_tables(text):
                if isinstance(contract.get(table), dict):
                    reads.setdefault(f"{table}::{service}", set()).add(path)
        if rel.parts[0] in _RUNTIME_ROOTS:
            for node in _evidence_nodes(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if isinstance(contract.get(node.value), dict):
                        named.setdefault(node.value, set()).add(path)
    return (
        {key: sorted(files) for key, files in sorted(reads.items())},
        dict(sorted(dynamic.items())),
        {table: sorted(files) for table, files in sorted(named.items())},
    )


def _read_allowed(table: str, service: str, contract: dict[str, Any]) -> bool:
    meta = contract.get(table)
    if not isinstance(meta, dict):
        return True  # جدولٌ خارج العقد — لا قرّاءَ مُعلَنين يُقارَن بهم
    declared = {meta.get("owner"), meta.get("mirror")}
    declared.update(meta.get("writers") or [])
    declared.update(meta.get("readers") or [])
    return "*" in declared or service in {_identity(str(n)) for n in declared if n}


def _scan_snapshot(root: Path, contract: dict[str, Any]):
    """One invocation-local, streaming source pass for all ownership evidence.

    Run the existing scanners on each parsed source. Every path occurs once;
    merge only their measured facts, with the same sorted first-site evidence
    for SQLite exclusions. No cache survives this call and no AST is retained.
    """
    sites: dict[str, list[str]] = {}
    counts: OperationCounts = {}
    excluded: dict[str, dict[str, Any]] = {}
    reads: dict[str, list[str]] = {}
    dynamic: dict[str, int] = {}
    named: dict[str, list[str]] = {}
    for rel, tree in _python_sources(root):
        evidence = _AstEvidence(tree)
        source = [(rel, evidence)]
        if _db_backend(evidence) == "sqlite":
            for key, entry in excluded_write_sites(root, contract, sources=source).items():
                if key not in excluded:
                    excluded[key] = entry
                else:
                    excluded[key]["files"].extend(entry["files"])
            continue
        file_sites, file_counts = _write_inventory(root, sources=source)
        for key, files in file_sites.items():
            sites.setdefault(key, []).extend(files)
        for table, by_path in file_counts.items():
            counts.setdefault(table, {}).update(by_path)
        file_reads, file_dynamic, file_named = read_scan(root, contract, sources=source)
        for key, files in file_reads.items():
            reads.setdefault(key, []).extend(files)
        dynamic.update(file_dynamic)
        for key, files in file_named.items():
            named.setdefault(key, []).extend(files)
    # Preserve the deterministic order emitted by each standalone scanner.
    return (
        {key: sorted(files) for key, files in sorted(sites.items())},
        counts,
        {
            key: {**entry, "files": sorted(entry["files"])}
            for key, entry in sorted(excluded.items())
        },
        (
            {key: sorted(files) for key, files in sorted(reads.items())},
            dict(sorted(dynamic.items())),
            {key: sorted(files) for key, files in sorted(named.items())},
        ),
    )


def read_survey(
    root: Path | None = None,
    contract: dict[str, Any] | None = None,
    sites: dict[str, list[str]] | None = None,
    *,
    scan=None,
) -> dict[str, Any]:
    """جهةُ القراءة كاملةً: المجموعاتُ الثلاث المحروسة + حدُّ العمى المقيس."""
    contract = load_contract() if contract is None else contract
    sites = write_sites(root) if sites is None else sites
    reads, dynamic, named = read_scan(root, contract) if scan is None else scan
    readers_seen: dict[str, set[str]] = {}
    for key in reads:
        table, service = key.split("::", 1)
        readers_seen.setdefault(table, set()).add(service)
    writers_seen: dict[str, set[str]] = {}
    for key in sites:
        table, service = key.split("::", 1)
        if isinstance(contract.get(table), dict):
            writers_seen.setdefault(table, set()).add(service)
    unobserved = sorted(
        f"{table}::{_identity(str(reader))}"
        for table, meta in contract.items()
        if isinstance(meta, dict)
        for reader in meta.get("readers") or []
        if reader != "*" and _identity(str(reader)) not in readers_seen.get(table, set())
    )
    return {
        "undeclared": {
            key: files
            for key, files in reads.items()
            if not _read_allowed(key.split("::", 1)[0], key.split("::", 1)[1], contract)
        },
        "declared_reader_unobserved": unobserved,
        "written_never_read": {
            table: {
                "measured_writers": sorted(writers),
                "table_name_value_sites": named.get(table, []),
            }
            for table, writers in sorted(writers_seen.items())
            if table not in readers_seen
        },
        "read_never_written": {
            table: {
                "measured_readers": sorted(readers),
                "table_name_value_sites": named.get(table, []),
            }
            for table, readers in sorted(readers_seen.items())
            if table not in writers_seen
        },
        "unreferenced": sorted(
            table
            for table, meta in contract.items()
            if isinstance(meta, dict) and table not in readers_seen and table not in writers_seen
        ),
        "declared_writer_unobserved": sorted(
            f"{table}::{_identity(str(writer))}"
            for table, meta in contract.items()
            if isinstance(meta, dict) and table in readers_seen
            for writer in {meta.get("owner"), *(meta.get("writers") or [])}
            if writer and _identity(str(writer)) not in writers_seen.get(table, set())
        ),
        "dynamic_table_sql_sites": dynamic,
    }


def read_coverage(survey_doc: dict[str, Any], contract: dict[str, Any]) -> str:
    """سطرٌ يقول كم من العقد يراه الماسح — يُطبَع ولا يُخزَّن، فلا يبيت."""
    tables = [t for t, m in contract.items() if isinstance(m, dict)]
    edges = sum(1 for t in tables for r in contract[t].get("readers") or [] if r != "*")
    unseen = len(survey_doc["declared_reader_unobserved"])
    dynamic = survey_doc["dynamic_table_sql_sites"]
    return (
        f"reads: undeclared={len(survey_doc['undeclared'])} "
        f"declared_reader_edges={edges} unobserved={unseen} "
        f"written_never_read={len(survey_doc['written_never_read'])} "
        f"read_never_written={len(survey_doc.get('read_never_written') or {})} "
        f"unreferenced={len(survey_doc.get('unreferenced') or [])}/{len(tables)} "
        f"declared_writer_unobserved={len(survey_doc.get('declared_writer_unobserved') or [])}"
        " (report-only) "
        f"blind_dynamic_sql_sites={sum(dynamic.values())} in {len(dynamic)} files"
    )


def read_findings(current: dict[str, Any] | None = None) -> list[str]:
    """الراتشِتُ على جهة القراءة — كلُّ مجموعةٍ تُقارَن بمفاتيحها في الاتّجاهين، والعمى بقيمه."""
    stored_doc = json.loads(BASELINE.read_text(encoding="utf-8")) if BASELINE.is_file() else {}
    stored = stored_doc.get("reads")
    if not isinstance(stored, dict):
        return ["قياسُ القراءة غائبٌ عن الأساس (`reads`) — أعِد --generate"]
    current = read_survey() if current is None else current
    out: list[str] = []
    labels = {
        "undeclared": ("قراءةٌ جديدةٌ لم يأذن بها العقد", "قراءةٌ في الأساس لم تعد مخالفة — احذفها"),
        "declared_reader_unobserved": (
            "قارئٌ مُعلَنٌ جديدٌ لا موضعَ قراءةٍ له",
            "قارئٌ مُعلَنٌ صار مرصوداً — احذفه من الأساس",
        ),
        "written_never_read": (
            "جدولٌ جديدٌ يُكتَب ولا يُقرأ",
            "جدولٌ في الأساس صار مقروءاً أو لم يعد يُكتَب — احذفه",
        ),
        "read_never_written": (
            "جدولٌ جديدٌ يُقرأ ولا كاتبَ له",
            "جدولٌ في الأساس صار له كاتبٌ أو لم يعد يُقرأ — احذفه",
        ),
        "unreferenced": (
            "جدولٌ جديدٌ في العقد بلا قراءةٍ ولا كتابة",
            "جدولٌ في الأساس صار مُشاراً إليه أو خرج من العقد — احذفه",
        ),
    }
    # ``declared_writer_unobserved`` مُبلَّغٌ لا حاجب (W4-07): يُخزَّن ويُطبَع، ولا يُقارَن هنا.
    for section, (grew, shrank) in labels.items():
        now, then = set(current[section]), set(stored.get(section) or [])
        out.extend(f"{grew}: {key}" for key in sorted(now - then))
        out.extend(f"{shrank}: {key}" for key in sorted(then - now))
    if current["dynamic_table_sql_sites"] != (stored.get("dynamic_table_sql_sites") or {}):
        out.append(
            "حدُّ العمى تغيّر (مواضعُ SQL بجدولٍ ديناميكيّ) — راجِع ثمّ أعِد --generate: "
            f"{current['dynamic_table_sql_sites']}"
        )
    return out


def generate() -> None:
    contract = load_contract()
    sites, _, excluded, raw_reads = _scan_snapshot(ROOT, contract)
    current = survey(contract=contract, sites=sites)
    BASELINE.write_text(
        json.dumps(
            with_carried_stamp(
                document={
                    "$comment": (
                        "كتاباتٌ لم يأذن بها docs/architecture/db_ownership.yml — "
                        "مَعدودةٌ لا محكومٌ عليها. لم يُثبَت أنّ كلّاً منها خطأ؛ بعضُها قد "
                        "يكون العقدُ هو المخطئ فيه. الأساسُ راتشِتٌ ينزل ولا يصعد: "
                        "يُخفَّض بنقل الكتابة إلى مالكها أو بتصحيح العقد بأساسٍ مُعلَن."
                    ),
                    "contract": CONTRACT.relative_to(ROOT).as_posix(),
                    "measured_on": _head_sha(),
                    "violation_count": len(current),
                    "violations": current,
                    "reads": {
                        "$comment": (
                            "جهةُ القراءة: readers المُعلَنون مقابل حرفيّات SQL المقيسة (بايثون، "
                            "f-string نصّاً واحداً). خمسُ مجموعاتٍ راتشِتٌ في الاتّجاهين، مَعدودةٌ لا "
                            "محكومٌ عليها، وdeclared_writer_unobserved مُبلَّغٌ لا حاجب. 'لم يُرصَد' ليس "
                            "'لا يقرأ' ولا 'لا يكتب': dynamic_table_sql_sites يعدّ ما لا يُرى جدولُه "
                            "ساكناً، وtable_name_value_sites قرينةُ قراءةٍ أو كتابةٍ عبر مُساعد."
                        ),
                        **read_survey(contract=contract, sites=sites, scan=raw_reads),
                    },
                },
                path=BASELINE,
            ),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"كُتِب {BASELINE.relative_to(ROOT)} — {len(current)} مخالفة")
    generate_triage(
        rows=triage_rows(contract=contract, sites=sites, violations=current), excluded=excluded
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="الوضعُ الحاجب (افتراضيّ)")
    parser.add_argument("--generate", action="store_true", help="إعادةُ توليد الأساس")
    args = parser.parse_args(argv)

    if args.generate:
        generate()
        return 0

    problems = findings()
    if problems:
        print("db_writer_ownership_guard: FAIL")
        for item in problems:
            print(f"  ✗ {item}")
        print(
            "\nالكتابةُ تنتمي إلى مالك الجدول. إن كان العقدُ هو المخطئ فصحّحه "
            "بأساسٍ مُعلَن، ثمّ:\n  python scripts/ci/db_writer_ownership_guard.py --generate"
        )
        return 1
    print(f"db_writer_ownership_guard_ok baseline={len(_baseline())}")
    # الفحصُ مرّ، فالمخزَّنُ يطابق الشجرةَ مفتاحاً بمفتاح — يُطبَع منه بلا مسحٍ ثانٍ.
    stored = json.loads(BASELINE.read_text(encoding="utf-8"))["reads"]
    print(read_coverage(stored, load_contract()))
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
