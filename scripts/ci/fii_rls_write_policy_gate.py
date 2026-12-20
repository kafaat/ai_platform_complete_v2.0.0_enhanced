#!/usr/bin/env python3
"""FII Safety Increment 1C: reject unsafe tenant-write RLS patterns.

This is a static ratchet, not a substitute for the live PostgreSQL integration test.
It scans migrations that define tenant RLS and fails on explicit missing-context bypasses,
on a trivially-true WITH CHECK in any spelling, and on an UPDATE or ALL policy (ALL is the
default command) whose USING is trivially true and that has no WITH CHECK: PostgreSQL then uses
USING as the check, so the write is unconditional. Comments, string literals and quoted
identifiers cannot hide either (ADR-0040 amendment, #1887).
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

UNSAFE = {
    "missing-context OR bypass": re.compile(
        r"NULLIF\s*\(\s*current_setting\s*\([^)]*app\.current_tenant[^)]*true[^)]*\)\s*,\s*''\s*\)\s+IS\s+NULL\s+OR",
        re.I | re.S,
    ),
    "raw current_tenant IS NULL OR": re.compile(r"current_tenant[^;\n]{0,160}IS\s+NULL\s+OR", re.I),
}

# A conservative normaliser for trivially-true policy expressions, not a SQL parser. Comments are
# blanked and the contents of string literals and quoted identifiers are masked before any
# structure is read, so a ';', ')', 'or' or 'for' inside them changes nothing. It sees through
# case, whitespace, redundant parentheses, a top-level OR with one trivially-true disjunct, NOT,
# boolean casts, PostgreSQL's quoted boolean spellings, X = X for trivially-true, -false or equal
# integer operands. Anything it does not recognise is treated as a real condition; the live
# PostgreSQL test stays the authority. Dollar-quoted bodies are read as SQL (DO blocks).
# Structure is matched with re.ASCII: PostgreSQL's whitespace is ASCII, and any character
# past ASCII (a no-break space included) belongs to an identifier, not to a separator.
_WITH_CHECK = re.compile(r"(?<![\w$\u0080-\U0010ffff])with\s+check\s*\(", re.A)
_USING = re.compile(r"(?<![\w$\u0080-\U0010ffff])using\s*\(", re.A)
_CREATE_POLICY = re.compile(
    r"(?<![\w$\u0080-\U0010ffff])create\s+policy(?![\w$\u0080-\U0010ffff])", re.A
)
_IDENT = r'(?:"_*"|[^\s".(;]+)'
_POLICY_HEAD = re.compile(
    rf"create\s+policy\s+{_IDENT}\s+on\s+(?:{_IDENT}\s*\.\s*)?{_IDENT}"
    r"(?:\s+as\s+\w+)?(?:\s+for\s+(all|select|insert|update|delete)\b)?",
    re.A,
)
# PostgreSQL's identifier characters (scan.l ident_cont) and its whitespace (scan.l space).
_IDENT_CHAR = r"[A-Za-z0-9_$\u0080-\U0010ffff]"
_PG_SPACE = " \t\n\r\f"
# boolin trims with C isspace, which also takes vertical tab (bool.c parse_bool_with_len).
_BOOLIN_SPACE = " \t\n\v\f\r"
_OR = re.compile(rf"(?<!{_IDENT_CHAR})or(?!{_IDENT_CHAR})", re.I)
_EQ = re.compile(r"(?<![<>!=:])=(?![=>])")
_NOT = re.compile(rf"not(?!{_IDENT_CHAR})", re.I)
_BOOL_CAST = re.compile(r"(.*?)\s*::\s*bool(?:ean)?", re.S | re.I | re.A)
# PostgreSQL's boolean input: these words, any unique prefix, case and surrounding space ignored.
_TRUE_SPELLINGS = {"t", "tr", "tru", "true", "y", "ye", "yes", "on", "1"}
_FALSE_SPELLINGS = {"f", "fa", "fal", "fals", "false", "n", "no", "of", "off", "0"}


# A dollar-quote tag follows PostgreSQL's identifier lexing: a letter, underscore or any
# character past ASCII first, then those or digits (scan.l ident_start / ident_cont).
_TAG_BODY = r"(?:[A-Za-z_\u0080-\U0010ffff][A-Za-z_0-9\u0080-\U0010ffff]*)?"
_DOLLAR_TAG = re.compile(r"\$" + _TAG_BODY + r"\$")
# A dollar-quoted string right after DO or AS (CREATE FUNCTION ... AS $$) is a SQL body.
_BODY_KEYWORD = re.compile(
    r"(?<![\w$.\u0080-\U0010ffff])(?:do(?:\s+language\s+[\w\"'\u0080-\U0010ffff]+)?|as)\s*\Z",
    re.I | re.A,
)
# Policy text nested deeper than this inside strings is reported instead of read.
_MAX_DEPTH = 8


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _ascii_lower(text: str) -> str:
    """Lower ASCII letters only; same length as ``text``, unlike ``str.lower``."""
    return text.translate(_ASCII_LOWER)


def _ident_char(text: str, at: int) -> bool:
    return at >= 0 and (text[at].isalnum() or text[at] in "_$" or ord(text[at]) >= 0x80)


def _mask(text: str) -> tuple[str, str, list[tuple[int, int, str]]]:
    """Blank comments (``clean``); also mask quoted contents (``masked``). Same length as text.

    Also returns the content spans of string values, which may themselves hold SQL, each with
    its quoting kind (``"single"``, ``"escape"`` for ``E'...'``, or ``"dollar"``).
    """
    clean, masked, literals = list(text), list(text), []
    i, n = 0, len(text)
    while i < n:
        if text.startswith("--", i) or text.startswith("/*", i):
            if text[i] == "-":
                ends = [k for k in (text.find("\n", i), text.find("\r", i)) if k >= 0]
                end = min(ends, default=n)
            else:
                end, level = i + 2, 1
                while end < n and level:
                    if text.startswith("/*", end):
                        level, end = level + 1, end + 2
                    elif text.startswith("*/", end):
                        level, end = level - 1, end + 2
                    else:
                        end += 1
            for k in range(i, end):
                if text[k] not in "\n\r":
                    clean[k] = masked[k] = " "
            i = end
        elif (tag := _DOLLAR_TAG.match(text, i)) and not _ident_char(text, i - 1):
            close = text.find(tag.group(0), tag.end())
            end = n if close < 0 else close
            # Judged on the text with comments blanked, so a comment ending in DO or AS
            # cannot turn a value into a body.
            if _BODY_KEYWORD.search("".join(clean[max(0, i - 200) : i])):
                # A DO or function body is SQL in its own scope: a comment marker inside it
                # ends at the closing tag, so it cannot blank what follows the body.
                inner_clean, inner_masked, inner_literals = _mask(text[tag.end() : end])
                clean[tag.end() : end] = inner_clean
                masked[tag.end() : end] = inner_masked
                literals.extend((a + tag.end(), b + tag.end(), q) for a, b, q in inner_literals)
            else:
                # Any other dollar-quoted string is a value, masked like a quoted literal and
                # re-read as SQL on its own (EXECUTE $q$...$q$).
                for k in range(tag.end(), end):
                    masked[k] = "_"
                literals.append((tag.end(), end, "dollar"))
            i = n if close < 0 else close + len(tag.group(0))
        elif text[i] in "'\"":
            quote, j = text[i], i + 1
            escapes = (
                quote == "'" and text[i - 1 : i] in ("e", "E") and not _ident_char(text, i - 2)
            )
            while j < n and not (text[j] == quote and text[j + 1 : j + 2] != quote):
                j += 2 if text[j] == quote or (escapes and text[j] == "\\") else 1
            for k in range(i + 1, min(j, n)):
                masked[k] = "_"
            if quote == "'":
                literals.append((i + 1, min(j, n), "escape" if escapes else "single"))
            i = j + 1
        else:
            i += 1
    return "".join(clean), "".join(masked), literals


def _close(masked: str, open_at: int) -> int | None:
    """Index of the parenthesis that closes the one at ``open_at`` in masked text."""
    depth = 0
    for i in range(open_at, len(masked)):
        if masked[i] == "(":
            depth += 1
        elif masked[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    return None


def _split_top(masked: str, sep: re.Pattern[str]) -> list[tuple[int, int]]:
    spans, depth, start = [], 0, 0
    for i, ch in enumerate(masked):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and i >= start and (m := sep.match(masked, i)):
            spans.append((start, i))
            start = m.end()
    spans.append((start, len(masked)))
    return spans


def _truth(expr: str) -> bool | None:
    """True or False when ``expr`` is trivially so, None for a real condition."""
    clean, masked, _ = _mask(expr)
    masked = _ascii_lower(masked)
    lo, hi = 0, len(clean)
    while True:
        while lo < hi and masked[lo] in _PG_SPACE:
            lo += 1
        while hi > lo and masked[hi - 1] in _PG_SPACE:
            hi -= 1
        if masked[lo:hi].startswith("(") and _close(masked, lo) == hi - 1:
            lo, hi = lo + 1, hi - 1
        else:
            break
    clean, masked = clean[lo:hi], masked[lo:hi]
    disjuncts = _split_top(masked, _OR)
    if len(disjuncts) > 1:
        values = [_truth(clean[a:b]) for a, b in disjuncts]
        return True if True in values else (False if all(v is False for v in values) else None)
    if m := _NOT.match(masked):
        value = _truth(clean[m.end() :])
        return None if value is None else not value
    sides = _split_top(masked, _EQ)
    if len(sides) == 2:
        left, right = (clean[a:b] for a, b in sides)
        if (verdict := _compare_literals(left, right)) is not _NOT_LITERALS:
            return verdict
        if (value := _truth(left)) is not None and value == _truth(right):
            return True
        if _integer(left) is not None and _integer(left) == _integer(right):
            return True
        if (word := _string(left)) is not None and word == _string(right):
            return True
        return None
    if _NULL_IS_NULL.fullmatch(_ascii_lower(clean)):
        return True
    if (m := _NOT_NULL.fullmatch(masked)) and _constant(clean[: m.end(1)]):
        return True
    if m := _BOOL_CAST.fullmatch(masked):
        inner = clean[: m.end(1)]
        number = _integer(inner)
        return bool(number) if number is not None else _truth(inner)
    if masked in ("true", "false"):
        return masked == "true"
    if (word := _string(clean)) is not None:
        word = _ascii_lower(word).strip(_BOOLIN_SPACE)
        if word in _TRUE_SPELLINGS:
            return True
        if word in _FALSE_SPELLINGS:
            return False
    return None


_NULL_IS_NULL = re.compile(
    r"\(*\s*null\s*(?:\)*\s*::\s*[\w\"\u0080-\U0010ffff]+(?:\s*\[\s*\])?)?\s*\)*\s*"
    r"(?:\bis\s+null|isnull)",
    re.S | re.A,
)
_NOT_NULL = re.compile(r"(.*?)\s*(?:\bis\s+not\s+null|\bnotnull)", re.S | re.A)
# Quoted pieces separated by whitespace that holds a newline are one literal (scan.l
# quotecontinue); N'' is the same literal typed bpchar, whose comparison ignores trailing spaces.
_PLAIN_PIECE = r"'(?:[^']|'')*'"
_E_PIECE = r"'(?:[^'\\]|''|\\.)*'"
_CONTINUE = r"[ \t\f]*[\n\r][ \t\n\r\f]*"
_STRING = re.compile(rf"(n?)({_PLAIN_PIECE}(?:{_CONTINUE}{_PLAIN_PIECE})*)", re.S | re.I)
_E_STRING = re.compile(rf"e({_E_PIECE}(?:{_CONTINUE}{_E_PIECE})*)", re.S | re.I)
_COLLATE = re.compile(
    r'(.*?)\s*\bcollate\s+(?:"(?:[^"]|"")*"|[A-Za-z_][\w$]*)'
    r'(?:\s*\.\s*(?:"(?:[^"]|"")*"|[A-Za-z_][\w$]*))?',
    re.S | re.I | re.A,
)
# A cast to an unbounded text type keeps a literal's value; bpchar also ignores trailing spaces.
_TEXT_CAST = re.compile(
    r"(.*?)\s*::\s*(?:(?:pg_catalog\s*\.\s*)?(text|varchar|bpchar)|character\s+varying)",
    re.S | re.I | re.A,
)
_E_ESCAPE = re.compile(
    r"''|\\(?:x[0-9a-fA-F]{1,2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|[0-7]{1,3}|.)", re.S
)
_E_SIMPLE = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_DOLLAR_STRING = re.compile(r"(\$" + _TAG_BODY + r"\$)(.*)\1", re.S)


def _unescape_e_string(content: str) -> str:
    """E'' content as PostgreSQL reads it: octal and hex escapes are bytes of the UTF-8 text."""
    out = bytearray()
    pos = 0
    for m in _E_ESCAPE.finditer(content):
        out += content[pos : m.start()].encode("utf-8", "surrogatepass")
        pos = m.end()
        tok = m.group(0)
        esc = tok[1:]
        if tok == "''":
            out += b"'"
        elif esc in _E_SIMPLE:
            out += _E_SIMPLE[esc].encode()
        elif esc[0] == "x" and len(esc) > 1:
            out.append(int(esc[1:], 16) & 0xFF)
        elif esc[0] in ("u", "U") and len(esc) > 1:
            code = int(esc[1:], 16)
            ch = chr(code) if 0 <= code <= 0x10FFFF else esc
            out += ch.encode("utf-8", "surrogatepass")
        elif esc[0] in "01234567":
            out.append(int(esc, 8) & 0xFF)
        else:
            out += esc.encode("utf-8", "surrogatepass")
    out += content[pos:].encode("utf-8", "surrogatepass")
    return out.decode("utf-8", "replace")


def _literal(expr: str) -> tuple[str, bool] | None:
    """The value of a quoted, N'', E'' or dollar-quoted literal and whether it is bpchar."""
    text = expr.strip()
    while text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    if m := _STRING.fullmatch(text):
        pieces = re.findall(_PLAIN_PIECE, m.group(2), re.S)
        return "".join(p[1:-1].replace("''", "'") for p in pieces), bool(m.group(1))
    if m := _E_STRING.fullmatch(text):
        pieces = re.findall(_E_PIECE, m.group(1), re.S)
        return "".join(_unescape_e_string(p[1:-1]) for p in pieces), False
    if m := _DOLLAR_STRING.fullmatch(text):
        tag, content = m.group(1), m.group(2)
        return None if tag in content else (content, False)
    return None


def _string(expr: str) -> str | None:
    """The value of a quoted, N'', E'' or dollar-quoted string literal, else None."""
    found = _literal(expr)
    return None if found is None else found[0]


_NOT_LITERALS = object()


def _compare_literals(left: str, right: str) -> object:
    """``left = right`` for two literals: True, False, None when unknown, else _NOT_LITERALS.

    Casts apply innermost first, as PostgreSQL evaluates them: bpchar cast to text or
    varchar drops its trailing spaces, and the outermost type is the one compared. bpchar
    against text compares as text; against varchar, bpchar or an untyped literal it
    compares as bpchar, without trailing spaces. An explicit COLLATE may be
    nondeterministic and a bpchar comparison stays as cautious as before, so a difference
    under either is unknown rather than false; equal values are true.
    """
    sides = []
    collated = False
    for side in (left, right):
        found, casts = _literal(side), []
        text = side
        while found is None:
            text = text.strip()
            while text.startswith("(") and text.endswith(")"):
                text = text[1:-1].strip()
            if m := _COLLATE.fullmatch(text):
                collated = True
            elif m := _TEXT_CAST.fullmatch(text):
                casts.append((m.group(2) or "varchar").lower())
            else:
                return _NOT_LITERALS
            text = m.group(1)
            found = _literal(text)
        value, kind = found[0], "bpchar" if found[1] else "unknown"
        for cast in reversed(casts):
            if cast != "bpchar" and kind == "bpchar":
                value = value.rstrip(" ")
            kind = cast
        sides.append((value, kind))
    (a, a_kind), (b, b_kind) = sides
    # bpchar = text resolves to text; bpchar = varchar, bpchar or an untyped literal to bpchar.
    bpchar_compare = "bpchar" in (a_kind, b_kind) and "text" not in (a_kind, b_kind)
    if bpchar_compare or a_kind == "bpchar":
        a = a.rstrip(" ")
    if bpchar_compare or b_kind == "bpchar":
        b = b.rstrip(" ")
    if a == b:
        return True
    return None if collated or bpchar_compare else False


def _constant(expr: str) -> bool:
    """A literal that is never NULL: a string, an integer, true or false."""
    text = expr.strip()
    while text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    return (
        _string(text) is not None
        or _is_ascii_integer(text)
        or _ascii_lower(text) in ("true", "false")
    )


def _integer(expr: str) -> int | None:
    clean, masked, _ = _mask(expr)
    text = clean.strip()
    while text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    return int(text) if _is_ascii_integer(text) else None


def _is_ascii_integer(text: str) -> bool:
    """Digits as PostgreSQL lexes an integer: ASCII only ('²' is not a digit to it)."""
    return text.isascii() and text.isdigit()


def trivially_true(expr: str) -> bool:
    return _truth(expr) is True


def _clause(clean: str, masked: str, m: re.Match[str]) -> str | None:
    end = _close(masked, m.end() - 1)
    return None if end is None else clean[m.end() : end]


def unconditional_writes(text: str, depth: int = 0) -> list[str]:
    """Labels for every unconditional write the policy text grants."""
    clean, masked, literals = _mask(text)
    masked = _ascii_lower(masked)
    labels = []
    if any(
        (expr := _clause(clean, masked, m)) is not None and trivially_true(expr)
        for m in _WITH_CHECK.finditer(masked)
    ):
        labels.append("unconditional WITH CHECK")
    for m in _CREATE_POLICY.finditer(masked):
        end = masked.find(";", m.start())
        end = len(masked) if end < 0 else end
        statement = masked[m.start() : end]
        if _WITH_CHECK.search(statement):
            continue
        using = _USING.search(statement)
        if using is None:
            continue
        expr = _clause(clean[m.start() : end], statement, using)
        if expr is None or not trivially_true(expr):
            continue
        head = _POLICY_HEAD.match(statement)
        command = head.group(1) if head else None
        if command is None or command in {"all", "update", "delete"}:
            labels.append("unconditional USING without WITH CHECK on a write policy")
            break
    # Policies built as strings (EXECUTE '...' or format('...')) are SQL too.
    for start, stop, quote_kind in literals:
        body = text[start:stop]
        if quote_kind == "single":
            body = body.replace("''", "'")
        elif quote_kind == "escape":
            body = _unescape_e_string(body)
        if not re.search(r"\b(?:policy|check)\b", body, re.I):
            continue
        if depth >= _MAX_DEPTH:
            label = "policy text nested too deep to analyse"
            labels += [label] if label not in labels else []
            continue
        labels += [x for x in unconditional_writes(body, depth + 1) if x not in labels]
    return labels


# Ratchet scope: NEW migrations only (> BASELINE_MAX). Historical migrations are
# shipped, immutable, and superseded at runtime by the forward fail-closed
# migrations below (which DROP+CREATE their tenant_isolation policy after them in
# MANIFEST order). We deliberately do NOT scan the historical files — editing them
# would rewrite shipped history and drift the release checksums; their runtime
# posture is proven fail-closed by the live PostgreSQL integration test, not here.
BASELINE_MAX = 191
TARGETS = {
    "v192_fii_rls_write_fail_closed.sql",
    "v194_fii_chemical_chain_rls_fail_closed.sql",
}

# Owner-approved exemption (16 Dec 2026, docs/adr/ADR-0040-r27-lease-owner-update-policies.md).
# v307 carries the R27 install that staging already runs. Its five lease-owner UPDATE policies
# are role-scoped to NOLOGIN owners of SECURITY DEFINER lease routines, which claim queued work
# across tenants and hold column-limited UPDATE grants; v307's verify mode refuses any drift from
# exactly this text. Only these exact statements, only in this file, are exempt: any other
# unconditional WITH CHECK in v307, or one of these statements anywhere else, still fails, and so
# does a missing statement (the exemption must not outlive what it names).
EXEMPT_FILE = "v307_r27_owner_write_functions.sql"
EXEMPT_LEASE_OWNER_POLICIES = (
    ("sahool_r27_model_lease_owner_update", "model_promotion_history_runtime", "model"),
    ("sahool_r27_model_lease_owner_update", "model_rollback_history_runtime", "model"),
    ("sahool_r27_actuator_lease_owner_update", "iot_command_dispatch", "actuator"),
    ("sahool_r27_plugin_lease_owner_update", "marketplace_plugin_execution_runs", "plugin"),
    ("sahool_r27_plugin_lease_owner_update", "marketplace_plugin_runtime_events", "plugin"),
)


def exempt_statements() -> list[str]:
    return [
        f"CREATE POLICY {policy} ON public.{table} FOR UPDATE TO sahool_r27_{owner}_lease_owner "
        "USING (true) WITH CHECK (true);"
        for policy, table, owner in EXEMPT_LEASE_OWNER_POLICIES
    ]


def without_exempt(path: Path, text: str, failures: list[str], root: Path) -> str:
    if path.name != EXEMPT_FILE:
        return text
    for statement in exempt_statements():
        if text.count(statement) != 1:
            failures.append(
                f"{path.relative_to(root)}: exempt lease-owner policy not present exactly once: "
                f"{statement}"
            )
        text = text.replace(statement, "", 1)
    return text


def version(path: Path) -> int | None:
    m = re.match(r"v(\d+)_", path.name)
    return int(m.group(1)) if m else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    ns = ap.parse_args()
    migration_dir = ns.root / "migrations"
    failures: list[str] = []
    for path in sorted(migration_dir.glob("*.sql")):
        v = version(path)
        if path.name not in TARGETS and (v is None or v <= BASELINE_MAX):
            continue
        text = without_exempt(
            path, path.read_text(encoding="utf-8", errors="ignore"), failures, ns.root
        )
        for label, pattern in UNSAFE.items():
            if pattern.search(text):
                failures.append(f"{path.relative_to(ns.root)}: {label}")
        for label in unconditional_writes(text):
            failures.append(f"{path.relative_to(ns.root)}: {label}")
        if "CREATE POLICY" in text.upper() and "tenant" in text.lower():
            # New tenant-policy migrations must make FORCE explicit when altering a table.
            if "ALTER TABLE" in text.upper() and "FORCE ROW LEVEL SECURITY" not in text.upper():
                failures.append(f"{path.relative_to(ns.root)}: tenant policy without FORCE RLS")
    if failures:
        print("FII RLS write-policy gate FAILED")
        print("\n".join(f"- {x}" for x in failures))
        return 1
    print("FII RLS write-policy gate PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
