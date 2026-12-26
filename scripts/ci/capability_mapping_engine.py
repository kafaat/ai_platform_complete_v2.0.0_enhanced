#!/usr/bin/env python3
"""Build a deterministic repository-to-capability evidence map for SAHOOL.

This scanner is intentionally conservative. It never upgrades maturity, runtime verification,
or production certification. It maps static repository evidence only and emits review queues for
unmapped/ambiguous artifacts.

NOT AUTHORITATIVE. This is the raw scanner-candidate view. Its ``mapped`` reflects specific
implementation-dimension evidence only (backend/routes/db/events/web/mobile/tests) — an honest
LOWER BOUND. The AUTHORITATIVE mapped/unmapped state is the management matrix
(``capability_management_engine.py`` → ``.../management/coverage_dashboard.json``), which also
credits registry-declared on-disk evidence this scanner cannot attribute. Every scanner-mapped
capability is a subset of the management-mapped set; ``governance``/``other_evidence`` buckets are
reported but never promote a capability here (see the honesty invariant at the mapped= computation).
"""

from __future__ import annotations

import argparse
import ast
import bisect
import csv
import hashlib
import io
import json
import multiprocessing
import os
import re
import subprocess
import sys
import tempfile
import tokenize
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor
from functools import cache, lru_cache
from itertools import chain
from pathlib import Path, PurePosixPath
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "docs/capability-registry/generated/capability_registry.json"
OUT = ROOT / "docs/capability-registry/generated/mapping"

TEXT_SUFFIXES = {
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".dart",
    ".sql",
    ".yaml",
    ".yml",
    ".json",
    ".md",
}
SKIP_PARTS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "dist",
    "build",
    "coverage",
    "__pycache__",
    ".pytest_cache",
    ".next",
    # Delivery/package evidence is not repository implementation evidence.
    "_delivery",
    # Agent knowledge base: prose memory, not implementation evidence. It is not in
    # the release bundle and is rewritten every session, so scanning it both injects
    # spurious keyword hits (e.g. "IF" in narrative text) and makes the map churn —
    # line-number shifts flip which equal-score hit wins, drifting CI vs local.
    "sahool-brain",
}

# Meta-governance witnesses: files whose PURPOSE is documenting/adjudicating the capability
# system itself — mutation/test registries, generated governance inventories, and catalogue
# artifacts that quote capability IDs and event tokens by construction. Measured on PR #850:
# one mutation description in the mutation registry re-attributed ~40 event signals between
# two capabilities. A witness must not affect what it witnesses.
#
# Denied by NAME, never by subtree: hand-authored architecture contracts (ownership, boundary,
# schema, wiring), topology inventories and operational runbooks in the same directories are
# legitimate evidence and stay discoverable — a subtree ban traded contamination for
# undercounting (5017 → 4929 scanned files) and was rejected in review.
META_GOVERNANCE_FILES = {
    "docs/architecture/guard_mutation_registry.json",
    "docs/architecture/capability_core_consumption_registry.json",
    "docs/architecture/nats_subject_ownership_contract.json",
    "docs/architecture/source_text_assertion_inventory.json",
    "docs/runbooks/GUARD_CATALOGUE.md",
    "tests_v9/test_live_gap_closure_runbook_contract.py",
    "tests_v9/test_nats_subject_ownership_contract.py",
    # WITNESS-EXCLUDED-IN-ONE-CENSUS-ONLY-01 — **مقيسٌ على #1012:** شاهدُ حارس
    # «لا تقارير فقط» يذكر مسارات المستودع بحكم موضوعه، فحالةٌ تُسمّي ملفَّ إعداد
    # أدخلت كلمةَ نطاق فربطه الماسحُ بـGIS-003 ورفعت عدّةَ شواهدها 38 → 39 —
    # إشارةُ قدرةٍ كاذبة، ثمّ حجبت بوّابةُ الأثر إعلاناً صادقاً حتّى أُضيفت القدرةُ
    # المزعومة إلى السطر. وهو **صنفُ #857 بعينه** (SAT-007 بكلمة «change»).
    # و`capability_linker` كان يستبعده سلفاً (`META_GOVERNANCE_PREFIXES`) — فالزوجُ
    # كان محروساً نصفَه: جردان لشاهدٍ واحد، أحدُهما يُعفيه والآخر يقرؤه دليلاً.
    "tests_v9/test_no_report_only_change_guard.py",
    # Governance plan and its verifier are not implementation evidence. Scanning
    # their prose and negative fixtures would self-certify DEC/IRR capabilities;
    # the actual domain code remains discoverable through normal source paths.
    # Exact-file scope avoids a broad docs/strategy or scripts/ci subtree ban.
    "config/proof/data_decision_outcome_v1.json",
    "docs/strategy/DATA_DECISION_OUTCOME_PROOF_20261107.md",
    "scripts/ci/data_decision_outcome_proof_gate.py",
    "tests_v9/test_data_decision_outcome_manifest_binding.py",
    "tests_v9/test_data_decision_outcome_proof_gate.py",
    # Read-only Railway backup inventory and negative tests are security/evidence
    # witnesses, not proof of irrigation, database migration or field outcomes.
    "scripts/ci/railway_staging_backup_inventory.py",
    "tests_v9/test_railway_staging_backup_inventory.py",
    # The R1/R2/R3 regression test names capability IDs, domain words and reviewed case
    # paths by construction (positive and negative controls); scanning it would make the
    # witness of the scorer evidence for the capabilities it controls for.
    "tests_v9/test_capability_mapping_dependency_evidence.py",
    # Route catalogue export and its CI wiring are metadata readouts, not a new
    # agricultural capability. Scanning their negative-control fixtures as evidence
    # would self-inflate the mapping without any runtime behavior change.
    "scripts/ci/export_explorer_routes.py",
    "tests_v9/test_explorer_route_export_contract.py",
    ".github/workflows/service-inventory-drift.yml",
}
# Extension point for whole witness classes. Breadth must be argued per entry.
#
# GATE-01 signature trailer (envelopes directory + the two append-only ledgers, i.e. exactly
# `authorizations_dir`, `consumed_ledger_path` and `revocations_path` in the owner_signature
# block of docs/architecture/gate01_policy.json). Measured on #1367, the first owner-signed
# bounded_change: the DSSE envelope is committed AFTER the signed head, and
# gate01_owner_signature_guard refuses any post-signature commit that touches more than those
# trailer paths. Scanning them made `files_scanned` 7107 → 7108, so capability-registry
# demanded a regeneration of this map that the signature guard must refuse: a deadlock in
# which no signed bounded change could ever merge green. The trailer is signature plumbing
# (base64 payloads, decision ids, SHAs), never implementation evidence; the subtree holds
# nothing else by construction (the guard reads every file in it as an envelope).
GATE01_SIGNATURE_TRAILER_FILES = frozenset(
    {
        "docs/architecture/gates/consumed_authorizations.json",
        "docs/architecture/gates/revoked_authorizations.json",
    }
)
META_GOVERNANCE_FILES |= GATE01_SIGNATURE_TRAILER_FILES
META_GOVERNANCE_PREFIXES: tuple[str, ...] = ("docs/architecture/gates/authorizations/",)

# High-signal synonyms. Generic words are deliberately absent.
ALIASES: dict[str, tuple[str, ...]] = {
    "FM-001": ("tenant", "organization", "multi tenancy"),
    "FM-002": ("farm", "farms"),
    "FM-003": ("field boundary", "field geometry", "field workspace"),
    "FM-004": ("crop season", "season lifecycle", "season"),
    "FM-005": ("cultivar", "crop catalog", "variety"),
    "FM-006": ("farm economics", "profitability", "cost ledger"),
    "FM-007": ("inventory", "procurement", "warehouse"),
    "FM-008": ("erp bridge", "odoo bridge", "accounting integration"),
    "GIS-001": ("geometry validation", "topology", "polygon validity"),
    "GIS-002": ("gis layer", "map layer", "vector layer"),
    "GIS-003": ("terrain", "hillshade", "contour", "slope", "dem"),
    "GIS-004": ("zonal statistics", "spatial analysis", "geospatial"),
    "SAT-001": ("sentinel", "stac", "cdse", "satellite scene"),
    "SAT-002": ("true color", "truecolor", "rgb composite"),
    "SAT-003": ("ndvi",),
    "SAT-004": ("ndmi",),
    "SAT-005": ("cloud mask", "scene cloud", "aoi cloud", "scl"),
    "SAT-006": ("historical imagery", "scene timeline", "backfill scene"),
    "SAT-007": ("change detection",),
    "SAT-008": ("stress zone", "crop stress"),
    "SAT-009": ("cloud optimized geotiff", "cog", "tilejson", "raster tile"),
    "WX-001": ("current weather",),
    "WX-002": ("weather forecast", "forecast"),
    "WX-003": ("historical weather", "weather history"),
    "WX-004": ("et0", "reference evapotranspiration"),
    "WX-005": ("vpd", "vapour pressure deficit", "vapor pressure deficit"),
    "WX-006": ("gdd", "growing degree"),
    "WX-007": ("frost risk", "heat risk"),
    "WX-008": ("spray window", "operation window", "harvest window"),
    "WX-009": ("disease risk", "late blight", "downy mildew", "stripe rust"),
    "WX-010": ("canonical weather", "weather provenance", "weather quality"),
    "SOIL-001": ("soil profile",),
    "SOIL-002": ("soil sampling", "sampling plan"),
    "SOIL-003": ("lab result", "laboratory"),
    "SOIL-004": ("soil nutrient", "organic matter", "soil analysis"),
    "SOIL-005": (
        "field capacity",
        "wilting point",
        "soil water holding",
        "total available water",
    ),
    "IRR-001": ("water source", "well registry"),
    "IRR-002": ("water quality", "water sample"),
    "IRR-003": ("field water source", "source binding"),
    "IRR-004": ("water balance", "depletion ledger"),
    "IRR-005": ("irrigation recommendation",),
    "IRR-006": ("irrigation schedule",),
    "IRR-007": ("irrigation execution", "pump command", "valve command"),
    "IRR-008": (
        "irrigation receipt",
        "execution verification",
        "as applied irrigation",
    ),
    "IRR-009": ("water suitability", "sodium adsorption ratio", "sodicity", "salinity"),
    "IRR-010": (
        "leaching requirement",
        "drainage requirement",
        "leaching feasible",
        "leaching fraction",
    ),
    "IRR-011": ("irrigation learning", "irrigation calibration"),
    "PA-001": ("management zone", "productivity zone"),
    "PA-002": ("variable rate", "prescription map"),
    "PA-003": ("yield map",),
    "PA-004": ("as applied",),
    "PA-005": ("machine telemetry", "isoxml"),
    "PA-006": ("equipment calibration", "machine calibration"),
    "OPS-001": ("field task", "task management"),
    "OPS-002": ("work order",),
    "OPS-003": ("scouting",),
    "OPS-004": ("field form",),
    "OPS-005": ("offline sync", "sync queue"),
    "OPS-006": ("farm equipment", "machinery"),
    "OPS-007": ("equipment maintenance", "maintenance record"),
    "OPS-008": (
        "workforce",
        "operator assignment",
        "inspection assignees",
        "inspector roles",
    ),
    "DEC-001": ("decision evidence", "evidence packet"),
    "DEC-002": ("decision candidate", "candidate recommendation"),
    "DEC-003": ("approval workflow", "decision approval"),
    "DEC-004": ("execution request",),
    "DEC-005": ("dispatch authorization",),
    "DEC-006": ("execution receipt",),
    "DEC-007": ("decision outcome", "outcome record"),
    "DEC-008": ("learning attribution", "outcome attribution"),
    "DEC-009": ("model calibration", "evaluation run"),
    "DEC-010": ("model activation", "model rollback", "model promotion"),
    "SEC-001": ("row level security", "rls", "tenant isolation"),
    "SEC-002": ("tenant assertion", "signed tenant"),
    "SEC-003": ("worker identity", "service identity"),
    "SEC-004": ("mfa", "totp", "recovery code"),
    "SEC-005": ("audit log", "audit event"),
    "SEC-006": ("service token", "internal token"),
    "SEC-007": ("system of record", "decision sor"),
    "SEC-008": ("fail closed", "production secret guard"),
    "INT-001": ("openapi", "public sdk"),
    "INT-002": ("nats", "jetstream", "event bus"),
    "INT-003": ("mqtt", "iot sensor"),
    "INT-004": ("john deere", "trimble", "isoxml connector"),
}

ROUTE_RE = re.compile(
    r"@(?:\w+\.)?(?:get|post|put|patch|delete|options|head)\(\s*[rf]?['\"]([^'\"]+)",
    re.I,
)
SUBJECT_RE = re.compile(r"['\"]([a-zA-Z][a-zA-Z0-9_-]*(?:\.[a-zA-Z0-9_*>-]+){1,8})['\"]")
#: `CREATE|ALTER TABLE [IF [NOT] EXISTS] [ONLY] [schema.]name` — والكلمات المفتاحيّة
#: **لا تصلح أسماء جداول**.
#:
#: الصياغة السابقة جعلت `(?:\s+if\s+not\s+exists)?` اختياريّةً قابلة للتراجع: عند
#: `CREATE TABLE IF NOT EXISTS + DROP POLICY…` (تعليقٌ في هجرة) يفشل ما بعدها فيتراجع
#: المُطابِق إلى صفر تكرار **فيلتقط `IF` بوصفه اسم جدول**. وأنتج ذلك ١٢ مدخلاً كاذباً
#: في `capability_mapping.json` — أدلّةُ «قاعدة بيانات» مصدرها تعليقات ونصوص اختبارات،
#: تُرفَع منها `coverage_dimensions` وتنتقل إلى مصفوفة الأدلّة ثمّ إلى مصفوفة الإدارة.
#:
#: والحارس هنا **نظرة أمام** لا ترتيبٌ للبدائل: أيّاً كان مسار التراجع، الاسم الملتقَط
#: لا يجوز أن يكون كلمةً مفتاحيّة — فإن كان، أُعيدت المحاولة باستهلاكها. هذا هو الفرق
#: بين «لم أجد جدولاً» و«التقطتُ كلمةً وسمّيتها جدولاً».
#:
#: **والعطل نفسه عاد بمَعامِلٍ آخر:** بادئة المخطَّط `(?:[\w"]+\.)?` اختياريّة **قابلة
#: للتراجع** أيضاً. فعند `CREATE TABLE public . "<t>" (` يفشل الالتقاط بعد الاقتباس
#: (اسمٌ نائب لا يبدأ بحرف)، فيتراجع المُطابِق ويأخذ **`public`** — أي **المُؤهِّل
#: بوصفه مُؤهَّلاً**. وأنتج ذلك أربعة مداخل كاذبة ورفع `capabilities_multidimensional`
#: من ٤٨ إلى ٤٩: رقمٌ حوكميّ يتحرّك على كذبة.
#:
#: **والعلاج بنيويّ لا حظرَ كلمة:** لا ذكر لـ`public` هنا — فهي **اسم جدولٍ قانونيّ**
#: حين تَرِد غير مؤهَّلة — جدولاً اسمه `public` بلا مخطَّط قبله — وحظرُها بالاسم كان
#: سيُنتِج العمى المقابل: كاشفٌ يرفض حقيقةً ليتجنّب كذبة.
#: المرفوض هو **الموضع** لا الاسم: `\b(?!\s*\.)` يرفض التقاطَ اسمٍ تتبعه نقطة، لأنّ
#: ما قبل النقطة مخطَّطٌ لا جدول. و`\b` ليست زينة: بدونها يتراجع `[\w]*` إلى `publi`
#: فتمرّ النظرة على `c` — **مقيس، وكان أوّل مرشَّح خاطئاً لهذا السبب بالذات**.
#:
#: و`\s*\.\s*` تقبل المسافات حول النقطة: `public . t` قانونيّة، ومُحلِّل PostgreSQL
#: يفصل الرموز بالمسافات كغيرها.
#:
#: **والاقتباس داخل النظرة اللاحقة لا خارجها** — `(?!["]?\s*\.)` لا `(?!\s*\.)`. لأنّ
#: هذا المُصنِّف **يقرأ نثراً وشُذرات غير مكتملة** لا ملفّات SQL وحدها؛ فعند سطرٍ ينتهي
#: عند `ALTER TABLE "public" .` — بلا اسم جدولٍ بعده — تقع النقطة **خلف علامة اقتباس**،
#: فتمرّ النظرة العارية ويُلتقَط `public` مُؤهِّلاً بوصفه مُؤهَّلاً. نفس العطل، في
#: الشُّذرة الناقصة بدل الكاملة.
#:
#: ── عقد المؤقّت والدائم ──────────────────────────────────────────────────────
#:
#: بُعد `database` يقيس **العلاقات الدائمة**. وحتّى هذه الشريحة كان النمط يطلب `TABLE`
#: **مباشرةً** بعد `CREATE`، فيسقط كلّ ما بينهما مُعدِّل — المؤقّت والدائم معاً. فبدا
#: استبعادُ `TEMP` صحيحاً وهو **أثرٌ جانبيّ لا عقد**، وسقط معه `UNLOGGED` **وهو دائم**:
#: صيغةُ الإنشاء بمُعدِّل `UNLOGGED` كانت تُعطي صفر التقاط — مقيس على `68cc8cfb7`.
#: (‏والمثال الحرفيّ في `test_an_unlogged_table_is_a_permanent_relation` لا هنا: نثرٌ
#: على شكل DDL في هذا الملفّ يُقرأ دليلَ «قاعدة بيانات» عن نفسه — وقد وقع ذلك مرّةً
#: بـ`public` فأنتج أربعة مداخل كاذبة. الكاشف مُحقّ؛ النثر هو ما يُعاد صوغه.)
#:
#: فصار الاستبعاد **منصوصاً**: `_NOT_TEMPORARY` نظرةٌ نافية تُبطِل المطابقة عند
#: `TEMP`/`TEMPORARY` (وببادئتَي `GLOBAL`/`LOCAL`)، و`UNLOGGED` وحدها تُقبَل مُعدِّلاً.
#: والفرق عمليّ لا شكليّ: يوم يُضاف مُعدِّلٌ ثالث، يبقى منعُ المؤقّت قائماً بذاته بدل
#: أن يذوب في اتّساع النمط.
#:
#: **ولماذا `UNLOGGED` دائم:** يفقد **بياناته** عند انهيارٍ غير نظيف، لكنّ **تعريفه**
#: في الكتالوج — مالكٌ وقيودٌ وفهارس وهجرةٌ تُنشئه — ويبقى بعد إعادة التشغيل جدولاً
#: فارغاً لا معدوماً. أمّا المؤقّت فيعيش في `pg_temp_N` ويختفي بانتهاء الجلسة.
#:
#: ── حدّ النطاق: ما لا يُدَّعى ────────────────────────────────────────────────
#:
#: هذا ماسحُ **الجداول المحلّيّة الدائمة** المُعلَنة بـ`CREATE TABLE` أو `ALTER TABLE`
#: — لا ماسحُ علاقات PostgreSQL كلّها. فخارج مداه: `CREATE FOREIGN TABLE` · المشاهد
#: المُجسَّدة · `SELECT … INTO` · المتتاليات. وخلوّ بُعد `database` من إحداها **ليس
#: حكماً بغيابها** بل بأنّها ليست من الصنف المسؤول عنه. الحدّ مُثبَّت بـ
#: `test_the_declared_out_of_scope_forms_are_silent`، فتوسيعُه يقتضي تحديث الاثنين معاً.

#: `TEMP`/`TEMPORARY` — وحدها أو ببادئة `GLOBAL`/`LOCAL`. مرفوضة **بالعقد** لا بالمصادفة.
_NOT_TEMPORARY = r"(?!(?:(?:global|local)\s+)?temp(?:orary)?\b)"

TABLE_RE = re.compile(
    r"\b(?:create\s+" + _NOT_TEMPORARY + r"(?:unlogged\s+)?|alter\s+)table\s+"
    r"(?:(?:if\s+(?:not\s+)?exists|only)\s+)*"
    r"(?:[\w\"]+\s*\.\s*)?[\"]?(?!(?:if|not|exists|only)\b)([a-zA-Z_][\w]*)\b(?![\"]?\s*\.)",
    re.I,
)


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


# ── Evidence extraction and weighting (test-impact recall review, 2026-11-09) ─────────
#
# R1 — one normalized term, one weight. A title often repeats an alias in another
# spelling (title "GDD", alias "gdd"). Both normalize to ``gdd`` and both were scored,
# so a single word counted twice and crossed the 8-point threshold on its own
# (services/weather-service/tests/test_missing_temperature_is_not_zero.py: signals
# ``content:GDD`` + ``content:gdd`` = 12). Terms are grouped by ``norm()`` before scoring;
# the merged spellings stay visible as a ``dedup:`` signal so the change is explainable.
#
# R2 — contextual matching for ambiguous words. "inventory" names farm stock (FM-007)
# next to suppliers, reorder levels and agro-inputs; alone it is usually a *software*
# inventory (route/component/diagnostic inventories), which mapped
# scripts/diagnostics/build_main_inventory.py to FM-007. Such a term counts — in the path
# or the content — only when one of its context words occurs in the same file's
# functional text. Default-deny for the ambiguous reading, not a deny-list of technical
# phrases, which could never be complete.
# Workflow-specific phrases are implementation evidence in executable code
# and tests. A schema naming a receipt column does not verify an execution.
WORKFLOW_TERMS: dict[str, tuple[str, ...]] = {
    # Execution receipts must concern actual irrigation, not generic worker jobs.
    "as applied irrigation": (
        "verification status",
        "receipt digest",
        "verified as applied truth",
    ),
    # Fertilizer leaching alone is not a drainage-safety assessment.
    "leaching feasible": ("drainage",),
    "leaching fraction": ("drainage",),
    # Human inspection assignment is distinct from background worker identity.
    "inspection assignees": ("inspector roles", "assigned to"),
    "inspector roles": ("inspection assignees", "assigned to"),
}

CONTEXTUAL_TERMS: dict[str, tuple[str, ...]] = {
    "inventory": (
        "stock",
        "quantity",
        "supplier",
        "fertilizer",
        "fertiliser",
        "pesticide",
        "warehouse",
        "procurement",
        "purchase",
        "reorder",
        "agrochemical",
        "unit cost",
    ),
    # Graph node/edge identity is not GIS-001 field geometry. Require geometric
    # context for the ambiguous topology alias, using the same R2 reading above.
    "topology": (
        "geometry",
        "polygon",
        "multipolygon",
        "postgis",
        "field boundary",
    ),
}


def _has_context(hay: str, context: tuple[str, ...]) -> bool:
    padded = f" {hay} "
    return any(f" {norm(word)} " in padded for word in context)


@cache
def _scoring_terms(cid: str, title: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """``(normalized term, original spellings)`` — each normalized term exactly once."""
    spellings: dict[str, set[str]] = {}
    for term in (*ALIASES.get(cid, ()), *((title,) if title else ())):
        normalized = norm(term)
        if not normalized or len(normalized) < 3:
            continue
        spellings.setdefault(normalized, set()).add(term)
    return tuple((t, tuple(sorted(s))) for t, s in sorted(spellings.items()))


# R2 — functional text. Capability IDs and domain words inside comments and (for test
# files) fixture data / example payloads are not functional evidence:
# tests_v9/test_main_inventory_generator.py was credited SOIL-001 (+20, explicit_id) for
# a fabricated ``"capability_id": "SOIL-001"`` fixture row, and tests_v9/service_module.py
# was credited SEC-004 for comments recalling an MFA import-cache incident. Python is
# read through ``ast``/``tokenize``; comments are dropped, and in test files every string
# literal inside a dict/list/tuple/set display is dropped (fixture rows, payloads,
# parametrize tables). Docstrings stay: they declare what a module or test is *for*
# (measured: dropping them also removed the reviewed-correct SEC-001 label of
# tests_v9/test_rs_anomaly_pg_isolation_integration.py). Identifiers, calls and other
# literals stay. Unparsable Python and non-Python files keep the legacy raw reading.
_DISPLAYS = (ast.Dict, ast.List, ast.Tuple, ast.Set)


def _walk(tree: ast.AST):
    cached = getattr(tree, "_capability_scan_nodes", None)
    if cached is None:
        return ast.walk(tree)
    return chain((tree,), cached)


def _index_module_tree(tree: ast.Module) -> None:
    # ast.walk is breadth-first. Keep its exact order and original object identities;
    # no persistent source cache. Exclude the root to avoid a reference cycle.
    if not hasattr(tree, "_capability_scan_nodes"):
        walk = ast.walk(tree)
        next(walk)
        tree._capability_scan_nodes = tuple(walk)


def _span(node: ast.AST) -> tuple[tuple[int, int], tuple[int, int]]:
    return (
        (node.lineno, node.col_offset),
        (node.end_lineno or node.lineno, node.end_col_offset or node.col_offset),
    )


def _non_functional_string_spans(
    tree: ast.AST, *, fixture_data: bool
) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    if not fixture_data:
        return []
    spans: list[tuple[tuple[int, int], tuple[int, int]]] = []
    # Walk each subtree once, carrying whether an enclosing fixture display exists.
    # The old nested walks collected the same literals repeatedly inside nested displays.
    pending = [(tree, False)]
    while pending:
        node, in_display = pending.pop()
        in_display = in_display or isinstance(node, _DISPLAYS)
        if in_display and (
            isinstance(node, ast.JoinedStr)
            or (isinstance(node, ast.Constant) and isinstance(node.value, str))
        ):
            spans.append(_span(node))
        pending.extend((child, in_display) for child in ast.iter_child_nodes(node))
    merged: list[tuple[tuple[int, int], tuple[int, int]]] = []
    for start, end in sorted(set(spans)):
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def python_functional_text(
    text: str, *, fixture_data: bool, tree: ast.Module | None = None
) -> str | None:
    """Python source without comments and (optionally) test fixture literals.

    ``None`` when the source does not parse — the caller then keeps the raw text.
    """
    if tree is None:
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return None
    spans = _non_functional_string_spans(tree, fixture_data=fixture_data)
    starts = [start for start, _ in spans]
    kept: list[str] = []
    try:
        for tok_type, tok_string, tok_start, tok_end in _version_stable_tokens(text):
            if tok_type == tokenize.COMMENT:
                continue
            if tok_type == tokenize.STRING and spans:
                index = bisect.bisect_right(starts, tok_start) - 1
                if index >= 0 and spans[index][0] <= tok_start and tok_end <= spans[index][1]:
                    continue
            kept.append(tok_string)
    except (tokenize.TokenError, SyntaxError):
        return None
    return " ".join(kept)


# Python 3.12 (PEP 701) tokenizes an f-string as FSTRING_START … FSTRING_END with the
# interpolated expressions as separate tokens; 3.14 adds the same for t-strings. Earlier
# versions emit one STRING token. The functional text feeds generated artifacts that CI
# (3.12) and local runs (3.11) must reproduce byte-for-byte, so an f-string is folded
# back into a single STRING token spanning its exact source text on every version.
_STRING_GROUP_STARTS = {
    getattr(tokenize, name)
    for name in ("FSTRING_START", "TSTRING_START")
    if hasattr(tokenize, name)
}
_STRING_GROUP_ENDS = {
    getattr(tokenize, name) for name in ("FSTRING_END", "TSTRING_END") if hasattr(tokenize, name)
}


def _version_stable_tokens(text: str):
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))

    def offset(position: tuple[int, int]) -> int:
        row, col = position
        return offsets[row - 1] + col if row - 1 < len(offsets) else len(text)

    depth = 0
    group_start: tuple[int, int] | None = None
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type in _STRING_GROUP_STARTS:
            if depth == 0:
                group_start = tok.start
            depth += 1
            continue
        if depth:
            if tok.type in _STRING_GROUP_ENDS:
                depth -= 1
                if depth == 0 and group_start is not None:
                    yield (
                        tokenize.STRING,
                        text[offset(group_start) : offset(tok.end)],
                        group_start,
                        tok.end,
                    )
                    group_start = None
            continue
        yield tok.type, tok.string, tok.start, tok.end


class ScoringText(NamedTuple):
    """What a file is scored on: normalized path, normalized functional text, ID text.

    A NamedTuple, not a dataclass: tests load this script by path without registering
    it in ``sys.modules``, which the dataclass decorator requires."""

    hay_path: str
    hay: str
    id_text: str
    reading: str


def scoring_text(rel: str, text: str, kind: str, *, tree: ast.Module | None = None) -> ScoringText:
    functional: str | None = None
    reading = "raw"
    if rel.endswith(".py"):
        functional = python_functional_text(text, fixture_data=kind == "tests", tree=tree)
        if functional is not None:
            reading = "python_functional"
    body = text if functional is None else functional
    return ScoringText(norm(rel), norm(body[:250_000]), body, reading)


# ── R3: proven test → source dependencies (existing contract, no second selector) ──────
#
# Lexical similarity is not dependency evidence. A test that imports a source module,
# reads a source file by path (``ast.parse(SOURCE.read_text())``) or loads it through a
# shared loader (``load_service_main(dir)``, ``spec_from_file_location``) depends on it,
# whatever words either file contains. These edges are emitted in
# ``capability_mapping.json`` → ``test_dependencies`` and folded by the single impact
# engine (``pr_capability_impact_gate.build_snapshot``): a change to the source selects
# the test with a ``dependency:<kind>:<source>`` reason (path-level, the test's own
# capability label is not rewritten) — no second selector, no new registry, no change to
# escalation or floor rules. They are not capability evidence and never count towards
# ``mapped``/``coverage_dimensions``.
#
# Dynamic relations that cannot be resolved statically are recorded, never guessed:
# ``unresolved``. A test with no capability of its own only inherits its sources'
# capabilities when its relation set is ``bounded`` (every relation resolved, no
# tree-wide scan, no shared test harness, no repository data-file read) — otherwise it
# stays in the floor. Edges are direct only; transitive imports are not followed.
_LOADER_CALLS = {
    "spec_from_file_location",
    "run_path",
    "SourceFileLoader",
    "load_service_main",
}
# Loader helpers that take a *service directory* and import ``<dir>/main.py``.
_DIRECTORY_LOADERS = {"load_service_main": "main.py"}
_TREE_WIDE_CALLS = {"glob", "rglob", "iglob", "walk", "iterdir", "listdir", "scandir"}
_TREE_WIDE_MODULES = {"subprocess"}
_PATH_WRAPPERS = {"str", "Path", "PurePath", "fspath", "resolve", "absolute"}
_PATH_LIKE = re.compile(r"^[\w.\-]+(?:/[\w.\-]+)*/?$")


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _path_parts(node: ast.AST) -> list[str] | None:
    """String parts of a path expression: ``"a/b"``, ``X / "a" / "b"``, ``join(X, "a")``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _path_parts(node.left) or []
        right = _path_parts(node.right)
        if right is None:
            return None
        return left + right
    if isinstance(node, ast.Call) and _call_name(node) == "join" and node.args:
        parts: list[str] = []
        for arg in node.args:
            sub = _path_parts(arg)
            if sub:
                parts.extend(sub)
        return parts or None
    if isinstance(node, ast.Call) and _call_name(node) in {
        "str",
        "Path",
        "PurePath",
        "fspath",
    }:
        if len(node.args) == 1:
            return _path_parts(node.args[0])
    return None


def _platform_bootstrap(source: str) -> bool:
    """Recognize only the reviewed root conftest path installation, never run it."""
    expected = ast.parse("""
ROOT = Path(__file__).resolve().parent
for path in (ROOT, ROOT / "services" / "sahool-platform"):
    path_str = str(path)
    if path_str not in sys.path:
        sys.path.insert(0, path_str)
""")
    try:
        actual = ast.parse(source)
    except SyntaxError:
        return False
    return ast.dump(ast.Module(body=actual.body[-2:], type_ignores=[])) == ast.dump(expected)


class _RepoIndex(NamedTuple):
    files: frozenset[str]
    dirs: frozenset[str]
    module_names: frozenset[str]
    platform_bootstrap: bool = False


def repo_index(tracked: Iterable[str], *, bootstrap: str = "") -> _RepoIndex:
    files = frozenset(tracked)
    dirs: set[str] = set()
    names: set[str] = set()
    for path in files:
        pure = PurePosixPath(path)
        for parent in pure.parents:
            if str(parent) != ".":
                dirs.add(parent.as_posix())
        if pure.suffix == ".py":
            names.add(pure.parent.name if pure.name == "__init__.py" else pure.stem)
    return _RepoIndex(
        files,
        frozenset(dirs),
        frozenset(names),
        "conftest.py" in files and _platform_bootstrap(bootstrap),
    )


def _resolve_path(parts: list[str], test_dir: PurePosixPath, index: _RepoIndex) -> str | None:
    joined = "/".join(p.strip("/") for p in parts if p and p.strip("/") not in {"", "."})
    if not joined or not _PATH_LIKE.match(joined) or ".." in joined.split("/"):
        return None
    return _resolve_joined_path(joined, test_dir, index)


@lru_cache(maxsize=16384)
def _resolve_joined_path(joined: str, test_dir: PurePosixPath, index: _RepoIndex) -> str | None:
    candidates = [PurePosixPath(joined)]
    candidates += [anc / joined for anc in (test_dir, *test_dir.parents) if str(anc) != "."]
    for candidate in candidates:
        value = candidate.as_posix()
        if value in index.files or value in index.dirs:
            return value
    return None


@lru_cache(maxsize=16384)
def _module_file(root: PurePosixPath | None, dotted: str, index: _RepoIndex) -> str | None:
    base = PurePosixPath(*dotted.split(".")) if root is None else root.joinpath(*dotted.split("."))
    for candidate in (f"{base.as_posix()}.py", f"{base.as_posix()}/__init__.py"):
        if candidate in index.files:
            return candidate
    return None


def _enclosing_function(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> ast.AST | None:
    current = parents.get(node)
    while current is not None and not isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
        current = parents.get(current)
    return current


def _is_test_support(path: str) -> bool:
    """A non-test module inside a test tree: a shared harness whose own reads are not
    analysed here (e.g. tests_v9/service_module.py mutates sys.path for every test)."""
    pure = PurePosixPath(path)
    in_test_tree = any(part in {"tests", "tests_v9", "test"} for part in pure.parts[:-1])
    return in_test_tree and not is_test_module(path)


def _standalone_path_literal(value: str) -> bool:
    """A lone string is a path candidate only if it looks like one (``a/b`` or ``x.py``)."""
    return "/" in value or bool(re.search(r"\.[A-Za-z0-9]{1,5}$", value))


def _constant_loader_paths(tree: ast.Module, rel: str):
    """Trace module-level paths from __file__ without executing test code."""
    bindings: Counter[str] = Counter()
    for node in _walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bindings[node.id] += 1
        elif isinstance(node, ast.arg):
            bindings[node.arg] += 1
        elif isinstance(node, ast.alias):
            bindings[node.asname or node.name.split(".")[0]] += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bindings[node.name] += 1
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bindings[node.name] += 1
    paths: dict[str, PurePosixPath] = {}
    assigned: dict[str, int] = {}
    if not bindings["__file__"]:
        paths["__file__"] = PurePosixPath(rel)

    def evaluate(expr: ast.AST) -> PurePosixPath | None:
        if isinstance(expr, ast.Name):
            return paths.get(expr.id) if assigned.get(expr.id, 0) < expr.lineno else None
        if isinstance(expr, ast.Attribute) and expr.attr == "parent":
            base = evaluate(expr.value)
            return base.parent if base and base.parts else None
        if isinstance(expr, ast.Subscript) and isinstance(expr.value, ast.Attribute):
            if expr.value.attr == "parents" and isinstance(expr.slice, ast.Constant):
                base = evaluate(expr.value.value)
                i = expr.slice.value
                if base and type(i) is int and 0 <= i < len(base.parents):
                    return base.parents[i]
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
            base = evaluate(expr.left)
            if base and isinstance(expr.right, ast.Constant) and isinstance(expr.right.value, str):
                part = PurePosixPath(expr.right.value)
                if not part.is_absolute() and ".." not in part.parts:
                    return base / part
        if isinstance(expr, ast.Call) and not expr.keywords:
            if isinstance(expr.func, ast.Attribute):
                method = expr.func.attr
                if method == "with_name" and len(expr.args) == 1:
                    base = evaluate(expr.func.value)
                    arg = expr.args[0]
                    if (
                        base
                        and base.name
                        and isinstance(arg, ast.Constant)
                        and isinstance(arg.value, str)
                    ):
                        if arg.value not in {"", ".", ".."} and "/" not in arg.value:
                            return base.with_name(arg.value)
                if ast.unparse(expr.func.value) == "os.path" and expr.args:
                    base = evaluate(expr.args[0])
                    if base is None:
                        return None
                    if method == "dirname" and len(expr.args) == 1 and base.parts:
                        return base.parent
                    if method in {"abspath", "realpath", "normpath"} and len(expr.args) == 1:
                        return base
                    if method == "join":
                        for arg in expr.args[1:]:
                            if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
                                return None
                            part = PurePosixPath(arg.value)
                            if part.is_absolute():
                                return None
                            for component in part.parts:
                                if component == ".." and not base.parts:
                                    return None
                                base = base.parent if component == ".." else base / component
                        return base
            if ast.unparse(expr.func) in {"Path", "str", "pathlib.Path"} and len(expr.args) == 1:
                return evaluate(expr.args[0])
            if (
                isinstance(expr.func, ast.Attribute)
                and expr.func.attr == "resolve"
                and not expr.args
            ):
                return evaluate(expr.func.value)
        return None

    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
            if isinstance(target, ast.Name) and bindings[target.id] == 1:
                result = evaluate(stmt.value)
                if result:
                    paths[target.id] = result
                    assigned[target.id] = stmt.lineno
    return evaluate


def _constant_rows(tree, names, seq):
    """Literal tuples or parameter rows. Never select one value from a partial list."""
    if isinstance(seq, ast.Name):
        assigned = [
            n.value
            for n in tree.body
            if isinstance(n, ast.Assign)
            and len(n.targets) == 1
            and isinstance(n.targets[0], ast.Name)
            and n.targets[0].id == seq.id
            and n.lineno < seq.lineno
        ]
        if (
            len(assigned) != 1
            or sum(
                isinstance(n, ast.Name) and n.id == seq.id and isinstance(n.ctx, ast.Store)
                for n in _walk(tree)
            )
            != 1
        ):
            return []
        seq = assigned[0]
        if not isinstance(seq, ast.Tuple):
            return []
    if not isinstance(seq, (ast.Tuple, ast.List)) or len(seq.elts) > 128:
        return []
    rows = []
    for item in seq.elts:
        cols = (
            [item]
            if len(names) == 1
            else item.elts
            if isinstance(item, (ast.Tuple, ast.List))
            else []
        )
        if not cols or len(cols) != len(names) or any(isinstance(c, ast.Starred) for c in cols):
            return []
        rows.append(
            {
                k: c.value
                for k, c in zip(names, cols, strict=True)
                if isinstance(c, ast.Constant) and isinstance(c.value, str)
            }
        )
    return rows


def _parameter_rows(tree, fn):
    if not fn:
        return []
    for dec in fn.decorator_list:
        if (
            not isinstance(dec, ast.Call)
            or ast.unparse(dec.func) != "pytest.mark.parametrize"
            or len(dec.args) != 2
            or any(k.arg != "ids" for k in dec.keywords)
        ):
            continue
        keys, seq = dec.args
        if isinstance(keys, ast.Constant) and isinstance(keys.value, str):
            names = [k.strip() for k in keys.value.split(",")]
        elif isinstance(keys, (ast.List, ast.Tuple)) and all(
            isinstance(k, ast.Constant) and isinstance(k.value, str) for k in keys.elts
        ):
            names = [k.value for k in keys.elts]
        else:
            continue
        if (
            not names
            or len(set(names)) != len(names)
            or any(
                isinstance(n, ast.Name) and n.id in names and not isinstance(n.ctx, ast.Load)
                for n in ast.walk(fn)
            )
        ):
            return []
        return _constant_rows(tree, names, seq)
    return []


def _string_value(expr, env):
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    if isinstance(expr, ast.Name):
        return env.get(expr.id)
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        a, b = _string_value(expr.left, env), _string_value(expr.right, env)
        return a + b if a is not None and b is not None else None
    if isinstance(expr, ast.JoinedStr):
        parts = []
        for v in expr.values:
            if isinstance(v, ast.FormattedValue):
                if v.conversion != -1 or v.format_spec:
                    return None
                v = v.value
            part = _string_value(v, env)
            if part is None:
                return None
            parts.append(part)
        return "".join(parts)
    return None


def _argument_value(expr, env, evaluate):
    literal = _string_value(expr, env)
    if literal is not None:
        return literal
    if not evaluate:
        return None
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
        base = evaluate(expr.left)
        part = _string_value(expr.right, env)
        if (
            base
            and part
            and not PurePosixPath(part).is_absolute()
            and ".." not in PurePosixPath(part).parts
        ):
            return base / part
    return evaluate(expr)


def _caller_constants(caller, call, env, evaluate):
    """Only single, preceding assignments directly in a caller's body."""
    if caller is None or evaluate is None:
        return env, evaluate
    writes = Counter()
    for node in ast.walk(caller):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            writes[node.id] += 1
        elif isinstance(node, ast.arg):
            writes[node.arg] += 1
        elif isinstance(node, ast.alias):
            writes[node.asname or node.name.split(".")[0]] += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            writes[node.name] += 1
        elif isinstance(node, ast.ExceptHandler) and node.name:
            writes[node.name] += 1
        elif isinstance(node, (ast.Global, ast.Nonlocal, ast.Match)):
            return env, evaluate
    strings = dict(env)
    paths = {}

    def local(expr):
        if isinstance(expr, ast.Name) and expr.id in writes:
            return paths.get(expr.id)
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
            base = local(expr.left)
            tail = _string_value(expr.right, strings)
            if (
                base
                and tail
                and not PurePosixPath(tail).is_absolute()
                and ".." not in PurePosixPath(tail).parts
            ):
                return base / tail
            return None
        if any(isinstance(n, ast.Name) and n.id in writes for n in ast.walk(expr)):
            return None
        return evaluate(expr)

    for stmt in caller.body:
        if stmt.end_lineno >= call.lineno:
            break
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            key = stmt.targets[0].id
            if writes[key] != 1 or key in env:
                continue
            if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                strings[key] = stmt.value.value
            elif isinstance(stmt.value, ast.BinOp) and isinstance(stmt.value.op, ast.Div):
                path = local(stmt.value)
                if path:
                    paths[key] = path
    return strings, local


def _literal_invocations(tree, function, parents, evaluate=None):
    """Only direct calls of a unique private helper. Escaping names stay unknown."""
    if not function or parents.get(function) is not tree or function.decorator_list:
        return []
    args = function.args
    if args.vararg or args.kwarg or args.posonlyargs:
        return []
    names = [a.arg for a in args.args]
    calls = []
    for item in _walk(tree):
        if item is function:
            continue
        if (
            isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and item.name == function.name
        ):
            return []
        if isinstance(item, ast.arg) and item.arg == function.name:
            return []
        if (
            isinstance(item, ast.alias)
            and (item.asname or item.name.split(".")[0]) == function.name
        ):
            return []
        if isinstance(item, ast.Name) and item.id == function.name:
            call = parents[item]
            if not isinstance(call, ast.Call) or call.func is not item:
                return []
            if len(call.args) > len(names) or any(isinstance(v, ast.Starred) for v in call.args):
                return []
            bound = dict(zip(names, call.args, strict=False))
            for kw in call.keywords:
                if not kw.arg or kw.arg in bound:
                    return []
                bound[kw.arg] = kw.value
            for key, default in zip(
                names[len(names) - len(args.defaults) :], args.defaults, strict=True
            ):
                bound.setdefault(key, default)
            caller = _enclosing_function(call, parents)
            for env in _parameter_rows(tree, caller) or [{}]:
                env, scoped = _caller_constants(caller, call, env, evaluate)
                calls.append(
                    {key: _argument_value(value, env, scoped) for key, value in bound.items()}
                )
    return calls


def _dependency_dict_targets(tree, fn, expr, parents, evaluate, index):
    """Trace for alias, path in (deps or {}).items() with literal keyword maps."""
    if not isinstance(expr, ast.Name) or not fn or parents.get(fn) is not tree:
        return set()
    loop = parents.get(expr)
    while loop and loop is not fn and not isinstance(loop, ast.For):
        loop = parents.get(loop)
    if not (
        isinstance(loop, ast.For)
        and isinstance(loop.target, ast.Tuple)
        and len(loop.target.elts) == 2
        and isinstance(loop.target.elts[1], ast.Name)
        and loop.target.elts[1].id == expr.id
        and isinstance(loop.iter, ast.Call)
        and not loop.iter.args
        and not loop.iter.keywords
        and isinstance(loop.iter.func, ast.Attribute)
        and loop.iter.func.attr == "items"
    ):
        return set()
    source = loop.iter.func.value
    if not (
        isinstance(source, ast.BoolOp)
        and isinstance(source.op, ast.Or)
        and len(source.values) == 2
        and isinstance(source.values[0], ast.Name)
        and isinstance(source.values[1], ast.Dict)
        and not source.values[1].keys
    ):
        return set()
    key = source.values[0].id
    if not any(
        a.arg == key and isinstance(default, ast.Constant) and default.value is None
        for a, default in zip(fn.args.kwonlyargs, fn.args.kw_defaults, strict=True)
    ):
        return set()
    if any(
        n is not loop.target.elts[1]
        and isinstance(n, ast.Name)
        and n.id in {key, expr.id}
        and not isinstance(n.ctx, ast.Load)
        for n in ast.walk(fn)
    ):
        return set()
    if any(
        isinstance(n, ast.Name) and n.id == key and not isinstance(parents.get(n), ast.BoolOp)
        for n in ast.walk(fn)
    ):
        return set()
    if not _literal_invocations(tree, fn, parents):
        return set()
    found = set()
    for call in _walk(tree):
        if not (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == fn.name
        ):
            continue
        for kw in call.keywords:
            if kw.arg != key:
                continue
            if not isinstance(kw.value, ast.Dict):
                return set()
            names = set()
            for alias, value in zip(kw.value.keys, kw.value.values, strict=True):
                if (
                    not isinstance(alias, ast.Constant)
                    or not isinstance(alias.value, str)
                    or alias.value in names
                ):
                    return set()
                names.add(alias.value)
                path = evaluate(value)
                if not path or path.suffix != ".py" or path.as_posix() not in index.files:
                    return set()
                found.add(path.as_posix())
    return found


def _scoped_loader_targets(tree, function, location, parents, rel, index):
    """Fold a straight-line assignment chain without evaluating arbitrary Python."""
    if location is None or not function or parents.get(function) is not tree:
        return set()
    outer = _constant_loader_paths(tree, rel)
    body = function.body
    local = {
        n.id
        for n in ast.walk(function)
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del))
    }
    params = {a.arg for a in ast.walk(function.args) if isinstance(a, ast.arg)}
    if any(isinstance(n, (ast.Global, ast.Nonlocal)) for n in ast.walk(function)):
        return set()
    bindings = Counter(
        n.id
        for n in ast.walk(function)
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del))
    )
    assigns = {
        n.targets[0].id: n
        for n in body
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
    }

    loop_rows = []
    scope = parents.get(location)
    while scope and scope is not function:
        if isinstance(scope, ast.For):
            cols = scope.target.elts if isinstance(scope.target, ast.Tuple) else [scope.target]
            if all(isinstance(col, ast.Name) and bindings[col.id] == 1 for col in cols):
                loop_rows = _constant_rows(tree, [col.id for col in cols], scope.iter)
                if loop_rows:
                    for stmt in scope.body:
                        if stmt.end_lineno >= location.lineno:
                            break
                        if (
                            isinstance(stmt, ast.Assign)
                            and len(stmt.targets) == 1
                            and isinstance(stmt.targets[0], ast.Name)
                        ):
                            assigns[stmt.targets[0].id] = stmt
            break
        scope = parents.get(scope)

    def resolve(values, branch=None):
        def fold(node):
            if isinstance(node, ast.IfExp) and branch is not None:
                return fold(node.body if branch else node.orelse)
            if isinstance(node, ast.Name):
                if node.id in values and node.id in local and bindings[node.id] == 1 and loop_rows:
                    return ast.Constant(values[node.id])
                if node.id in local:
                    stmt = assigns.get(node.id)
                    if stmt is None or bindings[node.id] != 1 or stmt.lineno >= node.lineno:
                        raise ValueError
                    return fold(stmt.value)
                if node.id in params:
                    value = values[node.id]
                    if isinstance(value, PurePosixPath):
                        if node is location:
                            return ast.Constant(value)
                        raise ValueError
                    return ast.Constant(value)
            if isinstance(node, ast.JoinedStr):
                parts = []
                for part in node.values:
                    if isinstance(part, ast.FormattedValue):
                        if part.format_spec or part.conversion != -1:
                            raise ValueError
                        part = fold(part.value)
                    if not isinstance(part, ast.Constant) or not isinstance(part.value, str):
                        raise ValueError
                    parts.append(part.value)
                return ast.Constant("".join(parts))
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                left, right = fold(node.left), fold(node.right)
                if (
                    isinstance(left, ast.Constant)
                    and isinstance(right, ast.Constant)
                    and isinstance(left.value, str)
                    and isinstance(right.value, str)
                ):
                    return ast.Constant(left.value + right.value)
                raise ValueError
            import copy

            result = copy.copy(node)
            for key, child in ast.iter_fields(node):
                if isinstance(child, ast.AST):
                    setattr(result, key, fold(child))
                elif isinstance(child, list):
                    setattr(
                        result,
                        key,
                        [fold(v) if isinstance(v, ast.AST) else v for v in child],
                    )
            return result

        expr = fold(location)
        target = (
            expr.value
            if isinstance(expr, ast.Constant) and isinstance(expr.value, PurePosixPath)
            else outer(expr)
        )
        if not target or target.suffix != ".py" or target.as_posix() not in index.files:
            raise ValueError
        return target.as_posix()

    try:
        # An exhaustive pair is safe only when there is a single choice. Never
        # keep just the branch whose file happened to exist.
        if sum(isinstance(n, ast.IfExp) for n in ast.walk(function)) == 1 and any(
            isinstance(n, ast.Name)
            and n.id in assigns
            and isinstance(assigns[n.id].value, ast.IfExp)
            for n in ast.walk(location)
        ):
            return {resolve({}, True), resolve({}, False)}
        if loop_rows:
            return {resolve(row) for row in loop_rows}
        if rows := _parameter_rows(tree, function):
            return {resolve(row) for row in rows}
        try:
            return {resolve({})}
        except KeyError:
            return {
                resolve(values) for values in _literal_invocations(tree, function, parents, outer)
            }
    except (ValueError, KeyError, RecursionError):
        return set()


def _glob_imports(first, parents, evaluate, roots, index):
    """Expand only a direct module stem from a known, nonrecursive Python glob."""
    if not isinstance(first, ast.JoinedStr) or len(first.values) != 2:
        return []
    prefix, slot = first.values
    if not isinstance(prefix, ast.Constant) or not prefix.value.endswith("."):
        return []
    if not isinstance(slot, ast.FormattedValue) or slot.conversion != -1 or slot.format_spec:
        return []
    field = slot.value
    if (
        not isinstance(field, ast.Attribute)
        or field.attr != "stem"
        or not isinstance(field.value, ast.Name)
    ):
        return []
    loop = parents.get(first)
    while isinstance(loop, (ast.Call, ast.Assign, ast.Expr)):
        loop = parents.get(loop)
    if (
        not isinstance(loop, ast.For)
        or not isinstance(loop.target, ast.Name)
        or loop.target.id != field.value.id
    ):
        return []
    if any(
        isinstance(n, ast.Name) and n.id == field.value.id and not isinstance(n.ctx, ast.Load)
        for stmt in loop.body
        for n in ast.walk(stmt)
    ):
        return []
    glob = loop.iter
    if (
        isinstance(glob, ast.Call)
        and isinstance(glob.func, ast.Name)
        and glob.func.id == "sorted"
        and len(glob.args) == 1
    ):
        glob = glob.args[0]
    if not (
        isinstance(glob, ast.Call)
        and isinstance(glob.func, ast.Attribute)
        and glob.func.attr == "glob"
        and len(glob.args) == 1
        and not glob.keywords
        and isinstance(glob.args[0], ast.Constant)
        and glob.args[0].value == "*.py"
    ):
        return []
    directory = evaluate(glob.func.value)
    parts = prefix.value[:-1].split(".")
    if not directory or not all(p.isidentifier() for p in parts):
        return []
    matches = {(root or PurePosixPath()).joinpath(*parts) for root in roots}
    if {d for d in matches if d.as_posix() in index.dirs} != {directory}:
        return []
    return sorted(
        f
        for f in index.files
        if f.startswith(directory.as_posix() + "/")
        and f.endswith(".py")
        and PurePosixPath(f).parent == directory
    )


def _finite_import_targets(tree, node, helper, parents, roots, prepends, index):
    """Retain the broad test floor and require a unique tracked source for every alternative."""
    first = node.args[0]
    variants = _parameter_rows(tree, helper)
    if isinstance(first, ast.Name):
        if (
            helper
            and any(a.arg == first.id for a in helper.args.args)
            and not variants
            and not any(
                isinstance(n, ast.Name) and n.id == first.id and not isinstance(n.ctx, ast.Load)
                for n in ast.walk(helper)
            )
        ):
            variants = _literal_invocations(tree, helper, parents)
        if (
            not variants
            and first.id.isupper()
            and not any(isinstance(n, ast.arg) and n.arg == first.id for n in _walk(tree))
            and sum(
                isinstance(n, ast.Name) and n.id == first.id and isinstance(n.ctx, ast.Store)
                for n in _walk(tree)
            )
            == 1
        ):
            variants = [
                {first.id: n.value.value}
                for n in tree.body
                if isinstance(n, ast.Assign)
                and len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name)
                and n.targets[0].id == first.id
                and n.lineno < node.lineno
                and isinstance(n.value, ast.Constant)
                and isinstance(n.value.value, str)
            ]
        holder = parents.get(node)
        while holder and holder is not helper:
            if isinstance(holder, ast.DictComp) and len(holder.generators) == 1:
                gen = holder.generators[0]
                if isinstance(gen.target, ast.Name) and gen.target.id == first.id and not gen.ifs:
                    variants = _constant_rows(tree, [first.id], gen.iter)
                break
            holder = parents.get(holder)
    search = set(roots)
    search.update(
        directory
        for scope, start, directory in prepends
        if start < node.lineno and (scope is tree or scope is helper)
    )
    matched = []
    for row in variants:
        value = _string_value(first, row)
        if not value or not all(p.isidentifier() for p in value.split(".")):
            matched = []
            break
        options = {f for root in search if (f := _module_file(root, value, index))}
        if len(options) != 1:
            matched = []
            break
        matched.extend(options)
    return matched


def _module_location(expr, tree, roots, index):
    """Only direct, unshadowed module imports with one possible origin."""
    while (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id in {"Path", "str"}
        and len(expr.args) == 1
        and not expr.keywords
    ):
        expr = expr.args[0]
    if (
        not isinstance(expr, ast.Attribute)
        or expr.attr != "__file__"
        or not isinstance(expr.value, ast.Name)
    ):
        return None
    local = expr.value.id
    if any(
        (isinstance(n, ast.Name) and n.id == local and not isinstance(n.ctx, ast.Load))
        or (isinstance(n, ast.arg) and n.arg == local)
        or (
            isinstance(n, (ast.ClassDef, ast.AsyncFunctionDef, ast.FunctionDef)) and n.name == local
        )
        for n in _walk(tree)
    ):
        return None
    bindings = [
        n
        for n in _walk(tree)
        if isinstance(n, ast.alias) and (n.asname or n.name.split(".")[0]) == local
    ]
    if len(bindings) != 1:
        return None
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.ImportFrom)
            and stmt.level == 0
            and stmt.module
            and bindings[0] in stmt.names
            and stmt.lineno < expr.lineno
        ):
            dotted = stmt.module + "." + bindings[0].name
            possible = {p for root in roots if (p := _module_file(root, dotted, index))}
            if len(possible) == 1:
                return possible.pop()
    return None


def extract_test_dependencies(
    rel: str, text: str, index: _RepoIndex, *, tree: ast.Module | None = None
) -> dict | None:
    """Static test → repository-source relations of one Python test file.

    Edge kinds: ``import`` (module import resolved to a tracked file), ``source_read``
    (a tracked ``.py`` path named in the test, e.g. ``ast.parse(SOURCE.read_text())``),
    ``loader`` (a path or service directory handed to a loader: ``spec_from_file_location``,
    ``run_path``, ``load_service_main`` → ``<dir>/main.py``, or a local helper whose every
    call passes a resolvable path). ``None`` for unparsable files or files without any
    relation — no claim either way.
    """
    if tree is None:
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return None
    _index_module_tree(tree)
    test_dir = PurePosixPath(rel).parent
    parents: dict[ast.AST, ast.AST] = {}
    for node in _walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    edges: dict[tuple[str, str], int] = {}
    unresolved: list[dict] = []
    unbounded: set[str] = set()
    path_names: dict[str, str] = {}
    referenced_dirs: dict[str, int] = {}
    used_dirs: set[str] = set()

    def add_edge(source: str, kind: str, line: int) -> None:
        if source != rel and ((source, kind) not in edges or line < edges[(source, kind)]):
            edges[(source, kind)] = line

    def resolve_expr(node: ast.AST) -> str | None:
        if isinstance(node, ast.Name) and node.id in path_names:
            return path_names[node.id]
        if isinstance(node, ast.Call) and _call_name(node) in {"str", "Path", "fspath"}:
            if len(node.args) == 1:
                return resolve_expr(node.args[0])
        parts = _path_parts(node)
        if not parts:
            return None
        if isinstance(node, ast.Constant) and not _standalone_path_literal(node.value):
            return None
        return _resolve_path(parts, test_dir, index)

    # 1. Path expressions naming tracked paths (plain literals and maximal ``/`` chains).
    for node in _walk(tree):
        holder = parents.get(node)
        if isinstance(node, ast.Constant):
            if isinstance(holder, ast.BinOp) or not isinstance(node.value, str):
                continue
        elif isinstance(node, ast.BinOp):
            if isinstance(holder, ast.BinOp) or not isinstance(node.op, ast.Div):
                continue
        elif not (isinstance(node, ast.Call) and _call_name(node) == "join"):
            continue
        resolved = resolve_expr(node)
        if resolved is None:
            continue
        while (isinstance(holder, ast.Call) and _call_name(holder) in _PATH_WRAPPERS) or (
            isinstance(holder, ast.Attribute) and holder.attr in _PATH_WRAPPERS
        ):
            holder = parents.get(holder)
        if isinstance(holder, ast.Assign):
            for target in holder.targets:
                if isinstance(target, ast.Name):
                    path_names[target.id] = resolved
        if resolved in index.dirs:
            referenced_dirs.setdefault(resolved, node.lineno)
        elif resolved.endswith(".py"):
            add_edge(resolved, "source_read", node.lineno)
        else:
            unbounded.add("reads_repository_data_file")

    # 2. Loader calls: resolve the path argument, or record the relation as unresolved.
    pending: list[tuple[ast.Call, ast.AST | None]] = []
    for node in _walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        if name == "import_repo_module":
            unbounded.add("shared_test_helper")
            args = [
                v.value
                for v in node.args
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
            ]
            if (
                len(args) == len(node.args) == 2
                and not node.keywords
                and isinstance(node.func, ast.Name)
            ):
                dotted, source = args
                stem = dotted.replace(".", "/")
                valid = all(part.isidentifier() for part in dotted.split(".")) and any(
                    source == suffix or source.endswith("/" + suffix)
                    for suffix in (stem + ".py", stem + "/__init__.py")
                )
                if (
                    valid
                    and source in index.files
                    and "tests_v9/service_module.py" in index.files
                    and not any(
                        (
                            isinstance(n, ast.Name)
                            and n.id == name
                            and not isinstance(n.ctx, ast.Load)
                        )
                        or (isinstance(n, ast.arg) and n.arg == name)
                        or (
                            isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                            and n.name == name
                        )
                        for n in _walk(tree)
                    )
                    and any(
                        isinstance(stmt, ast.ImportFrom)
                        and stmt.lineno < node.lineno
                        and stmt.module == "tests_v9.service_module"
                        and stmt.level == 0
                        and any(alias.name == name and alias.asname is None for alias in stmt.names)
                        for stmt in tree.body
                    )
                ):
                    add_edge(source, "import", node.lineno)
                    continue
            unresolved.append({"line": node.lineno, "call": name})
            continue
        if name in _TREE_WIDE_CALLS:
            unbounded.add("tree_wide_scan")
        if name not in _LOADER_CALLS:
            continue
        resolved_any = False
        for arg in [*node.args, *(kw.value for kw in node.keywords)]:
            target = resolve_expr(arg)
            if target in index.dirs and name in _DIRECTORY_LOADERS:
                entry = f"{target}/{_DIRECTORY_LOADERS[name]}"
                if entry in index.files:
                    add_edge(entry, "loader", node.lineno)
                    used_dirs.add(target)
                    resolved_any = True
            elif target and target in index.files and target.endswith(".py"):
                add_edge(target, "loader", node.lineno)
                resolved_any = True
        if not resolved_any:
            pending.append((node, _enclosing_function(node, parents)))

    # A loader inside a local helper (``def _load(rel_path, name): spec_from_file_location(
    # name, ROOT / rel_path)``) is resolved when *every* call of that helper in this file
    # passes a resolvable repository path; the helper's targets become ``loader`` edges.
    calls_by_name: dict[str, list[ast.Call]] = {}
    for node in _walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            calls_by_name.setdefault(node.func.id, []).append(node)
    path_from_file = (
        _constant_loader_paths(tree, rel)
        if pending or "import_module" in text or "path" in text
        else None
    )
    external_imports = set()
    for call, function in pending:
        slot = {"run_path": 0, "spec_from_file_location": 1}.get(_call_name(call))
        if slot is not None and len(call.args) > slot:
            location = _module_location(
                call.args[slot], tree, [test_dir, *test_dir.parents, None], index
            )
            if location:
                add_edge(location, "loader", call.lineno)
                unbounded.add("dynamic_loader")
                continue
        if _call_name(call) == "spec_from_file_location" and path_from_file:
            location = (
                call.args[1]
                if len(call.args) > 1
                else next((kw.value for kw in call.keywords if kw.arg == "location"), None)
            )
            source = path_from_file(location) if location else None
            if source and source.suffix == ".py" and source.as_posix() in index.files:
                add_edge(source.as_posix(), "loader", call.lineno)
                # The location is known, but importing a module by path can still
                # change runtime state. Keep the existing conservative test floor.
                unbounded.add("dynamic_loader")
                continue
        targets: list[tuple[str, int]] = []
        helper_calls = calls_by_name.get(function.name, []) if function is not None else []
        params = (
            {
                a.arg
                for a in (
                    *function.args.posonlyargs,
                    *function.args.args,
                    *function.args.kwonlyargs,
                )
            }
            if function is not None
            else set()
        )
        uses_param = any(
            isinstance(inner, ast.Name) and inner.id in params
            for arg in [*call.args, *(kw.value for kw in call.keywords)]
            for inner in ast.walk(arg)
        )
        if uses_param and helper_calls:
            for helper_call in helper_calls:
                found = [
                    t
                    for arg in [
                        *helper_call.args,
                        *(kw.value for kw in helper_call.keywords),
                    ]
                    if (t := resolve_expr(arg)) and t in index.files and t.endswith(".py")
                ]
                if not found:
                    targets = []
                    break
                targets += [(t, helper_call.lineno) for t in found]
        if not targets and _call_name(call) in {"spec_from_file_location", "run_path"}:
            slot = int(_call_name(call) == "spec_from_file_location")
            if len(call.args) > slot:
                expr = call.args[slot]
                resolved = _scoped_loader_targets(tree, function, expr, parents, rel, index)
                if not resolved and slot == 1:
                    resolved = _dependency_dict_targets(
                        tree, function, expr, parents, path_from_file, index
                    )
                if not resolved and slot == 0:
                    direct = path_from_file(expr)
                    if direct and direct.suffix == ".py" and direct.as_posix() in index.files:
                        resolved = {direct.as_posix()}
                if resolved:
                    for path in resolved:
                        add_edge(path, "loader", call.lineno)
                    unbounded.add("dynamic_loader")
                    continue
        if targets:
            for target, line in targets:
                add_edge(target, "loader", line)
        else:
            unresolved.append({"line": call.lineno, "call": _call_name(call)})

    # 3. Imports (and literal ``import_module``), resolved against directories the test
    #    names, its own directory and ancestors (the sys.path conventions used here), then
    #    the repository root. A non-literal ``import_module`` is an unresolved relation.
    import_roots = [PurePosixPath(d) for d in referenced_dirs]
    roots = [
        *import_roots,
        test_dir,
        *[p for p in test_dir.parents if str(p) != "."],
        None,
    ]
    # Collect explicit search paths only from direct statements, including
    # pytest fixtures in the same scope. Do not infer roots from a basename.
    prepends = []
    if path_from_file:
        for stmt in _walk(tree):
            if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
                continue
            call = stmt.value
            if not isinstance(call.func, ast.Attribute) or call.keywords:
                continue
            if (
                call.func.attr == "insert"
                and ast.unparse(call.func) == "sys.path.insert"
                and len(call.args) == 2
                and isinstance(call.args[0], ast.Constant)
                and call.args[0].value == 0
            ):
                directory = path_from_file(call.args[1])
            elif (
                call.func.attr == "syspath_prepend"
                and ast.unparse(call.func) == "monkeypatch.syspath_prepend"
                and len(call.args) == 1
            ):
                directory = path_from_file(call.args[0])
            else:
                continue
            if directory and directory.as_posix() in index.dirs:
                scope = parents[stmt]
                if (
                    isinstance(scope, ast.If)
                    and stmt in scope.body
                    and isinstance(scope.test, ast.Compare)
                    and len(scope.test.ops) == 1
                    and isinstance(scope.test.ops[0], ast.NotIn)
                    and ast.unparse(scope.test.comparators[0]) == "sys.path"
                    and ast.dump(scope.test.left) == ast.dump(call.args[-1])
                ):
                    scope = parents[scope]
                prepends.append((scope, stmt.lineno, directory))
    for node in _walk(tree):
        if isinstance(node, ast.Name) and node.id in _TREE_WIDE_MODULES:
            unbounded.add("subprocess")
        modules: list[tuple[str, list[str], int]] = []
        if isinstance(node, ast.Import):
            modules = [(alias.name, [], node.lineno) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level:
            base = test_dir
            for _ in range(node.level - 1):
                base = base.parent
            dotted = node.module or ""
            for sub in (alias.name for alias in node.names if alias.name != "*"):
                sub_found = _module_file(base, f"{dotted}.{sub}" if dotted else sub, index)
                if sub_found:
                    add_edge(sub_found, "import", node.lineno)
            found = _module_file(base, dotted, index) if dotted else None
            if found:
                add_edge(found, "import", node.lineno)
            continue
        elif isinstance(node, ast.ImportFrom):
            names = [alias.name for alias in node.names if alias.name != "*"]
            modules = [(node.module or "", names, node.lineno)]
        elif isinstance(node, ast.Call) and _call_name(node) == "import_module" and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                modules = [(first.value, [], node.lineno)]
            else:
                targets = (
                    _glob_imports(first, parents, path_from_file, roots, index)
                    if path_from_file
                    else []
                )
                if targets:
                    for target in targets:
                        add_edge(target, "import", node.lineno)
                    unbounded.add("tree_wide_scan")
                else:
                    helper = _enclosing_function(node, parents)
                    matched = _finite_import_targets(
                        tree, node, helper, parents, roots, prepends, index
                    )
                    if matched:
                        for path in matched:
                            add_edge(path, "import", node.lineno)
                        unbounded.add("dynamic_loader")
                        continue
                    observed = set()
                    if (
                        isinstance(first, ast.Name)
                        and helper
                        and helper.name == "_require"
                        and any(a.arg == first.id for a in helper.args.args)
                        and not any(
                            isinstance(n, ast.Name)
                            and n.id == first.id
                            and not isinstance(n.ctx, ast.Load)
                            for n in ast.walk(helper)
                        )
                    ):
                        observed = {
                            c.get(first.id) for c in _literal_invocations(tree, helper, parents)
                        }
                    if (
                        observed
                        and observed <= {"httpx", "asyncpg", "fastapi"}
                        and not observed.intersection(index.module_names)
                        and not any(name in index.dirs for name in observed)
                    ):
                        external_imports.update(observed)
                        unbounded.add("dynamic_loader")
                    else:
                        unresolved.append({"line": node.lineno, "call": "import_module"})
        for dotted, names, line in modules:
            if not dotted or dotted.startswith("."):
                continue
            found = None
            for root in roots:
                found = _module_file(root, dotted, index)
                if found:
                    if root is not None:
                        used_dirs.add(root.as_posix())
                    for sub in names:
                        sub_found = _module_file(root, f"{dotted}.{sub}", index)
                        if sub_found:
                            add_edge(sub_found, "import", line)
                    break
            if found:
                add_edge(found, "import", line)
                if _is_test_support(found):
                    unbounded.add("shared_test_helper")
                continue
            top = dotted.split(".")[0]
            # The root pytest fixture supplies these top-level packages. This
            # fallback never replaces an explicit local match. Shared bootstrap
            # tests remain in the conservative selection floor.
            if (
                index.platform_bootstrap
                and top in {"api", "core"}
                and rel.startswith(("tests/", "tests_v9/"))
            ):
                platform = PurePosixPath("services/sahool-platform")
                parent = _module_file(platform, dotted, index)
                if parent and (platform / top / "__init__.py").as_posix() in index.files:
                    add_edge(parent, "import", line)
                    add_edge("conftest.py", "import", line)
                    for sub in names:
                        child = _module_file(platform, f"{dotted}.{sub}", index)
                        if child:
                            add_edge(child, "import", line)
                    unbounded.add("shared_test_helper")
                    continue
            if prepends and top not in sys.stdlib_module_names:
                explicit = {
                    directory
                    for scope, start, directory in prepends
                    if scope is parents[node]
                    and start < line
                    and _module_file(directory, dotted, index)
                }
                if len(explicit) == 1:
                    directory = next(iter(explicit))
                    add_edge(_module_file(directory, dotted, index), "import", line)
                    for sub in names:
                        child = _module_file(directory, f"{dotted}.{sub}", index)
                        if child:
                            add_edge(child, "import", line)
                    unbounded.add("shared_test_helper")
                    continue
            # A namespace directory may have no __init__.py. Resolve every
            # named member in one place or keep the whole relation unknown.
            if names and top not in sys.stdlib_module_names:
                candidates = set(roots)
                if (
                    index.platform_bootstrap
                    and top in {"api", "core"}
                    and rel.startswith(("tests/", "tests_v9/"))
                ):
                    candidates.add(PurePosixPath("services/sahool-platform"))
                children = {
                    root: [_module_file(root, f"{dotted}.{sub}", index) for sub in names]
                    for root in candidates
                    if (root or PurePosixPath()).joinpath(*dotted.split(".")).as_posix()
                    in index.dirs
                }
                if len(children) == 1:
                    root, matches = next(iter(children.items()))
                    if all(matches):
                        for child in matches:
                            add_edge(child, "import", line)
                        if root not in roots:
                            add_edge("conftest.py", "import", line)
                        unbounded.add("shared_test_helper")
                        continue
            if top in index.module_names and top not in sys.stdlib_module_names:
                unresolved.append({"line": line, "import": dotted})

    if any(directory not in used_dirs for directory in referenced_dirs):
        unbounded.add("directory_reference")
    if unresolved:
        unbounded.add("unresolved_dynamic_relation")
    if not edges and not unresolved and not external_imports:
        return None
    return {
        "test": rel,
        **({"external_imports": sorted(external_imports)} if external_imports else {}),
        "bounded": not unbounded,
        "unbounded_reasons": sorted(unbounded),
        "edges": [
            {"source": source, "kind": kind, "line": line}
            for (source, kind), line in sorted(edges.items())
        ],
        "unresolved": sorted(unresolved, key=lambda item: (item["line"], json.dumps(item))),
    }


def is_test_module(rel: str) -> bool:
    name = PurePosixPath(rel).name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def load_registry() -> list[dict]:
    data = json.loads(REGISTRY.read_text(encoding="utf-8"))
    return data["capabilities"]


def _manifest_files() -> list[str]:
    """Paths listed in the SIGNED release manifest (``release/FILE_CHECKSUMS.sha256``),
    parsed from its ``<sha256>␠␠<relative-path>`` lines. This is the fail-closed
    offline allowlist — only signed files, never arbitrary untracked ones."""
    manifest = ROOT / "release" / "FILE_CHECKSUMS.sha256"
    if not manifest.exists():
        return []
    paths = []
    for line in manifest.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)  # "<sha256>  <path>"
        if len(parts) == 2 and parts[1]:
            paths.append(parts[1])
    return paths


def _tracked_files() -> list[str]:
    """git-tracked files only. Scanning the raw filesystem lets local, uncommitted
    artifacts (.claude/settings.local.json, frontend/test-results/*, editor caches)
    leak into the map — they exist on a developer machine but not on a clean CI
    checkout, making the output non-reproducible. Tracked files ARE the repository.

    Offline/ZIP fallback (fail-closed): a source ZIP extracted for audit has no ``.git``,
    so ``git ls-files`` fails. Rather than scan the raw filesystem (which would pull in
    arbitrary untracked files), fall back to the SIGNED release manifest and scan only the
    paths it lists — the manifest is the signed allowlist. If neither git nor the manifest
    is available, fail closed (raise) instead of scanning untracked files. In CI (always a
    git worktree) the git path is used, so committed outputs stay reproducible."""
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        files = [x for x in out.split("\0") if x]
        if files:
            return files
    except (OSError, subprocess.CalledProcessError):
        pass  # no git worktree (e.g. an extracted release ZIP) — try the signed manifest
    manifest_files = _manifest_files()
    if manifest_files:
        return manifest_files
    raise RuntimeError(
        "no git worktree and no signed release manifest (release/FILE_CHECKSUMS.sha256); "
        "refusing to scan the raw filesystem (fail-closed)"
    )


def iter_files() -> Iterable[Path]:
    for rel_str in _tracked_files():
        rel = Path(rel_str)
        p = ROOT / rel
        if p.suffix.lower() not in TEXT_SUFFIXES or not p.is_file():
            continue
        if any(part in SKIP_PARTS for part in rel.parts):
            continue
        # Architecture/governance meta-tests validate the capability system itself and name
        # capability IDs in assertions (e.g. "INT-004"), which the token scanner would credit
        # as spurious tests/other_evidence hits — self-referential, not domain implementation.
        if len(rel.parts) >= 2 and rel.parts[0] == "tests" and rel.parts[1] == "architecture":
            continue
        # Capability metadata (policies, adjudications, release baselines) enumerates every
        # capability ID by construction; scanning it credits each capability against its own
        # registry entry — self-referential, not domain implementation evidence. (The generated/
        # subtree is already excluded below; this covers the hand-authored config beside it.)
        if len(rel.parts) >= 2 and rel.parts[0] == "docs" and rel.parts[1] == "capability-registry":
            continue
        # Named meta-governance witnesses only — see META_GOVERNANCE_FILES for the rationale
        # and the review that rejected the wider subtree ban.
        rel_posix = rel.as_posix()
        if rel_posix in META_GOVERNANCE_FILES or rel_posix.startswith(META_GOVERNANCE_PREFIXES):
            continue
        # Generated inventories, release metadata and capability outputs are derived artifacts,
        # not independent implementation evidence. Scanning them creates self-referential
        # mapping → maturity → benchmark/release cycles and inflates routes/events from SBOMs.
        if "generated" in rel.parts or (rel.parts and rel.parts[0] == "release"):
            continue
        if ".generated." in p.name.lower():
            continue
        yield p


#: Paths that document, certify or gate the system rather than run it. A route, table or
#: event named there is a mention, not an implementation, so it is not read as evidence.
#: Runtime code outside services/ (agents/, shared/, sentinel_hub/, top-level contracts)
#: is not listed here and keeps its evidence.
NON_IMPLEMENTATION_PREFIXES = (
    "docs/",
    "certification/",
    "sahool-brain/",
    "runtime-verification/",
    "skills/",
    "scripts/ci/",
    "scripts/diagnostics/",
    ".github/",
)
NON_IMPLEMENTATION_SUFFIXES = (".md", ".rst", ".txt", ".adoc")


def supplies_implementation_evidence(rel: str) -> bool:
    """Whether routes, tables and events named in this file count as implementation evidence."""
    n = rel.lower()
    if classify(rel) == "governance":
        return False
    return not (
        n.startswith(NON_IMPLEMENTATION_PREFIXES) or n.endswith(NON_IMPLEMENTATION_SUFFIXES)
    )


def classify(rel: str) -> str:
    n = rel.lower()
    name = Path(rel).name.lower()
    if n.startswith("migrations/") or "/migrations/" in n or n.endswith(".sql"):
        return "database"
    if (
        name.startswith("test_")
        or "/tests/" in f"/{n}"
        or n.endswith("_test.dart")
        or n.endswith(".spec.ts")
        or n.endswith(".test.ts")
    ):
        return "tests"
    if (
        n.startswith(("apps/web/", "web/", "frontend/"))
        or "/src/pages/" in n
        or "/src/components/" in n
    ):
        return "web"
    if n.startswith(("apps/mobile/", "mobile/")) or n.endswith(".dart"):
        return "mobile"
    if n.startswith(("services/", "apps/services/")):
        return "backend"
    if "workflow" in n or n.startswith(".github/"):
        return "governance"
    return "other"


def route_items(rel: str, text: str) -> list[str]:
    return [
        f"{m.group(1)} @ {rel}:{text.count(chr(10), 0, m.start()) + 1}"
        for m in ROUTE_RE.finditer(text)
    ]


def db_items(rel: str, text: str) -> list[str]:
    return [
        f"{m.group(1)} @ {rel}:{text.count(chr(10), 0, m.start()) + 1}"
        for m in TABLE_RE.finditer(text)
    ]


def _non_event_literals(
    text: str, *, test_module: bool = False, tree: ast.Module | None = None
) -> set[tuple[int, int]]:
    """Python source positions of schema declarations and diagnostic field labels."""
    if tree is None:
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return set()
    positions = set()
    for node in _walk(tree):
        # Exclude only the specific occurrence. A publish call may legitimately
        # use the same string elsewhere, even on the same line.
        if isinstance(node, ast.keyword) and node.arg == "required_capabilities":
            if isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
                positions.update(
                    (v.lineno, v.col_offset) for v in node.value.elts if isinstance(v, ast.Constant)
                )
        if (
            isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Attribute)
            and node.left.attr == "code"
        ):
            positions.update(
                (v.lineno, v.col_offset) for v in node.comparators if isinstance(v, ast.Constant)
            )
        if test_module and isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "event_type"
                    and isinstance(value, ast.Constant)
                ):
                    positions.add((value.lineno, value.col_offset))
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if not any(isinstance(t, ast.Name) and t.id == "SCHEMA_VERSION" for t in targets):
                continue
            literal = node.value
        elif isinstance(node, ast.Call) and len(node.args) >= 2:
            if not isinstance(node.func, ast.Name) or node.func.id not in {
                "_finite_nonnegative",
                "_aware",
                "_digest",
            }:
                continue
            literal = node.args[1]
            if not isinstance(literal, ast.Constant) or ast.unparse(node.args[0]) != literal.value:
                continue
        else:
            continue
        if isinstance(literal, ast.Constant) and isinstance(literal.value, str):
            positions.add((literal.lineno, literal.col_offset))
    return positions


def event_items(rel: str, text: str, *, tree: ast.Module | None = None) -> list[str]:
    out = []
    ignored = None
    for m in SUBJECT_RE.finditer(text):
        value = m.group(1)
        if any(
            x in value.lower()
            for x in (
                "sahool",
                "field",
                "weather",
                "irrig",
                "decision",
                "task",
                "sensor",
                "crop",
                "soil",
                "imagery",
                "execution",
            )
        ):
            if re.fullmatch(r"v[0-9]+_[a-zA-Z0-9_]+[.]sql", value):
                continue
            line = text.count(chr(10), 0, m.start()) + 1
            if rel.endswith(".py"):
                if ignored is None:
                    ignored = _non_event_literals(text, test_module=is_test_module(rel), tree=tree)
                start = text.rfind(chr(10), 0, m.start()) + 1
                column = len(text[start : m.start()].encode("utf-8"))
                if (line, column) in ignored:
                    continue
            out.append(f"{value} @ {rel}:{line}")
    return out


class _LiteralVocabulary:
    """Compiled literal search with exact independent substring counts.

    Alternation tries prefer the longest literal at each start. All vocabulary
    prefixes of that match are also occurrences; advance by one character to
    retain overlapping starts for *different* terms. Each term then has its own
    non-overlap boundary, exactly the behavior of ``str.count(term)``. No word
    boundaries, token filters, or scoring rules are added.
    """

    def __init__(self, terms: set[str]):
        self.terms = frozenset(terms)
        trie: dict = {}
        for term in sorted(terms):
            if not term:
                raise ValueError("empty literal vocabulary term")
            node = trie
            for char in term:
                node = node.setdefault(char, {})
            node[None] = {}

        def pattern(node: dict) -> str:
            branches = [
                re.escape(char) + pattern(child) for char, child in node.items() if char is not None
            ]
            if None in node:
                branches.append("")  # shorter literal after all its extensions
            return (
                "(?:" + "|".join(branches) + ")"
                if len(branches) > 1
                else (branches[0] if branches else "")
            )

        self.pattern = re.compile(pattern(trie) if terms else r"(?!)")
        self.prefixes = {
            term: tuple(term[:i] for i in range(1, len(term) + 1) if term[:i] in self.terms)
            for term in self.terms
        }

    def matches(self, text: str):
        search = self.pattern.search
        pos = 0
        while match := search(text, pos):
            start = match.start()
            yield start, self.prefixes[match.group()]
            pos = start + 1

    def counts(self, text: str) -> dict[str, int]:
        counts: dict[str, int] = {}
        next_pos: dict[str, int] = {}
        for start, terms in self.matches(text):
            for term in terms:
                if start >= next_pos.get(term, 0):
                    counts[term] = counts.get(term, 0) + 1
                    next_pos[term] = start + len(term)
        return counts

    def present(self, text: str) -> set[str]:
        found: set[str] = set()
        for _, terms in self.matches(text):
            found.update(terms)
        return found


class _FileScoreCache:
    """One file's immutable scoring input; never retains text across files."""

    def __init__(
        self,
        hay: str,
        raw_text: str,
        *,
        terms: _LiteralVocabulary | None = None,
        ids: _LiteralVocabulary | None = None,
    ):
        self.hay = hay
        self.raw_lower = raw_text.lower()
        self.terms = terms
        self.ids = ids
        self.counts = terms.counts(hay) if terms is not None else {}
        self.id_hits = ids.present(self.raw_lower) if ids is not None else set()
        self.contexts: dict[tuple[str, ...], bool] = {}

    def count(self, term: str) -> int:
        if self.terms is not None and term in self.terms.terms:
            return self.counts.get(term, 0)
        if term not in self.counts:
            self.counts[term] = self.hay.count(term)
        return self.counts[term]

    def explicit_id(self, cid: str) -> bool:
        forms = cid.lower(), cid.lower().replace("-", "_")
        if self.ids is not None and all(form in self.ids.terms for form in forms):
            return any(form in self.id_hits for form in forms)
        return any(form in self.raw_lower for form in forms)

    def has_context(self, context: tuple[str, ...]) -> bool:
        if context not in self.contexts:
            self.contexts[context] = _has_context(self.hay, context)
        return self.contexts[context]


def score_blob(
    cid: str,
    cap: dict,
    rel: str,
    hay_path: str,
    hay: str,
    raw_text: str,
    *,
    file_cache: _FileScoreCache | None = None,
) -> tuple[int, list[str]]:
    """Score one file against one capability.

    ``hay`` / ``raw_text`` are the file's *functional* text (see ``scoring_text``); each
    normalized term is weighted once (R1) and contextual terms need their context (R2).
    """
    file_cache = file_cache if file_cache is not None else _FileScoreCache(hay, raw_text)
    hits = []
    score = 0
    terms = _scoring_terms(cid, cap.get("title", {}).get("en", ""))
    # The 8-point threshold asks for corroboration: two distinct terms, a path hit or an
    # explicit ID — one term's content weight saturates at 6. A capability whose whole
    # vocabulary is ONE normalized term (NDMI, NDVI, "scouting") can only be corroborated
    # by repetition, so that term saturates at the threshold instead — reached at six
    # occurrences. Before R1 those capabilities bound at two occurrences only because the
    # title repeated the alias and the same word was scored twice.
    saturation = 8 if len(terms) == 1 else 6
    for t, spellings in terms:
        path_hit = t in hay_path
        count = file_cache.count(t)
        if not path_hit and not count:
            continue
        if t in WORKFLOW_TERMS:
            if not rel.endswith(".py") or not rel.startswith(("services/", "tests/", "tests_v9/")):
                continue
            if not file_cache.has_context(WORKFLOW_TERMS[t]):
                continue
        context = CONTEXTUAL_TERMS.get(t)
        if context and not file_cache.has_context(context):
            continue
        label = spellings[0]
        hit = False
        if path_hit:
            score += 8
            hits.append(f"path:{label}")
            hit = True
        if count:
            score += min(saturation, 2 + count)
            hits.append(f"content:{label}")
            hit = True
        if hit and len(spellings) > 1:
            hits.append("dedup:" + "=".join(spellings))
    # Direct capability ID references are authoritative static links — when they occur in
    # functional text, not in a comment or a test fixture row.
    if file_cache.explicit_id(cid):
        score += 20
        hits.append("explicit_id")
    return score, hits


EVIDENCE_DIMENSIONS = (
    "backend",
    "routes",
    "database",
    "events",
    "web",
    "mobile",
    "tests",
    "governance",
    "other_evidence",
)


EVIDENCE_CAP = 100


def _evidence_source(item: dict) -> str:
    """The file an evidence item names: its ``path``, or ``<what> @ <path>:<line>``."""
    _, at, where = str(item.get("value") or "").rpartition(" @ ")
    return item.get("path") or (where.rsplit(":", 1)[0] if at else where)


def _cap_keeping_sources(full: list) -> list:
    """At most ``EVIDENCE_CAP`` items, in rank order: the best of every source file first.

    A plain cut let the repeats of a few files push a whole file out. The impact gate then no
    longer tied a change of ``event_publish_contracts.yaml`` to INT-002. Every file a plain cut
    keeps is kept here too.
    """
    if len(full) <= EVIDENCE_CAP:
        return full
    seen: set[str] = set()
    best, repeats = [], []
    for index, item in enumerate(full):
        source = _evidence_source(item)
        (repeats if source in seen else best).append(index)
        seen.add(source)
    return [full[i] for i in sorted((best + repeats)[:EVIDENCE_CAP])]


def cap_evidence_dimensions(rec: dict, dedup) -> None:
    """سقف كلّ بُعدٍ مئة، والقصّ **مُعلَنٌ لا صامت**.

    قِيس (CAPABILITY-EVIDENCE-LISTS-TRUNCATE-SILENTLY-01): إضافة ملفَّي اختبار
    أخرجت شاهدَ اختبارٍ قائماً من مصفوفة SAT-003 بلا أثر — وبعد الإعلان ظهر أنّ
    SEC-001.database كان يُسقط 743 شاهداً صامتاً. الترتيب حتميّ (score ثم المسار،
    من dedup)، وأفضلُ شاهدٍ من كلّ ملفٍّ يُحفظ قبل المكرَّر منه، وevidence_truncated يسمّي عدد المحذوف لكلّ بُعدٍ
    قُصّ. السقف نفسه لا يُرفَع هنا (قرار baseline مستقلّ)."""
    truncated: dict[str, int] = {}
    for k in EVIDENCE_DIMENSIONS:
        full = dedup(rec[k], "value")
        rec[k] = _cap_keeping_sources(full)
        if len(full) > EVIDENCE_CAP:
            truncated[k] = len(full) - EVIDENCE_CAP
    if truncated:
        rec["evidence_truncated"] = truncated


def _scanning_context(by_id: dict[str, dict]):
    terms = _LiteralVocabulary(
        {
            term
            for cid, cap in by_id.items()
            for term, _ in _scoring_terms(cid, cap.get("title", {}).get("en", ""))
        }
    )
    ids = _LiteralVocabulary(
        {form for cid in by_id for form in (cid.lower(), cid.lower().replace("-", "_"))}
    )
    term_owners: dict[str, set[str]] = {}
    id_owners: dict[str, set[str]] = {}
    for cid, cap in by_id.items():
        for term, _ in _scoring_terms(cid, cap.get("title", {}).get("en", "")):
            term_owners.setdefault(term, set()).add(cid)
        for form in (cid.lower(), cid.lower().replace("-", "_")):
            id_owners.setdefault(form, set()).add(cid)
    return terms, ids, term_owners, id_owners


def _scan_one(p: Path, index: _RepoIndex, by_id: dict[str, dict], context):
    terms, ids, term_owners, id_owners = context
    rel = p.relative_to(ROOT).as_posix()
    kind = classify(rel)
    try:
        text = p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return rel, kind, None, None, [], [], [], []
    tree = None
    if rel.endswith(".py"):
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            pass  # Existing consumer-specific parse fallback is preserved.
    relations = (
        extract_test_dependencies(rel, text, index, tree=tree) if is_test_module(rel) else None
    )
    scored = []
    reading = scoring_text(rel, text, kind, tree=tree)
    file_cache = _FileScoreCache(reading.hay, reading.id_text, terms=terms, ids=ids)
    candidates: set[str] = set()
    for term in file_cache.counts.keys() | terms.present(reading.hay_path):
        candidates.update(term_owners[term])
    for form in file_cache.id_hits:
        candidates.update(id_owners[form])
    # A capability with neither a content/path term nor an explicit ID is
    # necessarily scored zero. All other candidates still use score_blob,
    # including its context checks, weights, tie-breaking and thresholds.
    for cid in candidates:
        score, hits = score_blob(
            cid,
            by_id[cid],
            rel,
            reading.hay_path,
            reading.hay,
            reading.id_text,
            file_cache=file_cache,
        )
        if score >= 8:
            scored.append((score, cid, hits))
    scored.sort(reverse=True)
    selected = [x for x in scored if x[0] >= max(8, scored[0][0] - 3)][:4] if scored else []
    # Signals depend only on this file, not on the selected capability score.
    implementation = bool(selected) and supplies_implementation_evidence(rel)
    return (
        rel,
        kind,
        reading.reading,
        relations,
        selected,
        route_items(rel, text) if implementation else [],
        db_items(rel, text) if implementation else [],
        event_items(rel, text, tree=tree) if implementation else [],
    )


_worker_index = None
_worker_caps = None
_worker_context = None


def _init_scan(root, index, caps):
    global ROOT, _worker_index, _worker_caps, _worker_context
    ROOT = root
    _worker_index = index
    _worker_caps = caps
    _worker_context = _scanning_context(caps)


def _scan_worker(path):
    return _scan_one(path, _worker_index, _worker_caps, _worker_context)


def _scan_files(files, index, caps, workers):
    if workers == 1:
        context = _scanning_context(caps)
        yield from (_scan_one(p, index, caps, context) for p in files)
        return
    # Workers have independent file-local ASTs and caches. The parent preserves
    # tracked-file order, is the sole reducer and output writer. Batches bound
    # outstanding work and results; spawn avoids inheriting parent process state.
    with ProcessPoolExecutor(
        max_workers=workers,
        mp_context=multiprocessing.get_context("spawn"),
        initializer=_init_scan,
        initargs=(ROOT, index, caps),
    ) as pool:
        for i in range(0, len(files), 512):
            yield from pool.map(_scan_worker, files[i : i + 512], chunksize=4)


def build(*, workers: int = 1) -> dict:
    caps = load_registry()
    by_id = {c["id"]: c for c in caps}
    maps = {
        cid: {
            "capability_id": cid,
            "domain": c["domain"],
            "title": c["title"]["en"],
            "backend": [],
            "routes": [],
            "database": [],
            "events": [],
            "web": [],
            "mobile": [],
            "tests": [],
            "governance": [],
            "other_evidence": [],
            "ambiguous": [],
            "static_evidence_only": True,
            "runtime_verified": False,
            "production_certified": False,
        }
        for cid, c in by_id.items()
    }
    unmapped = []
    ambiguous = []
    inventory = Counter()
    readings = Counter()
    test_dependencies: list[dict] = []
    bootstrap = ROOT / "conftest.py"
    index = repo_index(
        _tracked_files(),
        bootstrap=bootstrap.read_text(encoding="utf-8") if bootstrap.is_file() else "",
    )
    files = list(iter_files())
    for rel, kind, reading, relations, selected, routes, tables, events in _scan_files(
        files, index, by_id, workers
    ):
        inventory[kind] += 1
        if reading is None:
            continue
        readings[reading] += 1
        if relations is not None:
            test_dependencies.append(relations)
        if not selected:
            if kind in {"backend", "database", "web", "mobile", "tests"}:
                unmapped.append({"path": rel, "kind": kind})
            continue
        if len(selected) > 1:
            ambiguous.append(
                {
                    "path": rel,
                    "kind": kind,
                    "candidates": [
                        {"capability_id": cid, "score": score, "signals": hits}
                        for score, cid, hits in selected
                    ],
                }
            )
        for score, cid, hits in selected:
            rec = {"path": rel, "score": score, "signals": hits}
            target = maps[cid]
            if kind == "backend":
                target["backend"].append(rec)
            elif kind == "web":
                target["web"].append(rec)
            elif kind == "mobile":
                target["mobile"].append(rec)
            elif kind == "tests":
                target["tests"].append(rec)
            elif kind == "governance":
                target["governance"].append(rec)
            elif kind == "database":
                target["database"].append(rec)
            else:
                target["other_evidence"].append(rec)
            # Routes, tables and events are implementation evidence: a plan, doc, evidence
            # file or CI gate that names a schema id or a route documents or checks it; it
            # does not implement it.
            for r in routes:
                target["routes"].append({"value": r, "score": score})
            for d in tables:
                target["database"].append({"value": d, "score": score})
            for e in events:
                target["events"].append({"value": e, "score": score})

    def dedup(items, key):
        best = {}
        for x in items:
            k = x.get(key) or x.get("path") or x.get("value")
            if k not in best or x.get("score", 0) > best[k].get("score", 0):
                best[k] = x
        return sorted(
            best.values(),
            key=lambda x: (
                -x.get("score", 0),
                x.get(key) or x.get("path") or x.get("value"),
            ),
        )

    mapped = 0
    fully = 0
    for rec in maps.values():
        cap_evidence_dimensions(rec, dedup)
        rec["evidence_counts"] = {k: len(rec[k]) for k in EVIDENCE_DIMENSIONS}
        # HONESTY INVARIANT (raw scanner): ``mapped`` is decided by the SPECIFIC
        # implementation dimensions ONLY. ``governance`` and ``other_evidence`` are
        # catch-all buckets — bare capability-ID mentions in narrative/self-reference
        # or generated/governance files — and MUST NEVER promote a capability on their
        # own; otherwise a stray ID mention would falsely map a pure scaffold. This
        # matches the authoritative management engine's specific-dimension rule and
        # makes raw-scanner ``mapped`` an honest LOWER BOUND (⊆ management ``mapped``).
        # The management engine additionally credits registry-declared on-disk evidence
        # the scanner cannot attribute, so it — not this raw artifact — is the sole
        # authoritative mapped/unmapped state (see ``authoritative`` below).
        rec["coverage_dimensions"] = sum(
            bool(rec[k])
            for k in (
                "backend",
                "routes",
                "database",
                "events",
                "web",
                "mobile",
                "tests",
            )
        )
        rec["mapped"] = rec["coverage_dimensions"] > 0
        if rec["mapped"]:
            mapped += 1
        if rec["coverage_dimensions"] >= 4 and rec["tests"]:
            fully += 1
    return {
        "schema_version": "1.0.0",
        "generated_from": "repository_static_scan",
        "repository_root": ".",
        # This raw scanner artifact is NOT the authoritative mapped/unmapped state. Its
        # ``mapped`` is a specific-dimension LOWER BOUND (⊆ the management matrix). The
        # sole authority is the management engine, which additionally reconciles
        # registry-declared on-disk evidence the scanner cannot attribute. A downstream
        # consumer must read the management dashboard for the canonical state, never this.
        "authoritative": False,
        "authoritative_mapped_state_source": (
            "docs/capability-registry/generated/management/coverage_dashboard.json"
        ),
        "mapped_semantics": "scanner_specific_dimension_evidence_only__lower_bound_of_management",
        "constraints": {
            "runtime_claims": False,
            "production_certification": False,
            "automatic_maturity_upgrade": False,
        },
        "summary": {
            "capabilities_total": len(maps),
            "capabilities_mapped": mapped,
            "capabilities_unmapped": len(maps) - mapped,
            "capabilities_multidimensional": fully,
            "files_scanned": len(files),
            "files_by_kind": dict(sorted(inventory.items())),
            "unmapped_artifacts": len(unmapped),
            "ambiguous_artifacts": len(ambiguous),
            "files_by_reading": dict(sorted(readings.items())),
            "test_dependency_files": len(test_dependencies),
            "test_dependency_edges": sum(len(t["edges"]) for t in test_dependencies),
            "test_dependency_bounded_files": sum(t["bounded"] for t in test_dependencies),
            "test_dependency_unresolved_relations": sum(
                len(t["unresolved"]) for t in test_dependencies
            ),
        },
        "capabilities": [maps[k] for k in sorted(maps)],
        "unmapped_artifacts": sorted(unmapped, key=lambda x: x["path"]),
        "ambiguous_artifacts": sorted(ambiguous, key=lambda x: x["path"]),
        # Proven static test → source relations (R3). Not capability evidence and never
        # counted in ``mapped``/``coverage_dimensions``: the impact engine folds them
        # into test selection (``pr_capability_impact_gate.build_snapshot``).
        "test_dependencies_semantics": (
            "static_import_source_read_loader_edges__unresolved_dynamic_relations_explicit"
        ),
        "test_dependencies": sorted(test_dependencies, key=lambda x: x["test"]),
    }


def write_outputs(data: dict, out: Path = OUT) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "capability_mapping.json").write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    with (out / "capability_mapping.csv").open("w", newline="", encoding="utf-8") as f:
        fields = [
            "capability_id",
            "domain",
            "title",
            "mapped",
            "coverage_dimensions",
            "backend",
            "routes",
            "database",
            "events",
            "web",
            "mobile",
            "tests",
            "governance",
        ]
        w = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        w.writeheader()
        for c in data["capabilities"]:
            w.writerow(
                {
                    "capability_id": c["capability_id"],
                    "domain": c["domain"],
                    "title": c["title"],
                    "mapped": c["mapped"],
                    "coverage_dimensions": c["coverage_dimensions"],
                    **{k: len(c[k]) for k in fields[5:]},
                }
            )
    (out / "unmapped_artifacts.json").write_text(
        json.dumps(data["unmapped_artifacts"], indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (out / "ambiguous_artifacts.json").write_text(
        json.dumps(data["ambiguous_artifacts"], indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    s = data["summary"]
    lines = [
        "# Capability Mapping — Raw Scanner Candidates (NOT authoritative)",
        "",
        "> Raw static repository scan only. `mapped` here means the scanner found specific",
        "> implementation-dimension evidence (backend/routes/db/events/web/mobile/tests) — an honest",
        "> LOWER BOUND. The AUTHORITATIVE mapped/unmapped state is the management matrix",
        "> (`docs/capability-registry/generated/management/coverage_dashboard.json`), which also",
        "> credits registry-declared on-disk evidence this scanner cannot attribute. `governance` and",
        "> `other_evidence` are reported but never promote a capability. This report does not assert",
        "> runtime verification or production certification.",
        "",
        f"- Capabilities: **{s['capabilities_total']}**",
        f"- Mapped: **{s['capabilities_mapped']}**",
        f"- Unmapped: **{s['capabilities_unmapped']}**",
        f"- Multi-dimensional mappings: **{s['capabilities_multidimensional']}**",
        f"- Files scanned: **{s['files_scanned']}**",
        f"- Ambiguous artifacts queued: **{s['ambiguous_artifacts']}**",
        f"- Unmapped artifacts queued: **{s['unmapped_artifacts']}**",
        "",
        "## Capability coverage",
        "",
        "| ID | Domain | Backend | Routes | DB | Events | Web | Mobile | Tests | Dimensions |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for c in data["capabilities"]:
        lines.append(
            f"| {c['capability_id']} | {c['domain']} | {len(c['backend'])} | {len(c['routes'])} | {len(c['database'])} | {len(c['events'])} | {len(c['web'])} | {len(c['mobile'])} | {len(c['tests'])} | {c['coverage_dimensions']} |"
        )
    (out / "CAPABILITY_MAPPING_REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    manifest = {}
    for name in (
        "capability_mapping.json",
        "capability_mapping.csv",
        "unmapped_artifacts.json",
        "ambiguous_artifacts.json",
        "CAPABILITY_MAPPING_REPORT.md",
    ):
        manifest[name] = hashlib.sha256((out / name).read_bytes()).hexdigest()
    (out / "mapping_manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def check_outputs(data: dict) -> bool:
    names = (
        "capability_mapping.json",
        "capability_mapping.csv",
        "unmapped_artifacts.json",
        "ambiguous_artifacts.json",
        "CAPABILITY_MAPPING_REPORT.md",
        "mapping_manifest.json",
    )
    with tempfile.TemporaryDirectory(prefix="sahool-capability-mapping-check-") as tmp:
        candidate = Path(tmp)
        write_outputs(data, candidate)
        drifting = [
            name
            for name in names
            if not (OUT / name).exists()
            or (OUT / name).read_bytes() != (candidate / name).read_bytes()
        ]
    if not drifting:
        return True
    print(
        "capability mapping generated-artifact drift: " + ", ".join(drifting),
        file=sys.stderr,
    )
    return False


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--generate", action="store_true")
    p.add_argument("--check", action="store_true")
    a = p.parse_args(argv)
    if not REGISTRY.exists():
        print(
            "canonical capability registry missing; run capability_registry_v1.py --generate",
            file=sys.stderr,
        )
        return 2
    # Bound CLI workers by host affinity. Imported build() stays serial by default.
    available = (
        len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    )
    data = build(workers=min(4, available))
    if a.check:
        if not check_outputs(data):
            print(
                "capability mapping drift; run capability_mapping_engine.py --generate",
                file=sys.stderr,
            )
            return 1
    else:
        write_outputs(data)
    s = data["summary"]
    print(
        f"capability_mapping_ok mapped={s['capabilities_mapped']}/{s['capabilities_total']} files={s['files_scanned']} ambiguous={s['ambiguous_artifacts']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
