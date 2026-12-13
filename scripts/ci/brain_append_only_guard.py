#!/usr/bin/env python3
"""An append-only journal may not shrink — and a merge must preserve **both** parents.

``BRAIN-APPEND-ONLY-TRUNCATION-GUARD-01``. Measured 2026-08-05: ``sahool-brain/log.md``
went from 1,383,368 bytes to **0** in ``cb6598fe`` and stayed empty on ``main`` for about
five hours. Every gate was green throughout. Nothing here was broken — the file simply
had no guard:

* the three brain guards check *claims* and *state transitions*, not journal size;
* ``resolve_merge_conflicts`` knows the file is ``append_only``, but it runs only when
  git reports a conflict — and a merge that silently takes the empty side has none;
* the checksum generators re-stamp whatever they find, and **an empty file has a
  perfectly valid checksum**.

**Merge-awareness is the whole point, and the incident proves it.** The truncation
survived because one parent (the branch) held the file and the other (main) did not.
A guard that compares a merge to *a* base passes; one that compares it to *every*
parent catches it. This checks every commit in the range against each of its parents.

**The rule is "must not shrink", not "must be a byte-prefix", and that is measured.**
Over 202 commit-parent pairs in this repository:

    file                       pairs   shrinks   deletions   worst shrink
    sahool-brain/log.md          202         1           0   1,383,368  <- the incident
    sahool-brain/gaps/registry   202         1           0          57
    sahool-brain/decisions/…     202         0           0           0
    sahool-brain/hot.md          202         1           0         432

A byte-prefix rule would have blocked **141** of those pairs, because ``registry.md``
carries status edits (``مفتوحة`` → ``مُغلَقة``, mandated by CLAUDE.md) and ``hot.md`` is a
snapshot that is rewritten by design. A guard that fires on normal work trains its reader
to bypass it, so prefix loss is **reported** and size loss **blocks**.

The sole shrink exception is a proven, lossless removal of byte-identical duplicate
active rows in the duplicate guard's globally unique registry. It preserves the first
row and every other byte, allows appends only at a line boundary, and does not select between
conflicting evidence. Both guards can therefore accept the same repair without padding
or rewriting Git history. Other journals and all non-redundant content remain protected.

The second exception is archival, and it is as narrow
(``BRAIN-HOT-MD-UNBOUNDED-NO-ARCHIVE-PATH-01``). Measured 2026-10-19 on ``2a759d06``:
``hot.md`` was 896,670 bytes, is read at the start of every session (CLAUDE.md), and grew
194,608 bytes in thirty days — and this guard blocked every reduction, so it could never
be compacted. The retention rule (UWRP Professional v4.3, approved by the owner) is a size
cap, then approved archival, never silent removal. So:

* a journal listed in ``resolve_merge_conflicts.ARCHIVES`` (only ``hot.md``) may shrink
  when every removed line block appears **verbatim and in order** in bytes ADDED to files
  under its archive directory **in the same commit** — a new file, or an append to an
  existing one. Old archive content is not a credit; anything else stays ``JOURNAL_SHRANK``;
* an archive file is append-only in the strict sense: it may not be deleted, shrunk or
  edited — its old bytes must remain a prefix;
* the journal has a committed byte budget (``BUDGET``) that is a ratchet: the journal may
  not exceed it at the head, and the budget at the head may not exceed the budget at the
  base. The remedy for a full snapshot is archival, never a higher number.

Two review findings (2026-10-19) narrowed this further:

* **archived text may not come back** (``ARCHIVED_TEXT_RESURRECTED``). ``hot.md`` is merged
  with ``merge=union`` (``.gitattributes``), and a branch cut before an archival that appends
  at the end or edits a kept line merges with NO conflict while union keeps both sides of the
  hunk — measured on the real files, 150,007 and 383,028 archived bytes came back. Against
  the branch parent such a merge reads as an archival, against main it only grows, so no rule
  above saw it. A line whose count in the journal grows against a parent, byte-identical to a
  line of an archive file at the commit, blocks. Separators and the snapshot's skeleton
  (headings, table rows) are not archived text: the first archive holds hot.md's standing
  headings and table rows, which a session may write again;
* **only the archive files that count fund a shrink**: a regular ``100644`` file directly in
  the folder, named ``hot_*.md`` (``resolve_merge_conflicts.counts_as_archive``), the same
  definition the archive's readers use. Anything else under the folder funds nothing and
  stays strictly append-only.

A second review round (2026-10-19) found two more:

* **a counted archive may not stop counting** (``ARCHIVE_UNCOUNTED``). A plain mode change
  (``100644`` -> ``100755``, same bytes) kept the old bytes a prefix, so the archive rule
  passed, while the resurrection rule (which read the counted archives at the commit) and the
  readers stopped seeing the file. Measured on the real files: ``chmod +x`` alone passed, and
  with five archived entries re-added to hot.md in the same commit it passed too. A file that
  counts at the parent and still exists at the commit must still count; and the archived lines
  are read from the counted archives at the parent and at the commit together;
* **a merge is judged three-way** (``MERGE_LOST_LINES``). Every line the branch parent loses
  in a merge had to be in the archive bytes the merge added; a line main edited after the
  fork is not, so merging main into a branch older than an archival was ``JOURNAL_SHRANK``
  whenever main had edited an existing hot.md line since the fork (7 of the 120 first-parent
  commits that touched it in the 30 days to ``2a759d06``; the latest ``18b64ed0``), and CI
  checks the same pair on the pull-request merge ref, so a code-only branch was blocked too
  (measured: a branch cut at ``18b64ed0^``, 842,256 -> 138,530). For a merge of two parents
  with one merge base, a journal with an archive is judged by line counts against that base:
  of a parent's copies of a line the merge may drop only as many as the other parent removed
  since the base, so every line either side added survives and an absent line is one a side
  removed — in that side's own pairs, where the per-pair rule checked it. Separators (a blank,
  a lone ``>``) carry no content and are not counted. The resurrection rule and the budget
  stay as they are; union output passes this rule and is caught by the resurrection rule. An
  octopus merge, several merge bases, or a journal missing at the base or the other parent
  fall back to the per-pair rule, which never accepts a loss. Other journals keep the
  per-pair rule.

The file list is not written here: it is imported from ``resolve_merge_conflicts``, which
already owns that classification. A second list is a second thing to keep in step.

Fails closed. An unreadable history, an unresolvable ref, or a deleted journal is a
failure — "there is nothing to compare against" is never a pass. So is a missing or
unreadable budget at the head.

It reads the objects as stored. ``git replace`` refs (``refs/replace/*``) make an ordinary
git read return another commit or blob in place of the one named, so a clone or a mirror
holding one could show this guard a journal that grew where the commit deleted text. Every
git call here runs with ``GIT_NO_REPLACE_OBJECTS=1`` (``_git``).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
from collections import Counter
from difflib import SequenceMatcher
from functools import cache
from pathlib import Path
from types import ModuleType

# GUARD-DIES-PRINTING-ITS-OWN-SUCCESS-UNDER-C-LOCALE-01: مخرَجُ هذا الحارس عربيّ،
# و`print` يُرمّز بلغة الآلة. فتحت `LC_ALL=C` كان يحسب **صحيحاً** ثمّ يموت وهو يطبع
# نجاحه (UnicodeEncodeError) ⇒ خروجٌ بـ1 يُقرَأ «الحارس يحجب» وهو قد مرّ. وحارسٌ
# يُبلِغ فشلاً لأنّه عجز عن طباعة نجاحه أسوأ من حارسٍ صامت: الصامت يُرى غيابُه،
# وهذا يُرى **ضدّ** ما قاس. القراءة محكومة بأساسٍ قائم؛ والمنسيّ كان الكتابة.
# **عند التحميل لا داخل `main()`** — فبعض الحرّاس بلا `main` أصلاً، تطبع من جسدها.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parents[2]
RESOLVER = Path(__file__).resolve().parent / "resolve_merge_conflicts.py"
# The byte budget is an owner decision (``claim_base_registry.json`` → ``decided``), read at
# the base and at the head of the range — never from the working tree.
BUDGET = "docs/architecture/brain_hot_budget.json"
# The parents a commit records, never the ones a graft file claims. A graft file
# (``<git-dir>/info/grafts``, deprecated and still honoured by git 2.43) rewrites the parents
# of the commits it lists on every read: one line holding a shrinking commit's SHA made it a
# root, ``rev-list --parents`` gave it no parent, and this guard examined zero pairs and
# passed. Git reads the file ``GIT_GRAFT_FILE`` names INSTEAD of ``info/grafts`` (git 2.43:
# environment.c ``setup_git_env``, repository.c ``repo_set_gitdir``), and a path that cannot
# be opened reads as no grafts: ``read_graft_file`` returns before reading, and
# ``fopen_or_warn`` is silent on ENOENT and ENOTDIR. Nothing can exist under ``/dev/null``.
# Shallow boundaries are a separate file (``<git-dir>/shallow``) and are still read, so a
# shallow clone behaves as before. That leaves one local way around this guard, open by
# design: a hand-written ``shallow`` file naming the shrinking commit gives the same zero-pair
# pass (measured on git 2.43). The blocking job checks out with ``fetch-depth: 0``
# (no-report-only-change.yml), so it has no shallow boundary. ``_git`` sets this itself rather
# than trusting the caller's environment.
_NO_GRAFT_FILE = os.path.join(os.devnull, "grafts")


def _load_resolver() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_resolve_merge_conflicts", RESOLVER)
    if not spec or not spec.loader:
        raise SystemExit(f"✗ لا يمكن قراءة تصنيف append_only من {RESOLVER}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def append_only_files() -> tuple[str, ...]:
    """The classification, imported rather than copied.

    ``resolve_merge_conflicts.APPEND_ONLY`` already decides which files are journals.
    Restating it here would create the drift this repository keeps measuring.
    """
    module = _load_resolver()
    return tuple(module.APPEND_ONLY)


def archive_dirs() -> dict[str, str]:
    """Journal → its archive directory, imported from the same classifier as the list."""
    return dict(_load_resolver().ARCHIVES)


@cache
def _archive_policy() -> ModuleType:
    """The classifier once per run: ``counts_as_archive`` is asked for every pair."""
    return _load_resolver()


@cache
def _row_identity_policy() -> ModuleType:
    """Use the duplicate guard's scope, full identity and fence rules, not a second parser."""
    path = Path(__file__).resolve().with_name("brain_duplicate_gap_identity_guard.py")
    spec = importlib.util.spec_from_file_location("_brain_row_identity_policy", path)
    if not spec or not spec.loader:
        raise SystemExit(f"Cannot load duplicate-row policy: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def is_lossless_row_deduplication(path: str, before: bytes, after: bytes) -> bool:
    """Prove a shrink removes only redundant, byte-identical active registry rows.

    APPEND-ONLY-GUARD-FORBIDS-ROW-DEDUPLICATION-01: keep the first occurrence of
    each identity and every other byte in its original order. A conflicting row
    (same ID, different evidence/status/whitespace) is NOT redundant. Its resolution
    must preserve both versions in an explicit audit entry, not silently discard one.
    The candidate must contain that exact retained prefix and be globally unique;
    new content may be appended at a line boundary. Fenced examples cannot fund a shrink.
    This is a narrow exception to size monotonicity, not a file-wide exemption.
    """
    policy = _row_identity_policy()
    if path not in policy.GLOBAL_ROW_UNIQUENESS_TARGETS:
        return False
    try:
        parent_text = before.decode("utf-8")
        child_text = after.decode("utf-8")
    except UnicodeDecodeError:
        return False

    kept: list[str] = []
    seen: dict[str, str] = {}
    removed = 0
    raw_lines = parent_text.splitlines(keepends=True)
    active_lines = policy._strip_fenced_blocks(parent_text.splitlines())
    for raw, active in zip(raw_lines, active_lines, strict=True):
        match = policy.ROW_FULL_ID_RE.match(active) if active is not None else None
        if match:
            identity = match.group("gap_id")
            if identity in seen:
                if raw != seen[identity]:
                    return False
                removed += 1
                continue
            seen[identity] = raw
        kept.append(raw)

    if removed == 0:
        return False
    retained = "".join(kept).encode("utf-8")
    if not after.startswith(retained):
        return False
    # Do not let a suffix modify the unterminated final row or prose line.
    if after != retained and not retained.endswith((b"\n", b"\r")):
        return False
    return not policy.global_duplicate_row_identities(child_text)


def _git(*args: str, root: Path = ROOT) -> subprocess.CompletedProcess[bytes]:
    """Every git call of this guard, on the objects as stored: replace refs are ignored.

    With a ``refs/replace/<commit>`` or ``refs/replace/<blob>`` in the clone, ``git show
    <commit>:<path>`` reads the replacement, and a commit that deleted journal text reads as
    one that grew it: the pair passes. CI's checkout does not fetch replace refs, but a local
    preflight or a mirror can hold one. Git honours the variable by its presence, and it is
    set here rather than trusted from the caller's environment.

    A graft file is switched off the same way (``_NO_GRAFT_FILE``): it rewrites parents, not
    objects, and one graft line made a shrinking commit a root with no pair to compare.

    Arguments go to git as UTF-8 bytes, the encoding git stores paths in. Left as ``str``,
    subprocess encodes them with the filesystem encoding, which is ASCII under a C locale with
    UTF-8 mode off, and a non-ASCII budget target such as ``sahool-brain/\U0001f33e.md`` killed
    the guard with ``UnicodeEncodeError`` before git ran. ``surrogateescape`` keeps a path that
    was itself decoded with that handler byte-for-byte.
    """
    env = {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": _NO_GRAFT_FILE}
    argv = [b"git", *(a.encode("utf-8", "surrogateescape") for a in args)]
    return subprocess.run(argv, cwd=root, capture_output=True, env=env)


def blob(ref: str, path: str, *, root: Path = ROOT) -> bytes | None:
    """File content at a ref, or None when the file does not exist there."""
    result = _git("show", f"{ref}:{path}", root=root)
    return result.stdout if result.returncode == 0 else None


def commits_in_range(base: str | None, head: str, *, root: Path = ROOT) -> list[str]:
    args = ["rev-list", f"{base}..{head}"] if base else ["rev-list", "--max-count=1", head]
    result = _git(*args, root=root)
    if result.returncode != 0:
        raise SystemExit(
            f"✗ تعذّرت قراءة تاريخ git ({' '.join(args)}) — يفشل مُغلَقاً.\n"
            f"  {result.stderr.decode('utf-8', 'replace').strip()}"
        )
    return result.stdout.decode("utf-8").split()


def parents_of(commit: str, *, root: Path = ROOT) -> list[str]:
    result = _git("rev-list", "--parents", "-n", "1", commit, root=root)
    if result.returncode != 0:
        raise SystemExit(f"✗ تعذّر تحديد والدَي {commit} — يفشل مُغلَقاً.")
    return result.stdout.decode("utf-8").split()[1:]


def merge_base(first: str, second: str, *, root: Path = ROOT) -> str | None:
    """The one merge base of two commits; None when there are several, none, or no history.

    None sends the merge back to the per-pair rule, which never accepts a loss: a guessed
    base could excuse a line no side removed.
    """
    result = _git("merge-base", "--all", first, second, root=root)
    bases = result.stdout.decode("utf-8").split() if result.returncode == 0 else []
    return bases[0] if len(bases) == 1 else None


def archive_files(ref: str, folders: list[str], *, root: Path = ROOT) -> list[str]:
    """Every file under the archive directories at ``ref``, sorted (an empty list if none)."""
    if not folders:
        return []
    result = _git("ls-tree", "-r", "-z", "--name-only", ref, "--", *folders, root=root)
    if result.returncode != 0:
        raise SystemExit(f"✗ تعذّرت قراءة شجرة الأرشيف عند {ref} — يفشل مُغلَقاً.")
    return sorted(p for p in result.stdout.decode("utf-8").split("\0") if p)


def counted_archives(ref: str, folder: str, *, root: Path = ROOT) -> list[str]:
    """The archive files at ``ref`` that can fund a shrink, sorted.

    ``ls-tree`` without ``-r`` lists the folder's direct entries with their modes, and
    ``resolve_merge_conflicts.counts_as_archive`` decides — the predicate the readers apply
    to the working tree, so what may receive moved text is exactly what is read.
    """
    entries = folder_entries(ref, folder, root=root)
    return sorted(
        p for p, mode in entries.items() if _archive_policy().counts_as_archive(p, mode, folder)
    )


def folder_entries(ref: str, folder: str, *, root: Path = ROOT) -> dict[str, str]:
    """The folder's direct entries at ``ref`` → their git modes (``ls-tree`` without ``-r``)."""
    result = _git("ls-tree", "-z", ref, "--", folder, root=root)
    if result.returncode != 0:
        raise SystemExit(f"✗ تعذّرت قراءة شجرة الأرشيف عند {ref} — يفشل مُغلَقاً.")
    entries: dict[str, str] = {}
    for record in result.stdout.decode("utf-8").split("\0"):
        meta, _tab, path = record.partition("\t")
        if path:
            entries[path] = meta.split(" ", 1)[0]
    return entries


def archive_additions(
    parent: str, commit: str, folder: str, *, root: Path = ROOT
) -> list[tuple[str, bytes]]:
    """Bytes this commit ADDED to the counted archive files: a new file whole, an append its suffix.

    Content that was already archived at the parent is not a credit: it moved in another
    commit, and letting it fund a second shrink would let one archive excuse any deletion
    of text it happens to contain. A rewritten archive contributes nothing; the archive
    rule below blocks it on its own. A file under ``folder`` that does not count (deeper,
    another name or extension, a symlink) funds nothing: no reader opens it.
    """
    added: list[tuple[str, bytes]] = []
    for archive in counted_archives(commit, folder, root=root):
        now = blob(commit, archive, root=root) or b""
        kept = blob(parent, archive, root=root)
        if kept is None:
            added.append((archive, now))
        elif now.startswith(kept) and len(now) > len(kept):
            added.append((archive, now[len(kept) :]))
    return added


def _cannot_anchor(line: bytes) -> bool:
    """A blank or a lone ``>`` separates entries; it says nothing about which entry it is."""
    return line.strip() in (b"", b">")


_SKELETON = re.compile(rb"(#{1,6}\s|\|)")


def _is_archived_text(line: bytes) -> bool:
    """A line that names archived text: not a separator, not the snapshot's skeleton.

    Measured: the first archive holds hot.md's standing headings and table rows (``## ماذا
    بعد؟``, ``| ID | العنوان | الحالة |``, ``|---|---|---|``), each present in all of the last
    300 first-parent versions of hot.md on main up to ``2a759d06``; writing one again is
    ordinary work. A union merge brings entry lines with them, and those are what this reads.
    """
    return not _cannot_anchor(line) and not _SKELETON.match(line.strip())


def archived_lines(ref: str, folder: str, *, root: Path = ROOT) -> dict[bytes, str]:
    """Every line of archived text in the counted archive files at ``ref`` → the file holding it."""
    held: dict[bytes, str] = {}
    for archive in counted_archives(ref, folder, root=root):
        for line in (blob(ref, archive, root=root) or b"").splitlines():
            if _is_archived_text(line):
                held.setdefault(line, archive)
    return held


def resurrected_lines(before: bytes, after: bytes, archived: dict[bytes, str]) -> list[bytes]:
    """Lines whose count in the journal grew from ``before`` and that an archive holds.

    A count, not a set: a line moved within the journal does not grow, and a second copy of
    a line already there does. In journal order, one entry per added copy.
    """
    grown = Counter(after.splitlines()) - Counter(before.splitlines())
    return [line for line in grown.elements() if line in archived]


def _content(data: bytes) -> Counter[bytes]:
    """Line counts without separators: a blank or a lone ``>`` carries no content."""
    return Counter(line for line in data.splitlines() if not _cannot_anchor(line))


def three_way_losses(base: bytes, ours: bytes, theirs: bytes, merged: bytes) -> list[bytes]:
    """Lines of ``ours`` that the merge drops and ``theirs`` did not remove since ``base``.

    By count: of ``ours``'s copies of a line the merge may drop only as many as ``theirs``
    removed since the merge base. So a line either side added survives, and a line both kept
    survives; a line may be absent only because a side removed it, and that side's own
    (commit, parent) pairs are where the removal was checked. In the order of ``ours``.
    """
    common, mine, other, result = (_content(x) for x in (base, ours, theirs, merged))
    lost: list[bytes] = []
    for line, count in mine.items():
        excused = max(0, common[line] - other[line])
        lost.extend([line] * max(0, count - result[line] - excused))
    return lost


def removed_blocks(before: bytes, after: bytes) -> list[tuple[int, bytes]]:
    """Runs of parent lines the child does not keep: (1-based parent line, bytes).

    Line-level and deterministic. Separator lines may not ANCHOR the alignment — measured on
    the first real compaction (2026-10-19): with a blank allowed to anchor, the blank between
    two kept lines matched a blank inside a cut and a KEPT line was read as removed, so a
    lossless move was refused. Separators still join the run they sit in (``SequenceMatcher``
    extends a match through equal junk at its ends). ``autojunk`` stays off: its popularity
    heuristic would drop frequent lines that do carry content.
    """
    old = before.splitlines(keepends=True)
    new = after.splitlines(keepends=True)
    matcher = SequenceMatcher(_cannot_anchor, old, new, autojunk=False)
    return [
        (i1 + 1, b"".join(old[i1:i2]))
        for tag, i1, i2, _j1, _j2 in matcher.get_opcodes()
        if tag in ("delete", "replace")
    ]


def _find_from(
    segments: list[tuple[str, bytes]], block: bytes, cursor: tuple[int, int]
) -> tuple[int, int] | None:
    """The first occurrence of ``block`` at or after ``cursor`` inside ONE archive file."""
    seg, pos = cursor
    while seg < len(segments):
        at = segments[seg][1].find(block, pos)
        if at >= 0:
            return seg, at + len(block)
        seg, pos = seg + 1, 0
    return None


def verbatim_archival(
    path: str, before: bytes, after: bytes, additions: list[tuple[str, bytes]], folder: str
) -> tuple[bool, str]:
    """Prove a shrink of ``path`` is a move: each removed block, verbatim, in order, archived.

    The blocks are searched left to right in the archive bytes added by this commit (files
    in path order, a block never spanning two files). Greedy leftmost matching is complete
    for ordered, non-overlapping substrings, so a refusal means these blocks have no such
    placement. Stated limit: the blocks come from one deterministic line alignment; when
    identical lines (a blank, a lone ``>``) sit on both sides of a cut, another alignment is
    not tried — cut on the boundary the alignment keeps and the proof follows the bytes.
    """
    if not additions:
        return False, (
            f"\n      لا أرشفة: لم يُضَف ولم يُلحَق أيُّ ملفٍّ تحت {folder} في هذا الالتزام."
            f"\n      المحذوف من {path} يُنقَل حرفيّاً إلى أرشيفٍ في الالتزام نفسه، لا يُمحى."
        )
    blocks = removed_blocks(before, after)
    cursor = (0, 0)
    for k, (line, block) in enumerate(blocks, 1):
        found = _find_from(additions, block, cursor)
        if found is None:
            seen = any(block in data for _name, data in additions)
            why = (
                "موجودةٌ في الأرشيف لكن قبل الكتلة السابقة (out of order)"
                if seen
                else f"غيرُ موجودةٍ حرفيّاً فيما أُضيف تحت {folder} (not verbatim)"
            )
            return False, (
                f"\n      الكتلة {k} من {len(blocks)} ({len(block):,} بايت، السطر {line} عند الوالد) {why}"
            )
        cursor = found
    moved = sum(len(block) for _line, block in blocks)
    names = " · ".join(name for name, _data in additions)
    return True, (f"{moved:,} بايت في {len(blocks)} كتلة نُقلت حرفيّاً وبترتيبها إلى {names}")


class Finding:
    def __init__(self, code: str, path: str, parent: str, commit: str, detail: str) -> None:
        self.code, self.path, self.parent, self.commit, self.detail = (
            code,
            path,
            parent,
            commit,
            detail,
        )

    def __str__(self) -> str:
        return f"  ✗ [{self.code}] {self.path}\n      {self.parent[:8]} → {self.commit[:8]}: {self.detail}"


def check_range(
    base: str | None,
    head: str,
    *,
    files: tuple[str, ...] | None = None,
    archives: dict[str, str] | None = None,
    root: Path = ROOT,
) -> tuple[list[Finding], list[Finding], int]:
    """Return (blocking, advisory, pairs_examined)."""
    targets = files if files is not None else append_only_files()
    archives = archives if archives is not None else archive_dirs()
    folders = sorted(set(archives.values()))
    blocking: list[Finding] = []
    advisory: list[Finding] = []
    pairs = 0
    archived: dict[tuple[str, str], dict[bytes, str]] = {}

    def held_at(ref: str, folder: str) -> dict[bytes, str]:
        if (ref, folder) not in archived:
            archived[(ref, folder)] = archived_lines(ref, folder, root=root)
        return archived[(ref, folder)]

    # Fail closed on absence, before comparing anything. Every pair below is skipped when
    # the journal is missing at the parent, so a tree where the journals no longer exist
    # would examine zero pairs and report "ok" — the exact silent zero this guard exists
    # to catch, reappearing inside the guard. A journal must exist at the head, full stop.
    for path in targets:
        if blob(head, path, root=root) is None:
            blocking.append(
                Finding(
                    "JOURNAL_ABSENT_AT_HEAD",
                    path,
                    "—",
                    head,
                    "سجلّ إلحاقيّ مفقود عند الرأس — «لا شيء للمقارنة» ليس نجاحاً",
                )
            )

    for commit in commits_in_range(base, head, root=root):
        merged_from = parents_of(commit, root=root)
        # Review 2026-10-19, round 2: a merge of two parents with one merge base is judged
        # three-way on a journal with an archive (docstring); anything else stays per pair.
        fork = merge_base(*merged_from, root=root) if len(merged_from) == 2 else None
        for parent in merged_from:
            for path in targets:
                before = blob(parent, path, root=root)
                if before is None:
                    continue  # the journal did not exist yet on this side
                pairs += 1
                after = blob(commit, path, root=root)
                if after is None:
                    blocking.append(
                        Finding(
                            "JOURNAL_DELETED",
                            path,
                            parent,
                            commit,
                            f"موجود عند الوالد ({len(before):,} بايت) ومحذوف عند الابن",
                        )
                    )
                    continue
                folder = archives.get(path)
                # Review 2026-10-19: a `merge=union` merge of a branch cut before an archival
                # puts archived text back with no conflict, and the pair against main only
                # grows. Checked on every pair, before any exception below can `continue`.
                if folder and after != before:
                    # At the parent too: an archive that stops counting at the commit
                    # (ARCHIVE_UNCOUNTED below) still holds what was archived.
                    held = {**held_at(parent, folder), **held_at(commit, folder)}
                    back = resurrected_lines(before, after, held)
                    if back:
                        first = after.splitlines().index(back[0]) + 1
                        sources = " · ".join(sorted({held[line] for line in back}))
                        blocking.append(
                            Finding(
                                "ARCHIVED_TEXT_RESURRECTED",
                                path,
                                parent,
                                commit,
                                f"{len(back):,} سطراً ({sum(len(x) + 1 for x in back):,} بايت) "
                                f"عادت من {sources} (أوّلها السطر {first} عند الابن). الأرجح دمجُ "
                                "`merge=union` لفرعٍ أقدم من الأرشفة: خُذ الملفّ من main وأضِف "
                                "أسطر فرعك وحدها، لا ناتج union (sahool-brain/README.md)",
                            )
                        )
                other = next((p for p in merged_from if p != parent), None)
                common = blob(fork, path, root=root) if folder and fork else None
                theirs = blob(other, path, root=root) if common is not None and other else None
                if common is not None and theirs is not None:
                    lost = three_way_losses(common, before, theirs, after)
                    if lost:
                        first = before.splitlines().index(lost[0]) + 1
                        shown = lost[0].decode("utf-8", "replace")
                        shown = shown if len(shown) <= 160 else shown[:160] + "…"
                        blocking.append(
                            Finding(
                                "MERGE_LOST_LINES",
                                path,
                                parent,
                                commit,
                                f"{len(lost):,} سطراً ({sum(len(x) + 1 for x in lost):,} بايت) من "
                                f"هذا الوالد غابت عن الدمج، ولم يحذفها الوالدُ الآخر {other[:8]} "
                                f"منذ أساس الدمج {fork[:8]}. أوّلها السطر {first} عند الوالد: "
                                f"«{shown}». ما أضافه أيُّ جانبٍ يبقى، ولا يغيب إلّا ما حذفه "
                                "جانب: خُذ الملفّ من main وأضِف أسطر فرعك وحدها (sahool-brain/README.md)",
                            )
                        )
                        continue
                    if len(after) < len(before):
                        advisory.append(
                            Finding(
                                "JOURNAL_MERGED",
                                path,
                                parent,
                                commit,
                                f"{len(before):,} -> {len(after):,} bytes: three-way against the "
                                f"merge base {fork[:8]}, every line this parent loses was removed "
                                f"by the other parent {other[:8]} since then",
                            )
                        )
                        continue
                # Keep the shrink-to-advisory mutation anchored to the blocking rule.
                # The lossless exception is proved before that rule, not inserted into it.
                if len(after) < len(before) and is_lossless_row_deduplication(path, before, after):
                    advisory.append(
                        Finding(
                            "DUPLICATE_ROWS_DEDUPLICATED",
                            path,
                            parent,
                            commit,
                            f"{len(before):,} -> {len(after):,} bytes: removed only "
                            "byte-identical duplicate rows; retained content is unchanged",
                        )
                    )
                    continue
                # BRAIN-HOT-MD-UNBOUNDED-NO-ARCHIVE-PATH-01: the archival exception, proved
                # before the blocking rule like the one above, never folded into it.
                reason = ""
                if len(after) < len(before) and folder:
                    additions = archive_additions(parent, commit, folder, root=root)
                    moved, reason = verbatim_archival(path, before, after, additions, folder)
                    if moved:
                        advisory.append(
                            Finding(
                                "JOURNAL_ARCHIVED",
                                path,
                                parent,
                                commit,
                                f"{len(before):,} -> {len(after):,} bytes: {reason}",
                            )
                        )
                        continue
                if len(after) < len(before):
                    blocking.append(
                        Finding(
                            "JOURNAL_SHRANK",
                            path,
                            parent,
                            commit,
                            f"{len(before):,} ← {len(after):,} بايت "
                            f"(فُقِد {len(before) - len(after):,})" + reason,
                        )
                    )
                elif not after.startswith(before):
                    advisory.append(
                        Finding(
                            "PREFIX_NOT_PRESERVED",
                            path,
                            parent,
                            commit,
                            f"نما إلى {len(after):,} بايت لكنّ محتوى الوالد ليس بادئةً له "
                            "— تحرير وسط الملفّ (إرشاديّ: مقيس أنّه طبيعيّ لسجلّ الحالات واللقطة)",
                        )
                    )
            # An archive is the strict form of append-only: what moved there is never
            # edited, so the parent's bytes must stay a prefix — no shrink, no rewrite,
            # no deletion. Listed at the PARENT, so a deleted archive is still examined.
            for archive in archive_files(parent, folders, root=root):
                pairs += 1
                kept = blob(parent, archive, root=root) or b""
                now = blob(commit, archive, root=root)
                if now is None or not now.startswith(kept):
                    code = "ARCHIVE_DELETED" if now is None else "ARCHIVE_REWRITTEN"
                    size = "محذوف" if now is None else f"{len(now):,} بايت"
                    blocking.append(
                        Finding(
                            code,
                            archive,
                            parent,
                            commit,
                            f"أرشيفٌ إلحاقيٌّ صارم: {len(kept):,} ← {size}، "
                            "ومحتوى الوالد لم يبقَ بادئةً — ما نُقِل إليه لا يُحرَّر ولا يُحذَف",
                        )
                    )
            # Review 2026-10-19, round 2: an archive that counts may not stop counting while it
            # still exists. A mode change keeps its bytes a prefix (the rule above passes) and
            # takes it away from the readers and from the resurrection rule.
            policy = _archive_policy()
            for folder in folders:
                now_entries = folder_entries(commit, folder, root=root)
                for archive in counted_archives(parent, folder, root=root):
                    mode = now_entries.get(archive)
                    if mode is not None and not policy.counts_as_archive(archive, mode, folder):
                        blocking.append(
                            Finding(
                                "ARCHIVE_UNCOUNTED",
                                archive,
                                parent,
                                commit,
                                f"أرشيفٌ يُعَدّ عند الوالد (100644) وموجودٌ عند الابن بوضع {mode} "
                                "فلم يعُد يُعَدّ: لا يقرؤه قارئٌ ولا تراه قاعدةُ العودة. وضعُ الملفّ "
                                "واسمُه ومكانُه لا تتغيّر (counts_as_archive، sahool-brain/README.md)",
                            )
                        )
    return blocking, advisory, pairs


def _budget_blob_at(ref: str, path: str, *, root: Path) -> tuple[bytes | None, str | None]:
    """Read regular-file bytes, distinguishing a missing path from a failed measurement.

    ``git show ref:path`` also succeeds for a tree or a symlink: it measures the tree
    listing or link target's spelling, not the journal that a reader would open.
    Inspect the entry first, then read its exact blob ID. Executable regular files still
    have bytes; links, directories and submodules are not regular journal/policy files.
    """
    result = _git("ls-tree", "-z", ref, "--", path, root=root)
    if result.returncode != 0:
        return None, f"Cannot read {ref}:{path}: {result.stderr.decode('utf-8', 'replace').strip()}"
    for record in result.stdout.split(b"\0"):
        meta, _tab, name = record.partition(b"\t")
        if name != path.encode("utf-8"):
            continue
        mode, kind, oid = meta.split()
        if mode not in (b"100644", b"100755") or kind != b"blob":
            return None, f"Expected a regular file at {ref}:{path}, found mode {mode.decode()}"
        content = _git("cat-file", "blob", oid.decode("ascii"), root=root)
        if content.returncode != 0:
            return (
                None,
                f"Cannot read blob at {ref}:{path}: {content.stderr.decode('utf-8', 'replace').strip()}",
            )
        return content.stdout, None
    return None, None


def _budget_at(ref: str, *, root: Path, path: str) -> tuple[dict[str, int] | None, str | None]:
    """(journal → max bytes, error). ``(None, None)`` only when the policy path is absent.

    Preserve the minimal ``{"budgets": ...}`` shape used by local tools, but require
    declared schema/version metadata to match. Byte limits are exact nonnegative JSON
    integers: coercion must not turn booleans, floats or numeric strings into a policy.
    """
    raw, error = _budget_blob_at(ref, path, root=root)
    if error:
        return None, error
    if raw is None:
        return None, None

    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        doc: dict[str, object] = {}
        for key, value in pairs:
            if key in doc:
                raise ValueError(f"Duplicate JSON key: {key!r}")
            doc[key] = value
        return doc

    def reject_constant(value: str) -> None:
        raise ValueError(f"Non-finite JSON constant: {value}")

    try:
        doc = json.loads(
            raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=reject_constant
        )
        if not isinstance(doc, dict):
            raise ValueError("Budget policy must be a JSON object")
        if doc.get("schema", "sahool.brain-journal-budget") != "sahool.brain-journal-budget":
            raise ValueError("Unsupported budget schema")
        version = doc.get("version", 1)
        if type(version) is not int or version != 1:
            raise ValueError("Unsupported budget version (expected integer 1)")
        specs = doc["budgets"]
        if not isinstance(specs, dict):
            raise ValueError("budgets must be a JSON object")
        budgets: dict[str, int] = {}
        for journal, spec in specs.items():
            # JSON permits escaped lone surrogates; Git cannot measure them as UTF-8 paths.
            # Validate here so malformed policy is reported before subprocess encoding.
            journal.encode("utf-8")
            if (
                any(part in ("", ".", "..") for part in journal.split("/"))
                or "\\" in journal
                or any(ord(char) < 32 for char in journal)
            ):
                raise ValueError(f"Budget target must be a canonical repository path: {journal!r}")
            if not isinstance(spec, dict):
                raise ValueError(f"Budget for {journal} must be a JSON object")
            limit = spec["max_bytes"]
            if type(limit) is not int or limit < 0:
                raise ValueError(f"max_bytes for {journal} must be a nonnegative JSON integer")
            budgets[journal] = limit
        return budgets, None
    except (UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def check_budget(
    base: str | None,
    head: str,
    *,
    root: Path = ROOT,
    path: str = BUDGET,
    archives: dict[str, str] | None = None,
) -> tuple[list[Finding], list[Finding]]:
    """The size cap as a ratchet: under budget at the head, and no budget above the base's.

    Read from the two ends of the range, not from every pair: the cap is a property of the
    tree that lands, and the ratchet compares what lands with what it replaces. A journal
    the base budgets and the head does not is a raise to infinity, and blocks as one.
    """
    archives = archives if archives is not None else archive_dirs()
    blocking: list[Finding] = []
    advisory: list[Finding] = []
    head_budgets, head_error = _budget_at(head, root=root, path=path)
    if head_error:
        blocking.append(Finding("BUDGET_UNREADABLE", path, "—", head, head_error))
        return blocking, advisory
    if head_budgets is None:
        blocking.append(
            Finding(
                "BUDGET_ABSENT_AT_HEAD",
                path,
                "—",
                head,
                "ميزانيّةُ الحجم غائبةٌ عند الرأس — سقفٌ لا يُقاس ليس سقفاً، والغيابُ ليس نجاحاً",
            )
        )
        return blocking, advisory
    base_budgets, base_error = _budget_at(base, root=root, path=path) if base else (None, None)
    if base_error:
        blocking.append(Finding("BUDGET_UNREADABLE", path, base or "—", "—", base_error))
    elif base_budgets is None:
        advisory.append(
            Finding("BUDGET_INTRODUCED", path, "—", head, "الميزانيّةُ تدخل في هذا المدى")
        )
    else:
        for journal, limit in sorted(base_budgets.items()):
            raised = head_budgets.get(journal)
            if raised is None or raised > limit:
                shown = "∞ (أُزيلت)" if raised is None else f"{raised:,}"
                blocking.append(
                    Finding(
                        "BUDGET_RAISED",
                        journal,
                        base or "—",
                        head,
                        f"الميزانيّة {limit:,} ← {shown} بايت — راتشِت يهبط ولا يرتفع",
                    )
                )
    for journal in sorted(archives):
        if journal not in head_budgets and journal not in (base_budgets or {}):
            blocking.append(
                Finding(
                    "BUDGET_REQUIRED_TARGET_ABSENT",
                    journal,
                    base or "—",
                    head,
                    "دفترٌ له أرشيف بلا سقفٍ مُعلَن في الميزانيّة؛ خلوُّ المقارنة ليس نجاحاً",
                )
            )
    for journal, limit in sorted(head_budgets.items()):
        content, target_error = _budget_blob_at(head, journal, root=root)
        if target_error:
            blocking.append(Finding("BUDGET_TARGET_UNREADABLE", journal, "—", head, target_error))
        elif content is None:
            blocking.append(
                Finding("BUDGET_TARGET_ABSENT", journal, "—", head, "دفترٌ مُوازَنٌ غائبٌ عند الرأس")
            )
        elif len(content) > limit:
            folder = archives.get(journal, "?")
            blocking.append(
                Finding(
                    "BUDGET_EXCEEDED",
                    journal,
                    "—",
                    head,
                    f"{len(content):,} > {limit:,} بايت (+{len(content) - limit:,}). العلاج أرشفةٌ"
                    f" حرفيّة لأقدم المداخل إلى {folder} (sahool-brain/README.md)، لا رفعُ الرقم",
                )
            )
    return blocking, advisory


_TIP_REMEDY = (
    "\n  سجلّ إلحاقيّ لا يتقلّص ولا يُحذَف. إن كان هذا دمجاً، فالأرجح أنّه أخذ\n"
    "  الجانب الفارغ: أعِد بناء المحتوى من **كلا** الوالدَين، لا من أحدهما."
)

# Review 2026-10-19, round 2: for a journal with an archive "both parents" is the `merge=union`
# result that ARCHIVED_TEXT_RESURRECTED blocks, so that journal gets the README step instead.
_ARCHIVED_JOURNAL_REMEDY = (
    "\n  دفترٌ له أرشيف (hot.md): لا يتقلّص إلّا بنقلٍ حرفيّ إلى أرشيفه في الالتزام نفسه، ولا\n"
    "  يُعاد بناؤه من الوالدَين كاملَين — ذلك ناتجُ union الذي يُعيد المؤرشَف. في دمجٍ: خُذ الملفّ\n"
    "  من main وأضِف أسطر فرعك وحدها، وأبقِ كلَّ سطرٍ أضافه أيُّ جانبٍ منذ أساس الدمج\n"
    "  (sahool-brain/README.md، «دمجُ main في فرعٍ أُسِّس قبل أرشفة»)."
)


def shrink_remedy(blocking: list[Finding], head: str) -> str:
    """نصُّ العلاج — **مشتقٌّ من موضع الانخفاض** لا ثابتاً.

    ``A-HISTORICAL-DIP-IS-NOT-REPAIRABLE-BY-A-LATER-COMMIT-01``. قِيس على #1036
    (2026-09-19): رأسُ الفرع كان **أكبرَ** من الأساس في السجلّات الأربعة كلِّها، ومع ذلك
    بقي الحجبُ قائماً — لأنّ حلَّ التعارض جرى على خطوتَين، فأنزل التزامٌ وسيطٌ الملفَّين
    إلى مقاس ``main`` ثمّ استعادهما التزامٌ لاحق. والحارسُ يفحص **كلّ** زوج (التزام،
    والد) لا الرأسَ وحده، فالانخفاضُ محفورٌ في الزوج.

    والرسالةُ الثابتة كانت تصف علاجَ الرأس وحده («أعِد البناء من كلا الوالدَين»)، وهو
    علاجٌ صحيحٌ **لدمجٍ يُكتب الآن** وعديمُ الأثر لانخفاضٍ هبط أمس: أيُّ التزامٍ فوقه
    يترك الزوجَ كما هو. فقارئُها يُعيد البناء، ويبقى أحمر، ويستنتج أنّ الحارسَ معطوب.
    رسالةٌ تصف علاجاً لا يعمل في الحالة المعروضة صنفُ عطلٍ مسجَّلٌ هنا باسم «رسالةٌ بلا
    علاج»، وهذا فرعُه الثاني: علاجٌ حاضرٌ لكنّه لغير الحالة.
    """
    archived = archive_dirs()
    tip = (_TIP_REMEDY if any(f.path not in archived for f in blocking) else "") + (
        _ARCHIVED_JOURNAL_REMEDY if any(f.path in archived for f in blocking) else ""
    )
    historical = sorted(
        {f.commit for f in blocking if f.code == "JOURNAL_SHRANK" and f.commit != head}
    )
    if not historical:
        return tip
    return (
        tip + "\n\n"
        "  وهذا الانخفاضُ **محفورٌ في التاريخ لا في الرأس**: رأسُك قد يكون أكبرَ من\n"
        "  الأساس في كلّ سجلّ ويبقى الحجبُ قائماً، فالفحصُ على الأزواج لا على الرأس.\n"
        "  التزامٌ إصلاحيٌّ فوقه لا يُزيله — أعِد تشكيلَ النافذة نفسِها (ادمج التزامَ\n"
        "  التجهيز مع التزام الاستعادة في التزامٍ واحد، أو أعِد بناءَ الضمّ من والدَيه)\n"
        "  ثمّ ادفع بـ`--force-with-lease`.\n"
        "  الالتزاماتُ المعنيّة: " + " · ".join(commit[:8] for commit in historical)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    # GUARD-RUN-WITHOUT-THE-ARGUMENTS-CI-PASSES-01: بلا `--base` كان الحارس يفحص HEAD
    # وحده ويطبع `_ok` — خضرةٌ عن سؤالٍ لم يُطرَح، بينما CI تمشي على كلّ أزواج المدى.
    # فالمدى إلزاميّ: غيابُه خطأُ استدعاءٍ (رمز 2) لا قياساً فارغاً يُقرأ نجاحاً.
    parser.add_argument(
        "--base",
        required=True,
        help="بداية المدى base..head — إلزاميّة؛ الحارس يرفض أن يخضرّ على HEAD وحده",
    )
    parser.add_argument("--head", default="HEAD")
    parser.add_argument(
        "--check", action="store_true", help="الوضع الافتراضي؛ الراية تجعل النيّة صريحة"
    )
    args = parser.parse_args(argv)

    for ref in filter(None, (args.base, args.head)):
        if _git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode != 0:
            print(
                f"✗ لا يُحلّ المرجع {ref!r} — يفشل مُغلَقاً بدل أن يُبلِغ عن مدى فارغ.\n"
                f"  في CI: اجلب الأساس أوّلاً (`git fetch --no-tags origin <sha>`).",
                file=sys.stderr,
            )
            return 2

    blocking, advisory, pairs = check_range(args.base, args.head)
    budget_blocking, budget_advisory = check_budget(args.base, args.head)
    blocking += budget_blocking
    advisory += budget_advisory

    targets = append_only_files()
    print(
        f"brain_append_only_guard: {len(targets)} سجلّاً إلحاقيّاً · {pairs} زوج (التزام، والد) مفحوصاً"
    )
    budgets, _error = _budget_at(args.head, root=ROOT, path=BUDGET)
    for journal, limit in sorted((budgets or {}).items()):
        content, target_error = _budget_blob_at(args.head, journal, root=ROOT)
        if target_error or content is None:
            reason = "تعذّرت قراءة الدفتر" if target_error else "الدفتر غائب"
            print(f"  ميزانيّة {journal}: غير مقاس / {limit:,} بايت ({reason})")
        else:
            size = len(content)
            print(f"  ميزانيّة {journal}: {size:,} / {limit:,} بايت (المتبقّي {limit - size:,})")
    for finding in advisory:
        print(str(finding).replace("✗", "•"))
    if blocking:
        print("\nbrain_append_only_guard: FAIL", file=sys.stderr)
        for finding in blocking:
            print(finding, file=sys.stderr)
        # «أعِد البناء من كلا الوالدَين» هو بالضبط ما يُعيد النصَّ المؤرشَف، فالعودةُ تحمل علاجها.
        own_remedy = ("BUDGET_", "ARCHIVED_TEXT_RESURRECTED")
        rest = [f for f in blocking if not f.code.startswith(own_remedy)]
        if rest:
            head_sha = _git("rev-parse", args.head).stdout.decode("utf-8").strip()
            print(shrink_remedy(rest, head_sha), file=sys.stderr)
        return 1

    print("brain_append_only_guard_ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
