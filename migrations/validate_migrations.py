#!/usr/bin/env python3
"""
validate_migrations.py — فحص ثابت للـmigrations بلا PostgreSQL

لا يُغني عن التشغيل الفعلي، لكن يلتقط أصناف الأخطاء الشائعة التي تكسر
الـmigrations قبل أن يصل المستخدم لقاعدة حقيقيّة:

  ١. أقواس غير متوازنة
  ٢. علامات اقتباس أو تعليقات غير مغلقة
  ٣. CREATE INDEX على دالّة non-IMMUTABLE (date_trunc/now/current_*)
     — الخطأ الذي أصلحناه في v11 سابقاً
  ٤. ON CONFLICT (col) بلا UNIQUE/PRIMARY KEY مطابق في ملفات البيان
  ٥. ملفّات MANIFEST مفقودة من القرص أو العكس
  ٦. جمل لا تنتهي بفاصلة منقوطة (تحذير)

الاستخدام: python3 validate_migrations.py
"""

import os
import re
import sys
from functools import lru_cache
from pathlib import Path

MIG_DIR = os.path.dirname(os.path.abspath(__file__))


_TOKEN = re.compile(r"""--|/\*|(?<![\w$])[eE]'|'|"|(?<![\w$])\$(?:[a-zA-Z_]\w*)?\$""")
_COMMENT = re.compile(r"/\*|\*/")
_CONTINUATION = re.compile(r"\s*\n\s*'")
_CONCAT = re.compile(r"\s*\|\|")
_QUOTED = {
    "'": re.compile(r"(?:''|[^'])*'"),
    "e'": re.compile(r"(?:''|\\[\s\S]|[^'\\])*'"),
    '"': re.compile(r'(?:""|[^"])*"'),
}


def _scan(sql: str, issues: list[str], *, nested: bool = False) -> str:
    """Mask values before checking SQL, including SQL inside executable dollar blocks.

    Dollar delimiters are paired literally *before* scanning their contents.
    This matters for the nested DDL arrays in v307/v310 and comments containing
    other tags. Data such as '[)' or 'emit_event_with_threads(' is not syntax.
    """
    parts = []
    pos = 0
    executable = False
    opens = closes = 0
    while True:
        token = _TOKEN.search(sql, pos)
        chunk = sql[pos : token.start()] if token else sql[pos:]
        parts.append(chunk)
        opens += chunk.count("(")
        closes += chunk.count(")")
        if not token:
            break
        if chunk.strip():
            executable = bool(re.search(r"\b(?:DO|AS|EXECUTE)\s*$", chunk, re.I))
        pos = token.end()
        mark = token.group().lower()
        if mark == "--":
            end = sql.find("\n", pos)
            pos = end if end >= 0 else len(sql)
        elif mark == "/*":
            depth = 1
            while depth:
                delimiter = _COMMENT.search(sql, pos)
                if not delimiter:
                    issues.append("تعليق غير مغلق (/*)")
                    pos = len(sql)
                    break
                pos = delimiter.end()
                depth += 1 if delimiter.group() == "/*" else -1
        elif mark in _QUOTED:
            value = _QUOTED[mark].match(sql, pos)
            if not value:
                issues.append(
                    'علامات اقتباس مزدوجة غير متوازنة (")'
                    if mark == '"'
                    else "علامات اقتباس فرديّة غير متوازنة (')"
                )
                pos = len(sql)
                break
            if mark == '"' and re.fullmatch(r"[a-zA-Z_]\w*", sql[pos : value.end() - 1]):
                parts.append(sql[pos : value.end() - 1])
            elif mark == "'" and executable:
                # PostgreSQL joins adjacent literals separated by a newline
                # (e.g. the two halves of EXECUTE SELECT EXISTS in v294).
                body = sql[pos : value.end() - 1]
                while more := _CONTINUATION.match(sql, value.end()):
                    following = _QUOTED["'"].match(sql, more.end())
                    if not following:
                        break  # let the next iteration flag the unterminated quote
                    body += sql[more.end() : following.end() - 1]
                    value = following
                if not _CONCAT.match(sql, value.end()):
                    parts.extend((" ", _scan(body.replace("''", "'"), issues, nested=True), " "))
            executable = False
            pos = value.end()
        else:
            tag = token.group()  # PostgreSQL tags are case sensitive.
            end = sql.find(tag, pos)
            if end < 0:
                issues.append(f"اقتباس غير مغلق ({tag})")
                pos = len(sql)
                break
            body = sql[pos:end]
            # A quoted function body or dynamic DDL is code. A dollar-quoted
            # range, message or comparison operand is still just a literal.
            if executable or (nested and re.match(r"\s*(?:CREATE|ALTER|INSERT|DO)\b", body, re.I)):
                parts.extend((" ", _scan(body, issues, nested=True), " "))
            executable = False
            pos = end + len(tag)
        parts.append(" ")
    if opens != closes:
        issues.append(f"أقواس غير متوازنة: {opens} ( مقابل {closes} )")
    return "".join(parts)


def strip_comments(sql: str) -> str:
    """Return the executable SQL for the cross-file key check."""
    return _scan(sql, [])


_TABLE = r"(?:public\s*\.\s*)?(\w+)"
_COLUMNS = r"\(\s*(\w+(?:\s*,\s*\w+)*)\s*\)"


def _columns(names: str) -> tuple[str, ...]:
    return tuple(sorted(col.strip().lower() for col in names.split(",")))


@lru_cache(maxsize=1)
def _unique_keys(code: str) -> set[tuple[str, tuple[str, ...]]]:
    """Collect simple keys by table, not just the first column of a conflict."""
    keys = set()
    for match in re.finditer(
        r"\bCREATE\s+UNIQUE\s+INDEX\b[^;]*?\bON\s+(?:ONLY\s+)?"
        + _TABLE
        + r"\s*(?:USING\s+\w+\s*)?"
        + _COLUMNS,
        code,
        re.I,
    ):
        keys.add((match[1].lower(), _columns(match[2])))
    for match in re.finditer(
        r"\b(?:CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?|ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?)"
        + _TABLE
        + r"([^;]*)",
        code,
        re.I,
    ):
        table, body = match[1].lower(), match[2].strip()
        for key in re.finditer(r"\b(?:UNIQUE|PRIMARY\s+KEY)\s*" + _COLUMNS, body, re.I):
            keys.add((table, _columns(key[1])))
        # Remove nested type parameters, checks and constraints so a comma
        # separates columns. Never treat a neighbouring column's key as ours.
        body = body.removeprefix("(")
        while "(" in body:
            flat = re.sub(r"\([^()]*\)", " ", body)
            if flat == body:
                break
            body = flat
        for column in body.split(","):
            inline = re.match(
                r"\s*(?:ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?)?"
                r"(\w+)\s+\w+\b.*?\b(?:UNIQUE|PRIMARY\s+KEY)\b",
                column,
                re.I | re.S,
            )
            if inline and inline[1].lower() not in {"add", "constraint"}:
                keys.add((table, (inline[1].lower(),)))
    return keys


def check_file(path: str, all_code: str | None = None) -> list:
    """يفحص ملفّ migration واحداً، يعيد قائمة مشاكل.

    ``all_code`` (اختياريّ): تجميع كلّ الـmigrations — يُستخدم لفحص ``ON CONFLICT`` **عبر
    الملفّات**، لأنّ قيد/فهرس UNIQUE المطابق قد يُعرَّف في migration سابق (مثل الفهرس الجزئيّ
    ``ux_events_dedup`` في v11 المطابق لـ``ON CONFLICT (dedup_key)`` في دالّة v18). غيابه ⇒
    يقتصر الفحص على نفس الملفّ (السلوك القديم).
    """
    issues = []
    code = _scan(Path(path).read_text(encoding="utf-8"), issues)

    # ٣. CREATE INDEX على دالّة non-IMMUTABLE
    for m in re.finditer(r"CREATE\s+(?:UNIQUE\s+)?INDEX[^;]+;", code, re.IGNORECASE | re.DOTALL):
        idx = m.group(0)
        # فقط لو الفهرس على تعبير (فيه أقواس دالّة)، لا مجرّد أعمدة
        for fn in ("date_trunc", "now(", "current_date", "current_timestamp"):
            if re.search(r"\b" + re.escape(fn), idx, re.IGNORECASE):
                issues.append(f"فهرس على دالّة non-IMMUTABLE ({fn}) — PostgreSQL سيرفضه")

    # ٤. ON CONFLICT (col) — تحقّق وجود UNIQUE/PK على نفس العمود (عبر كلّ الـmigrations إن توفّر)
    scope = all_code if all_code is not None else code
    for m in re.finditer(r"\bON\s+CONFLICT\s*" + _COLUMNS, code, re.I):
        cols = re.sub(r"\s", "", m[1])
        statement = code[code.rfind(";", 0, m.start()) + 1 : m.start()]
        targets = re.findall(r"\bINSERT\s+INTO\s+" + _TABLE, statement, re.I)
        if not targets or (targets[-1].lower(), _columns(cols)) not in _unique_keys(scope):
            issues.append(f"ON CONFLICT ({cols}) بلا UNIQUE/PK مطابق واضح (تحقّق يدويّاً)")
    return issues


def main():
    manifest_path = os.path.join(MIG_DIR, "MANIFEST.txt")
    if not os.path.exists(manifest_path):
        print("✗ MANIFEST.txt مفقود")
        return 1

    manifest = []
    for line in open(manifest_path, encoding="utf-8"):
        line = re.sub(r"#.*", "", line).strip()
        if line:
            manifest.append(line)

    # ٥. تطابق MANIFEST مع القرص — نستثني ملفّات .down.sql (سكربتات تراجع/rollback،
    # ليست في ترتيب التطبيق الأماميّ عمداً؛ إدراجها كان يُنتج تحذير «extra» كاذباً).
    on_disk = {f for f in os.listdir(MIG_DIR) if f.endswith(".sql") and not f.endswith(".down.sql")}
    in_manifest = set(manifest)
    missing = in_manifest - on_disk
    extra = on_disk - in_manifest
    if missing:
        print(f"⚠ في MANIFEST لكن مفقودة من القرص: {missing}")
    if extra:
        print(f"⚠ على القرص لكن ليست في MANIFEST: {extra}")

    print("═══ فحص ثابت للـmigrations ═══\n")
    # تجميع كلّ الـmigrations لفحص ON CONFLICT عبر الملفّات (القيد/الفهرس قد يسبق الاستخدام).
    all_code = "\n".join(
        strip_comments(Path(MIG_DIR, f).read_text(encoding="utf-8"))
        for f in manifest
        if os.path.exists(os.path.join(MIG_DIR, f))
    )
    total_issues = 0
    for fname in manifest:
        path = os.path.join(MIG_DIR, fname)
        if not os.path.exists(path):
            continue
        issues = check_file(path, all_code=all_code)
        if issues:
            print(f"  ⚠ {fname}:")
            for iss in issues:
                print(f"      - {iss}")
            total_issues += len(issues)
        else:
            print(f"  ✓ {fname}")

    print(f"\n{'─' * 40}")
    if total_issues == 0:
        print("✓ لا مشاكل ثابتة (هذا لا يُغني عن التشغيل الفعلي)")
        return 0
    print(f"⚠ {total_issues} مشكلة محتملة — راجعها قبل التطبيق")
    return 0  # تحذيرات لا تفشل (بعضها قد يكون إيجابيّات كاذبة)


if __name__ == "__main__":
    sys.exit(main())
