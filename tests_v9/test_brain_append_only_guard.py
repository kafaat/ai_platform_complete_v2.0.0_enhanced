"""An append-only journal may not shrink — proven on the incident that created this guard.

``BRAIN-APPEND-ONLY-TRUNCATION-GUARD-01``. ``sahool-brain/log.md`` went from 1,383,368
bytes to zero in ``cb6598fe`` and sat empty on ``main`` for about five hours with every
gate green. A guard that cannot fail on its own incident guards nothing, so the first
test below runs against those two real commits.

The two properties that matter, and both were measured before being chosen:

* **Shrink blocks, prefix loss only reports.** Over 202 commit-parent pairs in this
  repository, "must not shrink" fired once — on the incident. A byte-prefix rule would
  have fired 141 times, because ``registry.md`` carries status edits that CLAUDE.md
  mandates and ``hot.md`` is a snapshot rewritten by design. A guard that fires on normal
  work teaches its reader to bypass it.
* **Every parent, not a base.** The truncation survived because one parent held the file
  and the other did not. Comparing a merge against *a* base passes; comparing against
  *each* parent catches it.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "scripts/ci/brain_append_only_guard.py"
RESOLVER = ROOT / "scripts/ci/resolve_merge_conflicts.py"

# The incident, by SHA. Both are on main's history and are not going away.
BEFORE_TRUNCATION = "32efdc90"
TRUNCATION = "cb6598fe"
REPAIR = "ddf8716f"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def guard():
    return _load(GUARD, "_brain_append_only_guard")


def _have(sha: str) -> bool:
    return (
        subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"],
            cwd=ROOT,
            capture_output=True,
        ).returncode
        == 0
    )


# ── the incident ───────────────────────────────────────────────────────────


@pytest.mark.skipif(
    not _have(TRUNCATION), reason="shallow clone: the incident commits are not present"
)
def test_the_guard_fails_on_the_truncation_that_created_it(guard):
    # النطاقُ محصورٌ في الدفتر الذي وقعت عليه الحادثة: مدًى تاريخيٌّ من 2026-08 يسبق
    # إنشاءَ دفاترَ أُضيفت لاحقاً إلى القائمة، فيُبلِغ عنها `JOURNAL_ABSENT_AT_HEAD`
    # بحقّ — وهي مفارقةٌ زمنيّة لا انحدار. الحصرُ يُبقي الشاهدَ على سؤاله بعينه.
    blocking, _, pairs = guard.check_range(
        BEFORE_TRUNCATION, TRUNCATION, files=("sahool-brain/log.md",)
    )
    assert pairs, "no commit-parent pair examined — the check would be vacuous"
    codes = {f.code for f in blocking}
    assert "JOURNAL_SHRANK" in codes, f"the incident must block; got {codes}"
    hit = next(f for f in blocking if f.code == "JOURNAL_SHRANK")
    assert hit.path == "sahool-brain/log.md"
    assert "1,383,368" in hit.detail, hit.detail


@pytest.mark.skipif(not _have(REPAIR), reason="shallow clone: the repair commit is absent")
def test_the_guard_passes_on_the_commit_that_repaired_it(guard):
    """Without this, every assertion above also holds for a guard that always fails."""
    blocking, _, pairs = guard.check_range(TRUNCATION, REPAIR, files=("sahool-brain/log.md",))
    assert pairs
    assert not blocking, "\n".join(str(f) for f in blocking)


# ── merge awareness, on a synthetic merge that reproduces the shape ────────


def _merge_repo(tmp_path: Path, *, take_empty_side: bool) -> Path:
    """A repo whose merge has one parent holding the journal and one that emptied it."""
    root = tmp_path / "probe"
    (root / "sahool-brain").mkdir(parents=True)

    def git(*args):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    journal = root / "sahool-brain/log.md"
    git("init", "-q", "-b", "main", ".")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    journal.write_text("line 1\nline 2\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "base")

    git("checkout", "-qb", "branch")
    with journal.open("a", encoding="utf-8") as handle:
        handle.write("line 3 appended by the branch\n")
    git("add", "-A")
    git("commit", "-qm", "branch appends")

    git("checkout", "-q", "main")
    journal.write_text(
        "" if take_empty_side else "line 1\nline 2\nmain also appends\n",
        encoding="utf-8",
    )
    git("add", "-A")
    git("commit", "-qm", "main writes")

    subprocess.run(["git", "merge", "branch", "--no-edit", "-q"], cwd=root, capture_output=True)
    if take_empty_side:
        journal.write_text("", encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "merge resolved to the empty side", "--no-verify")
    return root


def test_a_merge_that_takes_the_empty_side_is_caught(guard, tmp_path):
    """The incident's exact shape: legal against one parent, a loss against the other."""
    root = _merge_repo(tmp_path, take_empty_side=True)
    blocking, _, pairs = guard.check_range(None, "HEAD", files=("sahool-brain/log.md",), root=root)
    assert pairs >= 1
    assert [f.code for f in blocking] == ["JOURNAL_SHRANK"], (
        "a merge resolved to the empty side must block"
    )


def test_a_merge_that_keeps_both_sides_passes(guard, tmp_path):
    root = _merge_repo(tmp_path, take_empty_side=False)
    blocking, _, _ = guard.check_range(None, "HEAD", files=("sahool-brain/log.md",), root=root)
    assert not blocking, "\n".join(str(f) for f in blocking)


def test_both_parents_are_examined_not_just_one(guard, tmp_path):
    """Checking a single base is what let the real truncation through."""
    root = _merge_repo(tmp_path, take_empty_side=True)
    _, _, pairs = guard.check_range(None, "HEAD", files=("sahool-brain/log.md",), root=root)
    assert pairs == 2, f"a merge commit has two parents; examined {pairs}"


# ── the parents a commit records, never the ones a graft file claims ───────
#
# A graft file (`<git-dir>/info/grafts`, or the file GIT_GRAFT_FILE names) is deprecated
# and still honoured by git 2.43: it rewrites the parents of the commits it lists on every
# read. One line holding the shrinking commit's SHA makes that commit a root, so
# `rev-list --parents` gives it no parent and the guard had no pair to compare. Grafts are
# local state that no fetch transfers; CI's fresh full-depth checkout has none, a local
# preflight or a mirror can. Synthetic objects, no skips.


@pytest.mark.parametrize("graft_file", ["info-grafts", "caller-env"])
def test_a_graft_cannot_turn_a_shrinking_commit_into_a_root(
    guard, tmp_path, monkeypatch, graft_file
):
    """The pair is judged against the recorded parent, whatever a graft file says."""
    root = tmp_path / "grafted"
    root.mkdir()

    def git(*args: str) -> str:
        result = subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
        return result.stdout.decode("utf-8").strip()

    journal = root / "sahool-brain/log.md"
    journal.parent.mkdir()
    git("init", "-q", "-b", "main", ".")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    journal.write_text("line 1\nline 2\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "base")
    parent = git("rev-parse", "HEAD")
    journal.write_text("line 1\n", encoding="utf-8")
    git("commit", "-qam", "drops a journal line")
    shrunk = git("rev-parse", "HEAD")

    # A graft line with no parent after the SHA: the commit reads as a root.
    if graft_file == "info-grafts":
        monkeypatch.delenv("GIT_GRAFT_FILE", raising=False)
        grafts = root / ".git/info/grafts"
        grafts.parent.mkdir(exist_ok=True)
    else:
        # The caller's environment does not decide this either: the guard sets it itself.
        grafts = tmp_path / "grafts-elsewhere"
        monkeypatch.setenv("GIT_GRAFT_FILE", str(grafts))
    grafts.write_text(f"{shrunk}\n", encoding="utf-8")

    # The graft is live, or this test would prove nothing: a plain read sees a root.
    assert git("rev-list", "--parents", "-n", "1", shrunk).split() == [shrunk]
    blocking, _, pairs = guard.check_range(
        parent, shrunk, files=("sahool-brain/log.md",), archives={}, root=root
    )
    assert pairs == 1, f"the shrinking commit has one recorded parent; examined {pairs}"
    assert _codes(blocking) == ["JOURNAL_SHRANK"], "\n".join(str(f) for f in blocking)
    assert (blocking[0].parent, blocking[0].commit) == (parent, shrunk)
    assert "14 ← 7" in blocking[0].detail, blocking[0].detail


# ── fail closed ────────────────────────────────────────────────────────────


def test_an_unresolvable_ref_fails_closed_rather_than_reporting_an_empty_range():
    """ "Nothing to compare against" must never be a pass — the whole gap is a silent zero."""
    result = subprocess.run(
        [sys.executable, str(GUARD), "--base", "no/such/ref"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "no/such/ref" in result.stderr
    assert "Traceback" not in result.stderr


def test_omitting_base_is_a_usage_error_not_a_green_measurement():
    """GUARD-RUN-WITHOUT-THE-ARGUMENTS-CI-PASSES-01: no range means no measurement.

    Before ``--base`` became mandatory the guard run bare compared HEAD with itself and
    printed ``_ok`` — green about a question never asked, while CI walked every
    parent pair. The omission must be an argparse usage error (exit 2, naming the flag),
    never a zero-pair success. Registered as a mutation so that dropping
    ``required=True`` turns this test red (Copilot on #1000).
    """
    result = subprocess.run(
        [sys.executable, str(GUARD)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "--base" in result.stderr
    assert "Traceback" not in result.stderr
    assert "ok" not in result.stdout.lower()


def test_a_deleted_journal_blocks(guard, tmp_path):
    root = tmp_path / "del"
    (root / "sahool-brain").mkdir(parents=True)

    def git(*args):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    journal = root / "sahool-brain/log.md"
    git("init", "-q", "-b", "main", ".")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    journal.write_text("a\nb\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "base")
    journal.unlink()
    git("add", "-A")
    git("commit", "-qm", "delete the journal")

    codes = {
        f.code
        for f in guard.check_range(None, "HEAD", files=("sahool-brain/log.md",), root=root)[0]
    }
    # A deletion trips both signals, and that is correct: the journal vanished between the
    # parent and the child (JOURNAL_DELETED) and it is not present at the head
    # (JOURNAL_ABSENT_AT_HEAD). Either alone is enough to block.
    assert "JOURNAL_DELETED" in codes
    assert codes <= {"JOURNAL_DELETED", "JOURNAL_ABSENT_AT_HEAD"}, codes


# ── the classification is imported, never restated ────────────────────────


def test_the_file_list_comes_from_the_existing_classifier(guard):
    """A second list is a second thing to keep in step; this repository has measured that."""
    resolver = _load(RESOLVER, "_resolve_probe")
    assert guard.append_only_files() == tuple(resolver.APPEND_ONLY)
    source = GUARD.read_text(encoding="utf-8")
    for path in resolver.APPEND_ONLY:
        assert f'"{path}"' not in source, (
            f"{path} is hardcoded in the guard; it must come from resolve_merge_conflicts"
        )


def test_prefix_loss_is_advisory_because_it_was_measured_to_be_normal(guard):
    """Blocking on prefix loss would have fired on 141 of 202 historical pairs.

    ``registry.md`` carries status edits that CLAUDE.md requires, and ``hot.md`` is a
    snapshot. Both legitimately rewrite earlier bytes while growing.
    """
    source = GUARD.read_text(encoding="utf-8")
    assert "PREFIX_NOT_PRESERVED" in source
    # The advisory code must not appear in the blocking list construction.
    blocking_section = source.split("def check_range", 1)[1]
    advisory_index = blocking_section.index("PREFIX_NOT_PRESERVED")
    assert "advisory.append" in blocking_section[advisory_index - 400 : advisory_index], (
        "prefix loss must be reported, not blocked"
    )


def test_the_guard_is_wired_into_the_workflow_that_runs_the_other_brain_guards():
    """A guard on disk that no job runs is the shape of the gap it was built to close."""
    workflow = (ROOT / ".github/workflows/no-report-only-change.yml").read_text(encoding="utf-8")
    runs = [line for line in workflow.splitlines() if line.strip().startswith("run:")]
    assert any("brain_append_only_guard.py" in line for line in runs), (
        "the guard must be invoked by a run: step, not merely mentioned"
    )


def test_a_missing_journal_at_head_blocks_even_with_nothing_to_compare(guard, tmp_path):
    """The guard's own silent zero, caught in the guard.

    Every pair is skipped when the journal is absent at the parent, so a tree that no
    longer has the journals would examine **zero pairs** and print ok. That is the same
    shape as the incident: nothing to compare read as nothing wrong. Found by running the
    guard on an empty range and noticing it reported ok on zero pairs.
    """
    root = tmp_path / "absent"
    root.mkdir()

    def git(*args):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    git("init", "-q", "-b", "main", ".")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    (root / "unrelated.txt").write_text("x", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "no journals here at all")

    blocking, _, pairs = guard.check_range(None, "HEAD", files=("sahool-brain/log.md",), root=root)
    assert pairs == 0, "the premise of this test is that no pair is comparable"
    assert [f.code for f in blocking] == ["JOURNAL_ABSENT_AT_HEAD"], (
        "zero comparable pairs must not read as a pass"
    )


def test_no_registered_mutation_names_a_test_that_can_be_skipped():
    """A mutation whose named test skips is silence, not falsification.

    Measured on #792: mutation [1] named
    ``test_the_guard_fails_on_the_truncation_that_created_it``, which is gated on the
    incident SHAs being present. CI checks out at depth 1, so that test **skipped**, and
    ``guard_mutation_guard`` correctly reported ``STABLE_WRONG_TEST`` — the defect was
    caught, but by a different test than the one registered. A registered falsification
    that cannot run where it matters proves nothing there.

    The history-anchored test stays: on a full clone it is the strongest evidence there
    is, and it declares its own skip reason rather than passing vacuously. What changes
    is which test the registry points at.

    Parsed with ``ast`` rather than by reading lines — the first version of this check was
    a line scanner and did not survive its own quoting.
    """
    import ast
    import json

    registry = json.loads(
        (ROOT / "docs/architecture/guard_mutation_registry.json").read_text(encoding="utf-8")
    )
    spec = registry["mutated"]["brain_append_only_guard.py"]
    tree = ast.parse((ROOT / spec["test"]).read_text(encoding="utf-8"))

    skippable = {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and any("skipif" in ast.unparse(decorator) for decorator in node.decorator_list)
    }
    assert skippable, "no skippable test in this file — the check would be vacuous"

    named = {mutation["expect"] for mutation in spec["mutations"]}
    assert not (named & skippable), (
        "these mutations name tests that can skip, so they falsify nothing where the skip "
        f"fires: {sorted(named & skippable)}"
    )

    # And every named test must exist, or the mutation names nothing at all.
    defined = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    assert named <= defined, f"mutations name absent tests: {sorted(named - defined)}"


# APPEND-ONLY-GUARD-FORBIDS-ROW-DEDUPLICATION-01: synthetic Git histories, no skips.
_REGISTRY = "sahool-brain/gaps/registry.md"
_HEADER = "# Registry\n\n| ID | state | evidence |\n| --- | --- | --- |\n"
_ROW_A = "| GAP-A | open | retained evidence A |\n"
_ROW_B = "| GAP-B | open | retained evidence B |\n"


def _dedup_git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, encoding="utf-8"
    )
    return result.stdout.strip()


def _dedup_repo(tmp_path: Path, before: bytes, path: str = _REGISTRY) -> Path:
    root = tmp_path / "dedup-probe"
    target = root / path
    target.parent.mkdir(parents=True)
    _dedup_git(root, "init", "-q", "-b", "main", ".")
    _dedup_git(root, "config", "user.email", "guard-test@example.invalid")
    _dedup_git(root, "config", "user.name", "Guard Test")
    _dedup_git(root, "config", "commit.gpgsign", "false")
    target.write_bytes(before)
    _dedup_git(root, "add", "-A")
    _dedup_git(root, "commit", "-qm", "synthetic parent")
    return root


def _dedup_candidate(root: Path, after: bytes, path: str, *parents: str) -> str:
    """A candidate commit object, never moving HEAD to pretend it was the tested ref."""
    (root / path).write_bytes(after)
    _dedup_git(root, "add", path)
    tree = _dedup_git(root, "write-tree")
    parent_args = [item for parent in parents for item in ("-p", parent)]
    return _dedup_git(root, "commit-tree", tree, *parent_args, "-m", "candidate under test")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("identity", ["GAP-A", "WAIVER-WX10.6-001"])
def test_lossless_row_deduplication_satisfies_both_real_guards(
    guard, tmp_path, monkeypatch, newline, identity
):
    row = _ROW_A.replace("GAP-A", identity)
    retained = _HEADER + row + _ROW_B + "\nOriginal prose remains.\n"
    before = (retained + row + row).replace("\n", newline).encode("utf-8")
    after = (retained + "\nRepair recorded.\n").replace("\n", newline).encode("utf-8")
    assert len(after) < len(before), "the old size guard must actually reject this edit"
    root = _dedup_repo(tmp_path, before)
    parent = _dedup_git(root, "rev-parse", "HEAD")
    duplicate = _load(
        ROOT / "scripts/ci/brain_duplicate_gap_identity_guard.py", "_duplicate_coexistence"
    )
    monkeypatch.setattr(duplicate, "ROOT", root)
    assert duplicate.check([root / _REGISTRY]), "the parent's duplicate must be detected"
    candidate = _dedup_candidate(root, after, _REGISTRY, parent)
    assert _dedup_git(root, "rev-parse", "HEAD") == parent
    assert candidate != parent, "a stale HEAD is not evidence for the candidate"
    assert guard.blob(candidate, _REGISTRY, root=root) == after
    blocking, advisory, pairs = guard.check_range(parent, candidate, files=(_REGISTRY,), root=root)
    assert pairs == 1
    assert not blocking, "\n".join(str(f) for f in blocking)
    assert [f.code for f in advisory] == ["DUPLICATE_ROWS_DEDUPLICATED"]
    assert not duplicate.check([root / _REGISTRY]), "the SAME candidate must satisfy both guards"


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_lossless_row_deduplication_preserves_fenced_examples(guard, tmp_path, fence):
    examples = fence + "text\n" + _ROW_A + _ROW_A + fence + "\n"
    retained = (_HEADER + _ROW_A + examples + _ROW_B + "\nKeep this prose.\n").encode()
    before = retained + _ROW_A.encode()
    root = _dedup_repo(tmp_path, before)
    parent = _dedup_git(root, "rev-parse", "HEAD")
    candidate = _dedup_candidate(root, retained, _REGISTRY, parent)
    blocking, _, pairs = guard.check_range(parent, candidate, files=(_REGISTRY,), root=root)
    assert pairs == 1 and not blocking
    assert guard.blob(candidate, _REGISTRY, root=root) == retained


@pytest.mark.parametrize(
    "before,after",
    [
        pytest.param(
            _HEADER + _ROW_A + _ROW_B + _ROW_A,
            _HEADER + _ROW_A,
            id="unique-row-deletion",
        ),
        pytest.param(
            _HEADER + _ROW_A + _ROW_A.replace("open", "closed"),
            _HEADER + _ROW_A,
            id="same-id-different-state",
        ),
        pytest.param(
            _HEADER + _ROW_A + _ROW_A.replace("evidence A", "evidence B"),
            _HEADER + _ROW_A,
            id="same-id-different-evidence",
        ),
        pytest.param(
            _HEADER + _ROW_A + _ROW_A.replace("| open |", "|  open |"),
            _HEADER + _ROW_A,
            id="same-id-different-whitespace",
        ),
        pytest.param(
            _HEADER + _ROW_A + "Keep original prose.\n" + _ROW_A,
            _HEADER + _ROW_A,
            id="non-row-prose-deletion",
        ),
        pytest.param(
            _HEADER + _ROW_A + _ROW_B + _ROW_A * 2,
            _HEADER + _ROW_A + "replacement filler\n",
            id="padding-does-not-fund-a-unique-row-deletion",
        ),
        pytest.param(
            _HEADER + _ROW_A * 2,
            _HEADER + _ROW_A.replace("open", "closed"),
            id="status-edit-is-not-deduplication",
        ),
        pytest.param(
            _HEADER + _ROW_A + _ROW_B + _ROW_A,
            _HEADER + _ROW_B + _ROW_A,
            id="reordered-retained-rows",
        ),
        pytest.param(_HEADER + _ROW_A * 2, _HEADER, id="all-copies-deleted"),
        pytest.param(
            _HEADER + _ROW_A * 3,
            _HEADER + _ROW_A * 2,
            id="remaining-or-reintroduced-duplicate",
        ),
        pytest.param(
            _HEADER + _ROW_A * 3,
            _HEADER + _ROW_A + _ROW_A.replace("open", "closed"),
            id="conflicting-duplicate-in-appended-suffix",
        ),
        pytest.param(
            _HEADER + "```text\n" + _ROW_A * 2 + "```\n",
            _HEADER + "```text\n" + _ROW_A + "```\n",
            id="fenced-example-not-an-active-duplicate",
        ),
        pytest.param(
            _HEADER
            + _ROW_A.replace("GAP-A", "WAIVER-WX10.6-001")
            + _ROW_A.replace("GAP-A", "WAIVER-WX10.7-001"),
            _HEADER + _ROW_A.replace("GAP-A", "WAIVER-WX10.6-001"),
            id="dotted-identities-are-distinct",
        ),
        pytest.param(
            _HEADER + "## GAP-A\nHistorical evidence.\n" * 2,
            _HEADER + "## GAP-A\nHistorical evidence.\n",
            id="historical-headings-are-not-table-rows",
        ),
        pytest.param(
            _HEADER + _ROW_A * 2 + "unterminated prose",
            _HEADER + _ROW_A + "unterminated prose altered",
            id="append-must-not-rewrite-unterminated-final-line",
        ),
        pytest.param(
            (_HEADER + _ROW_A * 2).encode() + b"\xff\n",
            (_HEADER + _ROW_A).encode() + b"\xff\n",
            id="invalid-utf8-fails-closed",
        ),
    ],
)
def test_lossless_row_deduplication_rejects_information_loss(guard, tmp_path, before, after):
    before = before.encode("utf-8") if isinstance(before, str) else before
    after = after.encode("utf-8") if isinstance(after, str) else after
    assert len(after) < len(before), "negative case must enter the shrink branch"
    root = _dedup_repo(tmp_path, before)
    parent = _dedup_git(root, "rev-parse", "HEAD")
    candidate = _dedup_candidate(root, after, _REGISTRY, parent)
    blocking, _, pairs = guard.check_range(parent, candidate, files=(_REGISTRY,), root=root)
    assert pairs == 1
    assert [f.code for f in blocking] == ["JOURNAL_SHRANK"]


@pytest.mark.parametrize(
    "path",
    [
        "sahool-brain/log.md",
        "sahool-brain/hot.md",
        "sahool-brain/decisions/ledger.md",
        "other/gaps/registry.md",
    ],
)
def test_lossless_row_deduplication_does_not_exempt_other_files(guard, tmp_path, path):
    root = _dedup_repo(tmp_path, (_HEADER + _ROW_A * 2).encode(), path)
    parent = _dedup_git(root, "rev-parse", "HEAD")
    candidate = _dedup_candidate(root, (_HEADER + _ROW_A).encode(), path, parent)
    blocking, _, pairs = guard.check_range(parent, candidate, files=(path,), root=root)
    assert pairs == 1
    assert [f.code for f in blocking] == ["JOURNAL_SHRANK"]


@pytest.mark.parametrize("lose_second_parent", [False, True])
def test_lossless_row_deduplication_checks_every_merge_parent(guard, tmp_path, lose_second_parent):
    root = _dedup_repo(tmp_path, (_HEADER + _ROW_A + _ROW_B).encode())
    ancestor = _dedup_git(root, "rev-parse", "HEAD")
    left_content = (_HEADER + _ROW_A * 3 + _ROW_B).encode()
    left = _dedup_candidate(root, left_content, _REGISTRY, ancestor)
    right_row = _ROW_B.replace("GAP-B", "GAP-C") if lose_second_parent else _ROW_B
    right_content = (_HEADER + _ROW_A * 2 + right_row).encode()
    right = _dedup_candidate(root, right_content, _REGISTRY, ancestor)
    after = (_HEADER + _ROW_A + _ROW_B).encode()
    candidate = _dedup_candidate(root, after, _REGISTRY, left, right)
    blocking, advisory, pairs = guard.check_range(None, candidate, files=(_REGISTRY,), root=root)
    assert pairs == 2
    if lose_second_parent:
        assert [(f.code, f.parent) for f in blocking] == [("JOURNAL_SHRANK", right)]
        assert [f.parent for f in advisory] == [left]
    else:
        assert not blocking
        assert {f.parent for f in advisory} == {left, right}
        assert {f.code for f in advisory} == {"DUPLICATE_ROWS_DEDUPLICATED"}


def test_lossless_row_deduplication_does_not_hide_an_intermediate_shrink(guard, tmp_path):
    before = (_HEADER + _ROW_A * 2 + _ROW_B).encode()
    root = _dedup_repo(tmp_path, before)
    parent = _dedup_git(root, "rev-parse", "HEAD")
    lossy = _dedup_candidate(root, (_HEADER + _ROW_A).encode(), _REGISTRY, parent)
    repaired = _dedup_candidate(root, (_HEADER + _ROW_A + _ROW_B).encode(), _REGISTRY, lossy)
    blocking, _, pairs = guard.check_range(parent, repaired, files=(_REGISTRY,), root=root)
    assert pairs == 2
    assert [(f.code, f.commit) for f in blocking] == [("JOURNAL_SHRANK", lossy)]


def test_lossless_row_deduplication_preserves_an_unterminated_final_line(guard, tmp_path):
    before = (_HEADER + _ROW_A * 2 + "unchanged final prose").encode()
    after = (_HEADER + _ROW_A + "unchanged final prose").encode()
    root = _dedup_repo(tmp_path, before)
    parent = _dedup_git(root, "rev-parse", "HEAD")
    candidate = _dedup_candidate(root, after, _REGISTRY, parent)
    blocking, _, pairs = guard.check_range(parent, candidate, files=(_REGISTRY,), root=root)
    assert pairs == 1 and not blocking


def test_lossless_row_deduplication_conflicts_require_preserved_audit_evidence(
    guard, tmp_path, monkeypatch
):
    """Different versions can be reconciled without shrinking or destroying either one."""
    closed = _ROW_A.replace("open", "closed")
    before = (_HEADER + _ROW_A + closed).encode()
    after = (
        _HEADER + closed + "\n## Resolution audit\n"
        "Operator selected the closed state; both original versions are retained below.\n"
        "```text\n" + _ROW_A + closed + "```\n"
    ).encode()
    assert len(after) > len(before)
    root = _dedup_repo(tmp_path, before)
    parent = _dedup_git(root, "rev-parse", "HEAD")
    candidate = _dedup_candidate(root, after, _REGISTRY, parent)
    blocking, advisory, pairs = guard.check_range(parent, candidate, files=(_REGISTRY,), root=root)
    assert pairs == 1 and not blocking
    assert [f.code for f in advisory] == ["PREFIX_NOT_PRESERVED"]
    duplicate = _load(
        ROOT / "scripts/ci/brain_duplicate_gap_identity_guard.py", "_duplicate_audit_probe"
    )
    monkeypatch.setattr(duplicate, "ROOT", root)
    assert not duplicate.check([root / _REGISTRY])
    assert _ROW_A.encode() in after and closed.encode() in after


# ── A-HISTORICAL-DIP-IS-NOT-REPAIRABLE-BY-A-LATER-COMMIT-01 ─────────────────────
#
# مقيسٌ على #1036 (2026-09-19): رأسُ الفرع كان **أكبرَ** من الأساس في السجلّات الأربعة
# كلِّها — أي أنّ المحتوى سليم — والحجبُ قائم، لأنّ حلَّ التعارض جرى على خطوتَين فأنزل
# التزامٌ وسيطٌ الملفَّين إلى مقاس `main` ثمّ استعادهما التزامٌ لاحق.
#
# والرسالةُ الثابتة كانت تصف علاجَ الرأس وحده. فقارئُها يُعيد البناء من كلا الوالدَين،
# ويبقى أحمر، ويستنتج أنّ الحارسَ معطوب — والحقيقةُ أنّ العلاجَ الصحيح إعادةُ تشكيلِ
# النافذة. صنفُ «رسالةٌ بلا علاج» في فرعه الثاني: علاجٌ حاضرٌ لكنّه لغير الحالة.


def test_a_historical_dip_says_that_a_later_commit_cannot_repair_it(guard, tmp_path):
    """الانخفاضُ الوسيطُ يُسمّى بموضعه، والعلاجُ المطبوع هو الذي يعمل عليه."""
    before = (_HEADER + _ROW_A + _ROW_B).encode()
    root = _dedup_repo(tmp_path, before)
    parent = _dedup_git(root, "rev-parse", "HEAD")
    dipped = _dedup_candidate(root, (_HEADER + _ROW_A).encode(), _REGISTRY, parent)
    restored = _dedup_candidate(
        root, (_HEADER + _ROW_A + _ROW_B + _ROW_A).encode(), _REGISTRY, dipped
    )

    blocking, _, _ = guard.check_range(parent, restored, files=(_REGISTRY,), root=root)
    assert [f.code for f in blocking] == ["JOURNAL_SHRANK"]

    remedy = guard.shrink_remedy(blocking, restored)
    assert "محفورٌ في التاريخ لا في الرأس" in remedy
    assert "أعِد تشكيلَ النافذة" in remedy
    assert dipped[:8] in remedy, "العلاجُ لا يسمّي الالتزامَ الذي يجب إعادةُ تشكيله"


def test_a_dip_at_the_head_keeps_the_tip_remedy_only(guard, tmp_path):
    """**الحدّ الذي يمنع الرسالةَ من أن تصير ديكوراً.**

    علاجُ التاريخ **مشتقٌّ** من كون الانخفاض في التزامٍ غيرِ الرأس. فإن طُبِع دائماً
    صار نصّاً ثابتاً يُطالب بنقض تاريخٍ لا داعي له في أكثر الحالات شيوعاً — دمجٌ
    يُكتب الآن وعلاجُه إعادةُ البناء من كلا الوالدَين، لا `--force-with-lease`.
    """
    before = (_HEADER + _ROW_A + _ROW_B).encode()
    root = _dedup_repo(tmp_path, before)
    parent = _dedup_git(root, "rev-parse", "HEAD")
    dipped = _dedup_candidate(root, (_HEADER + _ROW_A).encode(), _REGISTRY, parent)

    blocking, _, _ = guard.check_range(parent, dipped, files=(_REGISTRY,), root=root)
    remedy = guard.shrink_remedy(blocking, dipped)
    assert "كلا** الوالدَين" in remedy
    assert "محفورٌ في التاريخ" not in remedy
    assert "force-with-lease" not in remedy


# ── `AN-APPEND-ONLY-JOURNAL-OUTSIDE-THE-APPEND-ONLY-LIST-01` ────────────────
#
# قِيس 2026-09-21: رأسُ #1061 المدموج (`b067f92c`) حذف من
# `docs/evidence/operational_evidence_log.md` المدخلتين `E-2026-09-21-06` و
# `E-2026-09-21-07` (٣٦٣٧ بايت)، وكلُّ بوّابةٍ خضراء، فلزمت شريحةُ استرجاع (#1062).
# الحارسُ الذي وُجِد لهذا الصنف بعينه كان قائماً وأخضر — لأنّ الملفّ **خارج قائمته**.

_EVIDENCE_LOG = "docs/evidence/operational_evidence_log.md"


def test_an_append_only_journal_that_declares_itself_one_is_actually_guarded(guard):
    """**العطلُ مقيسٌ لا مفترَض** — والملفُّ يصف نفسه دفتراً إلحاقيّاً في سطره الثالث.

    حارسٌ قائمٌ وقائمتُه ناقصة يُقرَأ حمايةً ولا يحمي. ولأنّ القائمة مستورَدة (لا
    منسوخة)، إضافةُ المسار هنا تُفعّل الحارسَ و`resolve_merge_conflicts` معاً.
    """
    assert _EVIDENCE_LOG in guard.append_only_files(), (
        "سجلُّ الإثبات التشغيليّ خارج قائمة الدفاتر الإلحاقيّة — "
        "وهو ما سمح لـ`b067f92c` بحذف مدخلتين بكلّ بوّابةٍ خضراء (استُرجِعتا في #1062)"
    )
    header = (ROOT / _EVIDENCE_LOG).read_text(encoding="utf-8")[:600]
    # بلا تشكيل: النصّ يكتبها «إلحاقيٌّ» بتنوينٍ وشدّة، ومطابقةُ الصيغة المشكولة حرفيّاً
    # كانت تحمرّ على ملفٍّ يقول ما يجب أن يقوله بالضبط.
    assert "إلحاقي" in header, "الملفّ لم يعد يصف نفسه دفتراً إلحاقيّاً — راجع التصنيف"


def test_every_guarded_journal_exists_in_the_tree(guard):
    """مسارٌ في القائمة لا وجود له يُعدّ حراسةً وهو صفر — والقائمةُ تُقرأ ضماناً."""
    missing = [p for p in guard.append_only_files() if not (ROOT / p).is_file()]
    assert missing == [], f"مساراتٌ محروسةٌ لا وجودَ لها: {missing}"


def _rewind_repo(tmp_path: Path, journal_path: str) -> Path:
    """شكلُ **إعادة التأسيس** لا شكلُ التفريغ: فرعٌ أُسِّس قبل مدخلةٍ ثمّ أُخِذ جانبُه.

    هذا ما وقع فعلاً: `7a5cf0b3` بُني على `0606bb67` (قبل #1059)، فإعادةُ تأسيسٍ تأخذ
    نسخةَ الفرع تُعيد الماضي وتمحو ما لحقه — **بلا تعارضٍ يُظهِرها**. والفقدُ جزئيّ لا
    تفريغٌ إلى الصفر، فالشاهدُ القديم (الجانبُ الفارغ) لا يغطّيه.
    """
    root = tmp_path / "rewind"
    (root / journal_path).parent.mkdir(parents=True)

    def git(*args):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    journal = root / journal_path
    git("init", "-q", "-b", "main", ".")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    journal.write_text("### E-01\n\n- أثرٌ أوّل\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "base")

    git("checkout", "-qb", "slice")
    old = journal.read_text(encoding="utf-8")
    git("checkout", "-q", "main")
    journal.write_text(old + "\n### E-02\n\n- أثرٌ ثانٍ كتبته شريحةٌ أخرى\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "another slice appends E-02")

    # إعادةُ التأسيس: الرأسُ الجديد يحمل نسخةَ الفرع القديمة فوق `main` الأحدث.
    git("checkout", "-q", "slice")
    git("merge", "main", "--no-edit", "-q")
    journal.write_text(old, encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "re-founded: the slice's copy of the journal won", "--no-verify")
    return root


def test_a_refounding_that_rewinds_the_evidence_log_blocks(guard, tmp_path):
    """**تكذيبُ الحادثة بشكلها الحقيقيّ** — فقدٌ جزئيّ، لا تفريغٌ إلى الصفر."""
    root = _rewind_repo(tmp_path, _EVIDENCE_LOG)
    blocking, _, pairs = guard.check_range(None, "HEAD", files=(_EVIDENCE_LOG,), root=root)
    assert pairs >= 1, "لم يُفحَص أيُّ زوج — الفحصُ خاوٍ"
    assert "JOURNAL_SHRANK" in {f.code for f in blocking}, (
        "إعادةُ تأسيسٍ تُرجِع نسخةً أقدمَ من دفترٍ إلحاقيّ يجب أن تحجب"
    )


def test_a_refounding_that_keeps_both_entries_passes(guard, tmp_path):
    """الشاهدُ الإيجابيّ: العلاجُ المشروع يمرّ، وإلّا صارت بوّابةً لا تُغلَق بعملٍ صحيح."""
    root = _rewind_repo(tmp_path, _EVIDENCE_LOG)
    journal = root / _EVIDENCE_LOG
    journal.write_text(
        "### E-01\n\n- أثرٌ أوّل\n\n### E-02\n\n- أثرٌ ثانٍ كتبته شريحةٌ أخرى\n"
        "\n### E-03\n\n- أثرُ هذه الشريحة\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-qm", "keep both sides then append", "--no-verify"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    blocking, _, _ = guard.check_range(None, "HEAD", files=(_EVIDENCE_LOG,), root=root)
    assert not blocking, "\n".join(str(f) for f in blocking)


# ── `BRAIN-HOT-MD-UNBOUNDED-NO-ARCHIVE-PATH-01` ──────────────────────────────
#
# قِيس 2026-10-19 على `2a759d06`: `sahool-brain/hot.md` ٨٩٦٬٦٧٠ بايتاً يُقرأ في بداية كلّ
# جلسة (CLAUDE.md)، ونما ١٩٤٬٦٠٨ بايتاً في ثلاثين يوماً. والحارسُ أعلاه يحجب كلَّ تقلّص،
# فلم يكن للّقطة طريقُ ضغطٍ قطّ. قاعدةُ الاحتفاظ (UWRP Professional v4.3): سقفُ حجمٍ ثمّ
# أرشفةٌ معتمدة، لا محوٌ صامت. فالاستثناءُ ضيّق: تقلّصُ `hot.md` يُقبَل **فقط** إن ظهرت كلُّ
# كتلةٍ محذوفة حرفيّاً وبترتيبها في ملفٍّ تحت `sahool-brain/archive/` أُضيف أو أُلحِق به في
# الالتزام نفسه؛ والأرشيفُ نفسُه إلحاقيٌّ صارم؛ والسقفُ راتشِت لا يرتفع.
#
# كلُّ تاريخٍ هنا اصطناعيّ (كائنات git بلا HEAD متحرّك)، فلا اختبارَ يُتخطّى في استنساخٍ ضحل.

_HOT = "sahool-brain/hot.md"
_ARCHIVE = "sahool-brain/archive/hot_2026-07-01_2026-07-03.md"
_TOP = "> **2026-10-19 — newest entry stays in the snapshot**\n\n"
_OLD_A = "> **2026-07-01 — old entry A**\n>\n"
_MID = "> **2026-07-02 — a kept line a guard depends on**\n\n"
_OLD_B = "> **2026-07-03 — old entry B, `CLOSED_IN_CODE` quoted**\n\n"
_POINTER = (
    "> **2026-10-19 — older entries moved verbatim to archive/hot_2026-07-01_2026-07-03.md**\n"
)
_BUDGET = "docs/architecture/brain_hot_budget.json"


def _archive_git(root: Path, *args: str, data: bytes | None = None, env=None) -> str:
    # الوسائط بايتات UTF-8 صريحة: مسارٌ غير ASCII (هو الخاصّيّة في اختبار مسارات Unicode) لا
    # يُرمَّز بترميز نظام الملفّات، وهو ASCII تحت خطوة ١٠ (`LC_ALL=C PYTHONUTF8=0`).
    result = subprocess.run(
        [b"git", *(a.encode("utf-8") for a in args)],
        cwd=root,
        check=True,
        capture_output=True,
        input=data,
        env=env,
    )
    return result.stdout.decode("utf-8").strip()


def _archive_init(tmp_path: Path) -> Path:
    root = tmp_path / "archive-probe"
    root.mkdir()
    _archive_git(root, "init", "-q", "-b", "main", ".")
    _archive_git(root, "config", "user.email", "guard-test@example.invalid")
    _archive_git(root, "config", "user.name", "Guard Test")
    _archive_git(root, "config", "commit.gpgsign", "false")
    return root


def _snapshot(
    root: Path, files: dict[str, str | bytes], *parents: str, modes: dict[str, str] | None = None
) -> str:
    """A commit whose tree is exactly ``files`` — built in a private index, HEAD untouched."""
    import os

    env = {**os.environ, "GIT_INDEX_FILE": str(root / ".git" / "probe-index")}
    _archive_git(root, "read-tree", "--empty", env=env)
    for path, content in files.items():
        data = content.encode("utf-8") if isinstance(content, str) else content
        blob = _archive_git(root, "hash-object", "-w", "--stdin", data=data)
        mode = (modes or {}).get(path, "100644")
        _archive_git(root, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}", env=env)
    tree = _archive_git(root, "write-tree", env=env)
    parent_args = [item for parent in parents for item in ("-p", parent)]
    return _archive_git(root, "commit-tree", tree, *parent_args, "-m", "snapshot")


def _codes(findings) -> list[str]:
    return [f.code for f in findings]


@pytest.mark.parametrize(
    "archived,accepted",
    [
        pytest.param(_OLD_A + _OLD_B, True, id="in-order-verbatim-move"),
        pytest.param(_OLD_B + _OLD_A, False, id="reordered-move"),
    ],
)
def test_a_hot_md_shrink_is_accepted_only_as_an_in_order_verbatim_move(
    guard, tmp_path, archived, accepted
):
    """The narrow exception, and the order it requires — two removed blocks, one archive."""
    root = _archive_init(tmp_path)
    parent = _snapshot(root, {_HOT: _TOP + _OLD_A + _MID + _OLD_B})
    after = _TOP + _POINTER + _MID
    assert len(after.encode()) < len((_TOP + _OLD_A + _MID + _OLD_B).encode())
    candidate = _snapshot(root, {_HOT: after, _ARCHIVE: archived}, parent)
    blocking, advisory, _ = guard.check_range(parent, candidate, files=(_HOT,), root=root)
    if accepted:
        assert not blocking, "\n".join(str(f) for f in blocking)
        assert _codes(advisory) == ["JOURNAL_ARCHIVED"]
        assert _ARCHIVE in advisory[0].detail
    else:
        assert _codes(blocking) == ["JOURNAL_SHRANK"]
        assert "out of order" in blocking[0].detail, blocking[0].detail


def test_a_hot_md_deletion_without_an_archive_blocks_and_names_the_archive(guard, tmp_path):
    """Deletion stays a loss, and the message names the only remedy that exists."""
    root = _archive_init(tmp_path)
    parent = _snapshot(root, {_HOT: _TOP + _OLD_A + _MID + _OLD_B})
    candidate = _snapshot(root, {_HOT: _TOP + _POINTER + _MID}, parent)
    blocking, advisory, _ = guard.check_range(parent, candidate, files=(_HOT,), root=root)
    assert _codes(blocking) == ["JOURNAL_SHRANK"]
    assert "sahool-brain/archive/" in blocking[0].detail, blocking[0].detail
    assert "JOURNAL_ARCHIVED" not in _codes(advisory)


@pytest.mark.parametrize(
    "archived",
    [
        pytest.param(
            _OLD_A + _OLD_B.replace("old entry B", "old entry b"), id="one-letter-changed"
        ),
        pytest.param(_OLD_A, id="second-block-missing"),
        pytest.param((_OLD_A + _OLD_B).replace("\n", "\r\n"), id="line-endings-rewritten"),
    ],
)
def test_an_archive_that_does_not_hold_the_removed_bytes_verbatim_blocks(guard, tmp_path, archived):
    root = _archive_init(tmp_path)
    parent = _snapshot(root, {_HOT: _TOP + _OLD_A + _MID + _OLD_B})
    candidate = _snapshot(root, {_HOT: _TOP + _POINTER + _MID, _ARCHIVE: archived}, parent)
    blocking, _, _ = guard.check_range(parent, candidate, files=(_HOT,), root=root)
    assert _codes(blocking) == ["JOURNAL_SHRANK"]
    assert "not verbatim" in blocking[0].detail, blocking[0].detail


def test_archive_text_from_an_earlier_commit_cannot_fund_a_new_shrink(guard, tmp_path):
    """Only bytes ADDED in the same diff count: an old archive is not a credit to spend."""
    root = _archive_init(tmp_path)
    duplicated = _TOP + _OLD_A + _MID + _OLD_A
    parent = _snapshot(root, {_HOT: duplicated, _ARCHIVE: _OLD_A})
    candidate = _snapshot(root, {_HOT: _TOP + _OLD_A + _MID, _ARCHIVE: _OLD_A}, parent)
    blocking, _, _ = guard.check_range(parent, candidate, files=(_HOT,), root=root)
    assert _codes(blocking) == ["JOURNAL_SHRANK"]
    assert "sahool-brain/archive/" in blocking[0].detail, blocking[0].detail


@pytest.mark.parametrize(
    "later,code",
    [
        pytest.param(_OLD_A, "ARCHIVE_REWRITTEN", id="archive-shrunk"),
        pytest.param(_OLD_A + _OLD_B.replace("B", "C"), "ARCHIVE_REWRITTEN", id="archive-edited"),
        pytest.param(None, "ARCHIVE_DELETED", id="archive-deleted"),
        pytest.param(_OLD_A + _OLD_B + _TOP, None, id="archive-appended-is-legal"),
    ],
)
def test_an_archive_is_append_only_after_it_lands(guard, tmp_path, later, code):
    root = _archive_init(tmp_path)
    archived_tree = {_HOT: _TOP + _POINTER + _MID, _ARCHIVE: _OLD_A + _OLD_B}
    parent = _snapshot(root, archived_tree)
    files = dict(archived_tree)
    if later is None:
        del files[_ARCHIVE]
    else:
        files[_ARCHIVE] = later
    candidate = _snapshot(root, files, parent)
    blocking, _, pairs = guard.check_range(parent, candidate, files=(_HOT,), root=root)
    assert pairs == 2, "the archive itself must be one of the examined pairs"
    if code is None:
        assert not blocking, "\n".join(str(f) for f in blocking)
    else:
        assert _codes(blocking) == [code]
        assert blocking[0].path == _ARCHIVE


@pytest.mark.parametrize(
    "journal",
    ["sahool-brain/log.md", "sahool-brain/gaps/registry.md", "sahool-brain/decisions/ledger.md"],
)
def test_the_archive_exception_is_hot_md_only(guard, tmp_path, journal):
    """Every other journal keeps its behaviour: an archive copy does not license a shrink."""
    assert guard.archive_dirs() == {_HOT: "sahool-brain/archive/"}
    root = _archive_init(tmp_path)
    parent = _snapshot(root, {journal: _TOP + _OLD_A + _MID + _OLD_B})
    candidate = _snapshot(
        root,
        {journal: _TOP + _POINTER + _MID, _ARCHIVE: _OLD_A + _OLD_B},
        parent,
    )
    blocking, advisory, _ = guard.check_range(parent, candidate, files=(journal,), root=root)
    assert _codes(blocking) == ["JOURNAL_SHRANK"]
    assert "JOURNAL_ARCHIVED" not in _codes(advisory)


def test_the_archive_policy_comes_from_the_existing_classifier(guard):
    resolver = _load(RESOLVER, "_resolve_archive_probe")
    assert guard.archive_dirs() == dict(resolver.ARCHIVES)
    for archive_dir in resolver.ARCHIVES.values():
        assert f'"{archive_dir}"' not in GUARD.read_text(encoding="utf-8"), (
            "the archive directory is restated in the guard; it must come from the classifier"
        )
        assert resolver.classify(archive_dir + "hot_x.md") == "append_only"


@pytest.mark.parametrize("main_compacted_first", [True, False])
def test_an_older_branch_merging_the_compaction_passes_on_both_parents(
    guard, tmp_path, main_compacted_first
):
    """The shape every open PR meets after the compaction lands: one parent still has it all.

    The archival commit is proved as a move; the merge is judged three-way against the merge
    base (review 2026-10-19, round 2): what it drops from the branch is what main removed.
    """
    root = _archive_init(tmp_path)
    ancestor = _snapshot(root, {_HOT: _TOP + _OLD_A + _MID + _OLD_B})
    compacted = _snapshot(root, {_HOT: _TOP + _POINTER + _MID, _ARCHIVE: _OLD_A + _OLD_B}, ancestor)
    branch_top = "> **2026-10-20 — a line the older branch added**\n"
    branch = _snapshot(root, {_HOT: branch_top + _TOP + _OLD_A + _MID + _OLD_B}, ancestor)
    parents = (compacted, branch) if main_compacted_first else (branch, compacted)
    merge = _snapshot(
        root,
        {_HOT: branch_top + _TOP + _POINTER + _MID, _ARCHIVE: _OLD_A + _OLD_B},
        *parents,
    )
    blocking, advisory, _ = guard.check_range(ancestor, merge, files=(_HOT,), root=root)
    assert not blocking, "\n".join(str(f) for f in blocking)
    archived_pairs = {(f.parent, f.commit) for f in advisory if f.code == "JOURNAL_ARCHIVED"}
    assert archived_pairs == {(ancestor, compacted)}
    merged_pairs = {(f.parent, f.commit) for f in advisory if f.code == "JOURNAL_MERGED"}
    assert merged_pairs == {(branch, merge)}


def test_a_line_kept_between_two_cuts_is_aligned_to_itself_not_to_a_blank(guard, tmp_path):
    """Found by the first real compaction, which the guard refused (2026-10-19).

    Fifteen old lines stayed in ``hot.md`` between the archived runs, with a blank line
    between them. An alignment that may anchor on a blank matched the inserted blank to a
    blank inside a cut, and then read a KEPT line as removed — a removal no archive holds,
    so a lossless move was blocked as ``not verbatim``. Blank and lone ``>`` lines may not
    anchor the alignment; they still travel with the run they sit in.
    """
    kept = "> **2026-07-02 — a kept line a guard depends on**\n"
    row = "| WS-C.1c | a kept table row a guard depends on |\n"
    old_a = "> **2026-07-01 — archived A**\n\n> **2026-07-01 — archived B**\n"
    old_c = "> **2026-07-03 — archived C**\n"
    root = _archive_init(tmp_path)
    parent = _snapshot(root, {_HOT: _TOP + old_a + kept + old_c + row})
    candidate = _snapshot(
        root, {_HOT: _TOP + _POINTER + kept + "\n" + row, _ARCHIVE: old_a + old_c}, parent
    )
    blocking, advisory, _ = guard.check_range(parent, candidate, files=(_HOT,), root=root)
    assert not blocking, "\n".join(str(f) for f in blocking)
    assert _codes(advisory) == ["JOURNAL_ARCHIVED"]


# ── a real `merge=union` merge must not bring archived text back ─────────────
#
# Review finding (2026-10-19): ``.gitattributes`` merges ``hot.md`` with ``merge=union``.
# A branch cut before an archival that adds lines at the end of ``hot.md`` (19 of the 119
# commits that touched it in the 30 days to 2a759d06 did, against their first parent, the
# latest on 2026-10-03) or edits a line the archival kept merges with NO conflict, and union
# keeps both sides of the hunk: the archived text comes back. Measured on the real files
# (2a759d06 as ancestor, this branch's head as main): the end-of-file append brought back 411
# archived lines (150,007 bytes); a top entry plus an edit of the kept route-count line brought
# back 383,028 bytes and left hot.md at 522,569, under the 526,815 budget. Every rule above
# passes it: against the branch parent the merge reads as an archival, against main it only
# grows. The hand-written merge in the test above never ran git, so it never saw this.

_UNION_SHAPES = {
    "end-of-file-append": lambda hot: (
        hot + "> **2026-10-20 — appended at the end by an older branch**\n"
    ),
    "kept-line-edit": lambda hot: hot.replace(
        _MID, _MID.replace("depends on", "depends on, edited")
    ),
}


# Review 2026-10-19, round 2: main edits an existing hot.md line after the fork in ordinary work
# (7 of the 120 first-parent commits that touched it in the 30 days to 2a759d06, the latest
# 18b64ed0 on 2026-10-13), so every merge shape below runs with and without such an edit.
# These merges archive a third, longer entry: the real archival moved 760,019 bytes for a
# one-line pointer, so the merge is smaller than its branch parent (842,256 -> 138,530 on the
# real files), which is the pair the size rule judged. A and B alone move 4 bytes net.
_TOP_EDITED_ON_MAIN = _TOP.replace(
    "in the snapshot", "in the snapshot, edited on main after the fork"
)
_OLD_C = (
    "> **2026-07-03 — old entry C:** a long archived entry; the real archival moved 760,019 "
    "bytes and left one pointer line, so a merge is smaller than its branch parent.\n\n"
)
_ANCESTOR_HOT = _TOP + _OLD_A + _MID + _OLD_B + _OLD_C
_ARCHIVED = _OLD_A + _OLD_B + _OLD_C


def _main_hot(main_edit: bool) -> str:
    return (_TOP_EDITED_ON_MAIN if main_edit else _TOP) + _POINTER + _MID


def _union_merge(
    tmp_path: Path, shape: str, *, main_edit: bool = False
) -> tuple[Path, str, str, str]:
    """(root, ancestor, main tip, merge): a real ``git merge`` under this repo's attribute.

    Main archives, then (``main_edit``) edits a kept line in a later commit, as main did at
    18b64ed0 to a branch forked before it.
    """
    attribute = "sahool-brain/hot.md              merge=union"
    assert attribute in (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
    root = _archive_init(tmp_path)
    (root / ".gitattributes").write_text(attribute + "\n", encoding="utf-8")
    hot, archive = root / _HOT, root / _ARCHIVE
    archive.parent.mkdir(parents=True)
    hot.write_text(_ANCESTOR_HOT, encoding="utf-8")
    _archive_git(root, "add", "-A")
    _archive_git(root, "commit", "-qm", "ancestor")
    ancestor = _archive_git(root, "rev-parse", "HEAD")
    _archive_git(root, "checkout", "-qb", "older-branch")
    hot.write_text(_UNION_SHAPES[shape](_ANCESTOR_HOT), encoding="utf-8")
    _archive_git(root, "commit", "-qam", "older branch work")
    _archive_git(root, "checkout", "-q", "main")
    hot.write_text(_TOP + _POINTER + _MID, encoding="utf-8")
    archive.write_text(_ARCHIVED, encoding="utf-8")
    _archive_git(root, "add", "-A")
    _archive_git(root, "commit", "-qm", "archival")
    if main_edit:
        hot.write_text(_main_hot(main_edit), encoding="utf-8")
        _archive_git(root, "commit", "-qam", "main edits a kept line after the fork")
    compacted = _archive_git(root, "rev-parse", "HEAD")
    _archive_git(root, "checkout", "-q", "older-branch")
    _archive_git(root, "merge", "-q", "--no-edit", "main")  # check=True: git saw no conflict
    return root, ancestor, compacted, _archive_git(root, "rev-parse", "HEAD")


_MAIN_EDIT = pytest.mark.parametrize(
    "main_edit", [False, True], ids=["main-no-edit-after-fork", "main-edits-a-kept-line"]
)


@_MAIN_EDIT
@pytest.mark.parametrize("shape", sorted(_UNION_SHAPES))
def test_a_real_union_merge_that_brings_archived_text_back_blocks(
    guard, tmp_path, shape, main_edit
):
    root, ancestor, compacted, merge = _union_merge(tmp_path, shape, main_edit=main_edit)
    merged = (root / _HOT).read_text(encoding="utf-8")
    back = [line for line in (_OLD_A + _OLD_B).splitlines() if line.strip() not in ("", ">")]
    assert any(line in merged.splitlines() for line in back), "git did not reproduce the shape"
    blocking, _, _ = guard.check_range(ancestor, merge, files=(_HOT,), root=root)
    hits = [f for f in blocking if f.code == "ARCHIVED_TEXT_RESURRECTED"]
    assert [(f.parent, f.commit) for f in hits] == [(compacted, merge)], "\n".join(
        map(str, blocking)
    )
    assert _ARCHIVE in hits[0].detail, hits[0].detail


@_MAIN_EDIT
@pytest.mark.parametrize("shape", sorted(_UNION_SHAPES))
def test_resolving_hot_md_as_main_plus_the_branch_lines_passes(guard, tmp_path, shape, main_edit):
    """The README step: main's ``hot.md`` plus the branch's own change, never the union.

    Review 2026-10-19, round 2: with ``main_edit`` this was ``JOURNAL_SHRANK``. Against the
    branch parent every line hot.md lost had to be in the archive bytes the merge added, and
    main's edited line is not; CI checks the same pair on the pull-request merge ref. A merge
    is now judged three-way against its merge base: a line may be absent only because one
    side removed it since then, and every line either side added stays.
    """
    root, ancestor, _compacted, _merge = _union_merge(tmp_path, shape, main_edit=main_edit)
    resolved = _UNION_SHAPES[shape](_main_hot(main_edit))
    (root / _HOT).write_text(resolved, encoding="utf-8")
    _archive_git(root, "commit", "-q", "--amend", "--no-edit", "-a")
    blocking, advisory, _ = guard.check_range(ancestor, "HEAD", files=(_HOT,), root=root)
    assert not blocking, "\n".join(str(f) for f in blocking)
    merged = _archive_git(root, "rev-parse", "HEAD")
    assert ("JOURNAL_MERGED", merged) in {(f.code, f.commit) for f in advisory}


def _code_only_merge(tmp_path: Path, *, main_first: bool) -> tuple[Path, str, str]:
    """(root, ancestor, merge): a branch that never touches hot.md, cut before the archival and
    before main's later edit of a kept line, merged by git itself.

    ``main_first`` is the pull-request merge ref CI checks out (main is the first parent);
    otherwise main is merged into the branch. Measured on the real files (2026-10-19): a
    branch cut at 18b64ed0^ (hot.md 842,256 bytes) merged with this branch's head was
    ``JOURNAL_SHRANK`` 842,256 -> 138,530 in both shapes.
    """
    root = _archive_init(tmp_path)
    (root / ".gitattributes").write_text(
        "sahool-brain/hot.md              merge=union\n", encoding="utf-8"
    )
    hot, archive = root / _HOT, root / _ARCHIVE
    archive.parent.mkdir(parents=True)
    hot.write_text(_ANCESTOR_HOT, encoding="utf-8")
    _archive_git(root, "add", "-A")
    _archive_git(root, "commit", "-qm", "ancestor")
    ancestor = _archive_git(root, "rev-parse", "HEAD")
    _archive_git(root, "checkout", "-qb", "code-only")
    (root / "service.py").write_text("VALUE = 1\n", encoding="utf-8")
    _archive_git(root, "add", "-A")
    _archive_git(root, "commit", "-qm", "code only")
    _archive_git(root, "checkout", "-q", "main")
    hot.write_text(_TOP + _POINTER + _MID, encoding="utf-8")
    archive.write_text(_ARCHIVED, encoding="utf-8")
    _archive_git(root, "add", "-A")
    _archive_git(root, "commit", "-qm", "archival")
    hot.write_text(_main_hot(True), encoding="utf-8")
    _archive_git(root, "commit", "-qam", "main edits a kept line after the fork")
    if not main_first:
        _archive_git(root, "checkout", "-q", "code-only")
    other = "code-only" if main_first else "main"
    _archive_git(root, "merge", "-q", "--no-ff", "--no-edit", other)
    assert (root / _HOT).read_text(encoding="utf-8") == _main_hot(True)
    return root, ancestor, _archive_git(root, "rev-parse", "HEAD")


@pytest.mark.parametrize("main_first", [True, False], ids=["pr-merge-ref", "main-into-branch"])
def test_a_code_only_branch_older_than_a_main_edit_merges_cleanly(guard, tmp_path, main_first):
    root, ancestor, merge = _code_only_merge(tmp_path, main_first=main_first)
    blocking, advisory, _ = guard.check_range(ancestor, merge, files=(_HOT,), root=root)
    assert not blocking, "\n".join(str(f) for f in blocking)
    assert "JOURNAL_MERGED" in _codes(advisory)


# The three-way rule, by content: ``base`` is the merge base, main adds a line and the branch
# adds a line after it (cut after the archival, so no side shrinks against the other).
_BASE_HOT = _TOP + _POINTER + _MID
_MAIN_LINE = "> **2026-10-21 — an entry main added after the fork, longer than the branch's**\n"
_BRANCH_LINE = "> **2026-10-20 — the branch's own entry**\n"
_MID_ON_MAIN = _MID.replace("depends on", "depends on (main)")
_MID_ON_BRANCH = _MID.replace("depends on", "depends on (branch)")


@pytest.mark.parametrize(
    "main_hot,branch_hot,merged,lost",
    [
        pytest.param(
            _MAIN_LINE + _BASE_HOT,
            _BRANCH_LINE + _BASE_HOT,
            _BRANCH_LINE + _MAIN_LINE + _BASE_HOT,
            None,
            id="every-line-kept",
        ),
        pytest.param(
            _MAIN_LINE + _BASE_HOT,
            _BRANCH_LINE + _BASE_HOT,
            _MAIN_LINE + _BASE_HOT,
            _BRANCH_LINE,
            id="readme-step-1-only-the-branch-line-forgotten",
        ),
        pytest.param(
            _MAIN_LINE + _BASE_HOT,
            _BRANCH_LINE + _BASE_HOT,
            _BRANCH_LINE + _BASE_HOT,
            _MAIN_LINE,
            id="a-line-main-added-dropped",
        ),
        pytest.param(
            _MAIN_LINE + _BASE_HOT,
            _BRANCH_LINE + _BASE_HOT,
            _BRANCH_LINE + _MAIN_LINE + _TOP + _POINTER,
            _MID,
            id="a-line-both-sides-kept-dropped",
        ),
        pytest.param(
            _BASE_HOT.replace(_MID, _MID_ON_MAIN),
            _BASE_HOT.replace(_MID, _MID_ON_BRANCH),
            _BASE_HOT.replace(_MID, _MID_ON_BRANCH),
            _MID_ON_MAIN,
            id="both-sides-edited-one-line-and-main-s-edit-dropped",
        ),
        pytest.param(
            _BASE_HOT.replace(_MID, _MID_ON_MAIN),
            _BASE_HOT.replace(_MID, _MID_ON_BRANCH),
            _BASE_HOT.replace(_MID, _MID_ON_MAIN + _MID_ON_BRANCH),
            None,
            id="both-sides-edited-one-line-and-both-kept",
        ),
        pytest.param(
            _MAIN_LINE + "\n" + _BASE_HOT,
            _BRANCH_LINE + "\n" + _BASE_HOT,
            _BRANCH_LINE + _MAIN_LINE + _BASE_HOT,
            None,
            id="a-separator-is-not-content",
        ),
        pytest.param(
            _BRANCH_LINE + _BASE_HOT,
            _BRANCH_LINE + _BASE_HOT,
            _BRANCH_LINE + _BASE_HOT,
            None,
            id="the-same-line-added-on-both-sides-kept-once",
        ),
    ],
)
@pytest.mark.parametrize("main_first", [True, False], ids=["main-first", "branch-first"])
def test_a_merge_keeps_every_line_either_side_added_since_the_merge_base(
    guard, tmp_path, main_hot, branch_hot, merged, lost, main_first
):
    """A line may be absent from a merge only because one side removed it since the merge
    base; every line either side added stays. Each side's own removals were checked in its own
    (commit, parent) pairs. The first shape is README step 1 without step 2: no pair shrinks,
    so the size rule never saw the branch's entry vanish."""
    root = _archive_init(tmp_path)
    archive = {_ARCHIVE: _OLD_A + _OLD_B}
    base = _snapshot(root, {_HOT: _BASE_HOT, **archive})
    main = _snapshot(root, {_HOT: main_hot, **archive}, base)
    branch = _snapshot(root, {_HOT: branch_hot, **archive}, base)
    parents = (main, branch) if main_first else (branch, main)
    merge = _snapshot(root, {_HOT: merged, **archive}, *parents)
    blocking, _, _ = guard.check_range(base, merge, files=(_HOT,), root=root)
    if lost is None:
        assert not blocking, "\n".join(str(f) for f in blocking)
    else:
        holders = {
            parent for parent, hot in ((main, main_hot), (branch, branch_hot)) if lost in hot
        }
        assert sorted((f.code, f.parent, f.commit) for f in blocking) == sorted(
            ("MERGE_LOST_LINES", parent, merge) for parent in holders
        ), "\n".join(str(f) for f in blocking)
        assert all(lost.strip() in f.detail for f in blocking), blocking[0].detail


def test_a_merge_with_no_single_merge_base_is_judged_per_pair(guard, tmp_path):
    """Criss-cross history has two merge bases; the three-way rule needs one, so such a merge
    (and an octopus) falls back to the per-pair rule, which never accepts a loss."""
    root = _archive_init(tmp_path)
    base = _snapshot(root, {_HOT: _BASE_HOT})
    left = _snapshot(root, {_HOT: _MAIN_LINE + _BASE_HOT}, base)
    right = _snapshot(root, {_HOT: _BRANCH_LINE + _BASE_HOT}, base)
    both = _BRANCH_LINE + _MAIN_LINE + _BASE_HOT
    cross_a = _snapshot(root, {_HOT: both}, left, right)
    cross_b = _snapshot(root, {_HOT: both}, right, left)
    assert guard.merge_base(left, right, root=root) == base
    assert guard.merge_base(cross_a, cross_b, root=root) is None


@pytest.mark.parametrize("code", ["JOURNAL_SHRANK", "MERGE_LOST_LINES"])
def test_a_hot_md_block_prints_the_readme_merge_step_not_both_parents(guard, code):
    """Review 2026-10-19, round 2: the printed tip said "rebuild from both parents" for hot.md
    too, and for hot.md that is the ``merge=union`` result ``ARCHIVED_TEXT_RESURRECTED`` blocks.
    For a journal with an archive the tip is the README step; other journals keep theirs."""
    found = guard.Finding(code, _HOT, "a" * 40, "b" * 40, "probe")
    remedy = guard.shrink_remedy([found], "b" * 40)
    assert "كلا** الوالدَين" not in remedy
    assert "sahool-brain/README.md" in remedy
    assert "أسطر فرعك وحدها" in remedy
    other = guard.Finding("JOURNAL_SHRANK", "sahool-brain/log.md", "a" * 40, "b" * 40, "probe")
    assert "كلا** الوالدَين" in guard.shrink_remedy([other], "b" * 40)


@pytest.mark.parametrize(
    "added,resurrected",
    [
        pytest.param(_OLD_B, True, id="an-archived-entry"),
        pytest.param("> **2026-10-20 — a new entry**\n", False, id="new-text"),
        pytest.param("## ماذا بعد؟\n", False, id="a-heading-the-archive-also-holds"),
        pytest.param("| ID | العنوان | الحالة |\n|---|---|---|\n", False, id="a-table-skeleton"),
    ],
)
def test_only_archived_entry_text_counts_as_resurrected(guard, tmp_path, added, resurrected):
    """The snapshot's skeleton is not archived text: measured, the first archive holds hot.md's
    standing headings and table rows (``## ماذا بعد؟``, ``|---|---|---|``), each present in all
    of the last 300 first-parent versions of hot.md on main up to 2a759d06. Re-adding one is
    normal work."""
    root = _archive_init(tmp_path)
    archive = _OLD_A + _OLD_B + "## ماذا بعد؟\n| ID | العنوان | الحالة |\n|---|---|---|\n"
    parent = _snapshot(root, {_HOT: _TOP + _POINTER + _MID, _ARCHIVE: archive})
    candidate = _snapshot(root, {_HOT: added + _TOP + _POINTER + _MID, _ARCHIVE: archive}, parent)
    blocking, _, _ = guard.check_range(parent, candidate, files=(_HOT,), root=root)
    assert _codes(blocking) == (["ARCHIVED_TEXT_RESURRECTED"] if resurrected else [])


@pytest.mark.parametrize(
    "after,resurrected",
    [
        pytest.param(_OLD_B + _TOP + _POINTER + _MID + _OLD_B, True, id="a-second-copy"),
        pytest.param(_TOP + _POINTER + _MID + _OLD_B, False, id="the-same-copy-moved"),
    ],
)
def test_a_line_counts_by_occurrence_not_by_presence(guard, tmp_path, after, resurrected):
    """A copy already in the journal is not new; a second copy of it is."""
    root = _archive_init(tmp_path)
    archive = {_ARCHIVE: _OLD_A + _OLD_B}
    parent = _snapshot(root, {_HOT: _OLD_B + _TOP + _POINTER + _MID, **archive})
    candidate = _snapshot(root, {_HOT: after, **archive}, parent)
    blocking, _, _ = guard.check_range(parent, candidate, files=(_HOT,), root=root)
    assert _codes(blocking) == (["ARCHIVED_TEXT_RESURRECTED"] if resurrected else [])


# ── which archive files count: one definition, shared with the readers ────────
#
# Review finding (2026-10-19): the guard credited an archival into ANY path under the folder
# (any depth, any extension, hidden, even a symlink blob), while the readers of the archive read
# only top-level ``*.md`` — so text could leave ``hot.md`` into a file no reader opens. The files
# that count are defined once in ``resolve_merge_conflicts``; everything under the folder stays
# strictly append-only.


@pytest.mark.parametrize(
    "path,mode,counted",
    [
        pytest.param(_ARCHIVE, "100644", True, id="hot_star_md-directly-in-the-folder"),
        pytest.param("sahool-brain/archive/2026/hot_x.md", "100644", False, id="one-level-deeper"),
        pytest.param("sahool-brain/archive/sub/deeper/hot_x.md", "100644", False, id="deeper"),
        pytest.param("sahool-brain/archive/hot_x.txt", "100644", False, id="txt"),
        pytest.param("sahool-brain/archive/hot_x.MD", "100644", False, id="upper-case-MD"),
        pytest.param("sahool-brain/archive/notes.md", "100644", False, id="not-hot_star"),
        pytest.param("sahool-brain/archive/.hidden", "100644", False, id="hidden"),
        pytest.param(_ARCHIVE, "120000", False, id="symlink-blob"),
        pytest.param(_ARCHIVE, "100755", False, id="executable"),
    ],
)
def test_only_a_regular_hot_md_file_directly_in_the_folder_funds_a_shrink(
    guard, tmp_path, path, mode, counted
):
    root = _archive_init(tmp_path)
    parent = _snapshot(root, {_HOT: _TOP + _OLD_A + _MID + _OLD_B})
    candidate = _snapshot(
        root, {_HOT: _TOP + _POINTER + _MID, path: _OLD_A + _OLD_B}, parent, modes={path: mode}
    )
    blocking, advisory, _ = guard.check_range(parent, candidate, files=(_HOT,), root=root)
    if counted:
        assert not blocking, "\n".join(str(f) for f in blocking)
        assert _codes(advisory) == ["JOURNAL_ARCHIVED"]
    else:
        assert _codes(blocking) == ["JOURNAL_SHRANK"], "\n".join(str(f) for f in blocking)


@pytest.mark.parametrize(
    "path,mode,counted",
    [
        ("sahool-brain/archive/hot_x.md", "100644", True),
        ("sahool-brain/archive/2026/hot_x.md", "100644", False),  # what `ls-tree -r` would list
        ("sahool-brain/archive/hot_2026/notes.md", "100644", False),  # `*` alone would match it
        ("sahool-brain/hot_x.md", "100644", False),
        ("sahool-brain/archive/hot_x.md", "100755", False),
        ("sahool-brain/archive/hot_x.md", "040000", False),
    ],
)
def test_counts_as_archive_holds_on_its_own(path, mode, counted):
    """The predicate does not lean on the listing that feeds it: a path one level deeper
    is refused even when a caller lists the folder recursively."""
    resolver = _load(RESOLVER, "_resolve_counts_as_archive_probe")
    assert resolver.counts_as_archive(path, mode, resolver.ARCHIVES[_HOT]) is counted


def test_a_file_under_the_folder_that_does_not_count_is_still_append_only(guard, tmp_path):
    other = "sahool-brain/archive/2026/notes.txt"
    root = _archive_init(tmp_path)
    parent = _snapshot(root, {_HOT: _TOP, other: _OLD_A + _OLD_B})
    candidate = _snapshot(root, {_HOT: _TOP, other: _OLD_A}, parent)
    blocking, _, _ = guard.check_range(parent, candidate, files=(_HOT,), root=root)
    assert [(f.code, f.path) for f in blocking] == [("ARCHIVE_REWRITTEN", other)]


def test_the_guard_and_the_readers_see_the_same_archive_files(guard, tmp_path):
    """The git listing (guard) and the disk listing (readers) go through one predicate."""
    import os

    resolver = _load(RESOLVER, "_resolve_counted_archive_probe")
    folder = resolver.ARCHIVES[_HOT]
    root = _archive_init(tmp_path)
    (root / folder / "2026").mkdir(parents=True)
    for name in ("2026/hot_b.md", "hot_c.txt", "hot_d.MD", ".hidden", "hot_exec.md", _ARCHIVE):
        (root / (name if name == _ARCHIVE else folder + name)).write_text("x\n", encoding="utf-8")
    (root / folder / "hot_exec.md").chmod(0o755)
    os.symlink(Path(_ARCHIVE).name, root / folder / "hot_link.md")
    _archive_git(root, "add", "-A")
    _archive_git(root, "commit", "-qm", "decoys")
    on_disk = [
        p.relative_to(root).as_posix()
        for p in resolver.counted_archive_files(root / folder, folder)
    ]
    assert on_disk == guard.counted_archives("HEAD", folder, root=root) == [_ARCHIVE]


# Review 2026-10-19, round 2: a plain mode change (100644 -> 100755, same bytes) took the archive
# out of the counted set and no rule saw it. Its bytes stayed a prefix, so the archive rule
# passed; the resurrection rule read only the archives that count at the commit; and the readers
# (``counted_archive_files``) stopped reading it. Measured on the real files: chmod +x alone
# passed, and chmod +x with five archived entries re-added to hot.md (7,336 bytes) passed too,
# while the same five lines without the chmod were ``ARCHIVED_TEXT_RESURRECTED``.


@pytest.mark.parametrize("mode", ["100755", "120000"], ids=["executable", "symlink-blob"])
@pytest.mark.parametrize(
    "readd,codes",
    [
        pytest.param(False, ["ARCHIVE_UNCOUNTED"], id="mode-change-alone"),
        pytest.param(
            True,
            ["ARCHIVED_TEXT_RESURRECTED", "ARCHIVE_UNCOUNTED"],
            id="mode-change-and-archived-lines-re-added",
        ),
    ],
)
def test_a_counted_archive_may_not_stop_counting(guard, tmp_path, mode, readd, codes):
    """Same path, same bytes, another mode: the archive leaves what the readers read."""
    root = _archive_init(tmp_path)
    archived_tree = {_HOT: _TOP + _POINTER + _MID, _ARCHIVE: _OLD_A + _OLD_B}
    parent = _snapshot(root, archived_tree)
    files = dict(archived_tree)
    if readd:
        files[_HOT] = _OLD_B + files[_HOT]
    candidate = _snapshot(root, files, parent, modes={_ARCHIVE: mode})
    blocking, _, _ = guard.check_range(parent, candidate, files=(_HOT,), root=root)
    assert sorted(_codes(blocking)) == sorted(codes), "\n".join(str(f) for f in blocking)
    assert [f.path for f in blocking if f.code == "ARCHIVE_UNCOUNTED"] == [_ARCHIVE]


def test_a_file_that_never_counted_may_change_mode(guard, tmp_path):
    """The rule is about leaving the counted set, not about modes: an executable file under the
    folder was never an archive, so making it a regular one takes nothing from a reader."""
    root = _archive_init(tmp_path)
    tree = {_HOT: _TOP + _POINTER + _MID, _ARCHIVE: _OLD_A + _OLD_B}
    parent = _snapshot(root, tree, modes={_ARCHIVE: "100755"})
    candidate = _snapshot(root, tree, parent)
    blocking, _, _ = guard.check_range(parent, candidate, files=(_HOT,), root=root)
    assert not blocking, "\n".join(str(f) for f in blocking)


# ── the size budget: a ratchet, never raised ────────────────────────────────


def _budget(max_bytes: object) -> str:
    return (
        json.dumps(
            {
                "schema": "sahool.brain-journal-budget",
                "version": 1,
                "budgets": {_HOT: {"max_bytes": max_bytes}},
            },
            indent=2,
        )
        + "\n"
    )


@pytest.mark.parametrize(
    "base_limit,head_limit,code",
    [
        pytest.param(100, 120, "BUDGET_RAISED", id="raised"),
        pytest.param(100, 100, None, id="unchanged"),
        pytest.param(100, 80, None, id="lowered"),
    ],
)
def test_the_budget_never_rises(guard, tmp_path, base_limit, head_limit, code):
    root = _archive_init(tmp_path)
    base = _snapshot(root, {_HOT: _TOP, _BUDGET: _budget(base_limit)})
    head = _snapshot(root, {_HOT: _TOP, _BUDGET: _budget(head_limit)}, base)
    blocking, _ = guard.check_budget(base, head, root=root)
    assert _codes(blocking) == ([code] if code else [])


@pytest.mark.parametrize("excess,code", [(1, "BUDGET_EXCEEDED"), (0, None)])
def test_hot_md_may_not_exceed_its_budget_at_head(guard, tmp_path, excess, code):
    root = _archive_init(tmp_path)
    limit = len((_TOP + _MID).encode())
    head_text = _TOP + _MID + ("x" * excess)
    base = _snapshot(root, {_HOT: _TOP, _BUDGET: _budget(limit)})
    head = _snapshot(root, {_HOT: head_text, _BUDGET: _budget(limit)}, base)
    blocking, _ = guard.check_budget(base, head, root=root)
    assert _codes(blocking) == ([code] if code else [])
    if code:
        assert "sahool-brain/archive/" in blocking[0].detail, "the remedy is archival, not a raise"


@pytest.mark.parametrize(
    "base_files,head_files,code",
    [
        pytest.param({_BUDGET: _budget(100)}, {}, "BUDGET_ABSENT_AT_HEAD", id="budget-deleted"),
        pytest.param({}, {}, "BUDGET_ABSENT_AT_HEAD", id="never-declared-is-not-a-pass"),
        pytest.param(
            {_BUDGET: _budget(100)},
            {_BUDGET: '{"budgets": {}}\n'},
            "BUDGET_RAISED",
            id="journal-dropped-from-budget",
        ),
        pytest.param({}, {_BUDGET: "{not json"}, "BUDGET_UNREADABLE", id="malformed"),
        pytest.param({}, {_BUDGET: _budget(100)}, None, id="introduced"),
    ],
)
def test_a_missing_or_unreadable_budget_fails_closed(guard, tmp_path, base_files, head_files, code):
    root = _archive_init(tmp_path)
    base = _snapshot(root, {_HOT: _TOP, **base_files})
    head = _snapshot(root, {_HOT: _TOP, **head_files}, base)
    blocking, advisory = guard.check_budget(base, head, root=root)
    assert _codes(blocking) == ([code] if code else [])
    if code is None:
        assert _codes(advisory) == ["BUDGET_INTRODUCED"]


@pytest.mark.parametrize(
    "limit",
    [True, False, 100.0, 100.9, "100", -1, None, [], {}, float("inf"), float("nan")],
    ids=[
        "true",
        "false",
        "integral-float",
        "fraction",
        "string",
        "negative",
        "null",
        "list",
        "object",
        "infinity",
        "nan",
    ],
)
def test_budget_limits_are_exact_nonnegative_integers(guard, tmp_path, limit):
    """Malformed policy is not a zero cap or an implicit integer conversion."""
    root = _archive_init(tmp_path)
    base = _snapshot(root, {_HOT: "", _BUDGET: _budget(100)})
    head = _snapshot(root, {_HOT: "", _BUDGET: _budget(limit)}, base)
    blocking, _ = guard.check_budget(base, head, root=root)
    assert _codes(blocking) == ["BUDGET_UNREADABLE"]


@pytest.mark.parametrize("limit", [0, 10])
def test_an_empty_regular_journal_is_measured_as_zero_bytes(guard, tmp_path, limit):
    root = _archive_init(tmp_path)
    head = _snapshot(root, {_HOT: "", _BUDGET: _budget(limit)})
    blocking, _ = guard.check_budget(head, head, root=root)
    assert not blocking


@pytest.mark.parametrize("at", ["base", "head"])
@pytest.mark.parametrize("duplicate", ["root", "journal", "limit"])
def test_duplicate_budget_keys_fail_closed_at_either_end(guard, tmp_path, at, duplicate):
    """A second copy must not silently select a different policy during a merge."""
    policies = {
        "root": '{"budgets": {}, "budgets": {"sahool-brain/hot.md": {"max_bytes": 100}}}',
        "journal": '{"budgets": {"sahool-brain/hot.md": {"max_bytes": 50}, '
        '"sahool-brain/hot.md": {"max_bytes": 100}}}',
        "limit": '{"budgets": {"sahool-brain/hot.md": {"max_bytes": 50, "max_bytes": 100}}}',
    }
    root = _archive_init(tmp_path)
    base = _snapshot(
        root, {_HOT: "", _BUDGET: policies[duplicate] if at == "base" else _budget(100)}
    )
    head = _snapshot(
        root, {_HOT: "", _BUDGET: policies[duplicate] if at == "head" else _budget(100)}, base
    )
    blocking, _ = guard.check_budget(base, head, root=root)
    assert _codes(blocking) == ["BUDGET_UNREADABLE"]


@pytest.mark.parametrize(
    "field,value", [("schema", "other"), ("version", 2), ("version", True), ("version", 1.0)]
)
def test_declared_budget_schema_and_version_must_be_supported(guard, tmp_path, field, value):
    root = _archive_init(tmp_path)
    doc = json.loads(_budget(100))
    doc[field] = value
    head = _snapshot(root, {_HOT: "", _BUDGET: json.dumps(doc)})
    blocking, _ = guard.check_budget(None, head, root=root)
    assert _codes(blocking) == ["BUDGET_UNREADABLE"]


def test_legacy_minimal_budget_shape_remains_supported(guard, tmp_path):
    """The separate journal-history repair utility uses this minimal public input shape."""
    root = _archive_init(tmp_path)
    head = _snapshot(
        root, {_HOT: "", _BUDGET: '{"budgets": {"sahool-brain/hot.md": {"max_bytes": 100}}}'}
    )
    blocking, _ = guard.check_budget(None, head, root=root)
    assert not blocking


@pytest.mark.parametrize("base_policy", [None, '{"budgets": {}}'])
def test_an_empty_policy_cannot_leave_hot_md_unbudgeted(guard, tmp_path, base_policy):
    root = _archive_init(tmp_path)
    base_files = {_HOT: _TOP}
    if base_policy is not None:
        base_files[_BUDGET] = base_policy
    base = _snapshot(root, base_files)
    head = _snapshot(root, {_HOT: _TOP, _BUDGET: '{"budgets": {}}'}, base)
    blocking, _ = guard.check_budget(base, head, root=root)
    assert _codes(blocking) == ["BUDGET_REQUIRED_TARGET_ABSENT"]
    assert blocking[0].path == _HOT


@pytest.mark.parametrize(
    "target",
    [
        "",
        "/hot.md",
        "../hot.md",
        "sahool-brain/./hot.md",
        "sahool-brain//hot.md",
        "sahool-brain\\hot.md",
        "sahool-brain/\ud800.md",
        "sahool-brain/\udfff.md",
        "sahool-brain/\udc80.md",
    ],
)
def test_budget_targets_use_canonical_repository_paths(guard, tmp_path, target):
    root = _archive_init(tmp_path)
    doc = json.loads(_budget(100))
    doc["budgets"][target] = {"max_bytes": 100}
    head = _snapshot(root, {_HOT: "", _BUDGET: json.dumps(doc)})
    blocking, _ = guard.check_budget(None, head, root=root)
    assert _codes(blocking) == ["BUDGET_UNREADABLE"]


def test_budget_targets_accept_valid_unicode_scalar_paths(guard, tmp_path):
    """JSON surrogate pairs decode to a real UTF-8 path; lone surrogates do not."""
    root = _archive_init(tmp_path)
    target = "sahool-brain/" + chr(0x1F33E) + ".md"
    doc = json.loads(_budget(100))
    doc["budgets"][target] = {"max_bytes": 5}
    head = _snapshot(root, {_HOT: "", target: b"entry", _BUDGET: json.dumps(doc)})
    blocking, _ = guard.check_budget(None, head, root=root)
    assert not blocking


@pytest.mark.parametrize("path", [_BUDGET, _HOT], ids=["policy", "journal"])
def test_budget_measurement_does_not_accept_symlinks_as_regular_files(guard, tmp_path, path):
    root = _archive_init(tmp_path)
    files = {_HOT: "large.md", "sahool-brain/large.md": "x" * 1000, _BUDGET: _budget(100)}
    head = _snapshot(root, files, modes={path: "120000"})
    blocking, _ = guard.check_budget(None, head, root=root)
    assert _codes(blocking) == [
        "BUDGET_UNREADABLE" if path == _BUDGET else "BUDGET_TARGET_UNREADABLE"
    ]


def test_a_directory_is_not_a_budgeted_journal(guard, tmp_path):
    root = _archive_init(tmp_path)
    head = _snapshot(root, {_HOT + "/entry.md": "x" * 1000, _BUDGET: _budget(1000)})
    blocking, _ = guard.check_budget(None, head, root=root)
    assert _codes(blocking) == ["BUDGET_TARGET_UNREADABLE"]


def test_executable_regular_files_still_have_measurable_bytes(guard, tmp_path):
    root = _archive_init(tmp_path)
    head = _snapshot(
        root, {_HOT: _TOP, _BUDGET: _budget(100)}, modes={_HOT: "100755", _BUDGET: "100755"}
    )
    blocking, _ = guard.check_budget(head, head, root=root)
    assert not blocking


@pytest.mark.parametrize("which", ["base", "head"])
def test_an_unreadable_budget_ref_is_not_an_absent_policy(guard, tmp_path, which):
    root = _archive_init(tmp_path)
    head = _snapshot(root, {_HOT: "", _BUDGET: _budget(100)})
    refs = {"base": head, "head": head}
    refs[which] = "missing-ref"
    blocking, _ = guard.check_budget(**refs, root=root)
    assert _codes(blocking) == ["BUDGET_UNREADABLE"]


@pytest.mark.parametrize("extra,expected", [(b"", []), (b"x", ["BUDGET_EXCEEDED"])])
def test_budget_counts_utf8_and_crlf_bytes_from_the_committed_object(
    guard, tmp_path, extra, expected
):
    root = _archive_init(tmp_path)
    content = "سهول\r\n".encode()
    head = _snapshot(root, {_HOT: content + extra, _BUDGET: _budget(len(content))})
    (root / _HOT).parent.mkdir(parents=True)
    (root / _HOT).write_bytes(b"")
    (root / _BUDGET).parent.mkdir(parents=True)
    (root / _BUDGET).write_text(_budget(1000), encoding="utf-8")
    blocking, _ = guard.check_budget(head, head, root=root)
    assert _codes(blocking) == expected


@pytest.mark.parametrize("path", [_BUDGET, _HOT], ids=["policy", "journal"])
def test_an_unreadable_blob_is_not_a_missing_or_empty_budget_input(
    guard, tmp_path, monkeypatch, path
):
    root = _archive_init(tmp_path)
    head = _snapshot(root, {_HOT: _TOP, _BUDGET: _budget(100)})
    missing_oid = _archive_git(root, "rev-parse", f"{head}:{path}")
    original_git = guard._git

    def fail_read(*args, root):
        if args == ("cat-file", "blob", missing_oid):
            return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"unreadable object")
        return original_git(*args, root=root)

    monkeypatch.setattr(guard, "_git", fail_read)
    blocking, _ = guard.check_budget(None, head, root=root)
    assert _codes(blocking) == [
        "BUDGET_UNREADABLE" if path == _BUDGET else "BUDGET_TARGET_UNREADABLE"
    ]
    assert "unreadable object" in blocking[0].detail


@pytest.mark.parametrize("kind", ["absent", "symlink"])
def test_cli_never_reports_an_unmeasured_journal_as_zero_bytes(
    guard, tmp_path, monkeypatch, capsys, kind
):
    root = _archive_init(tmp_path)
    base = _snapshot(root, {_HOT: "", _BUDGET: _budget(100)})
    files = {_BUDGET: _budget(100)}
    if kind == "symlink":
        files[_HOT] = "large.md"
    head = _snapshot(root, files, base, modes={_HOT: "120000"})
    original_git = guard._git
    original_check_budget = guard.check_budget
    monkeypatch.setattr(guard, "ROOT", root)
    monkeypatch.setattr(guard, "_git", lambda *args, root=root: original_git(*args, root=root))
    monkeypatch.setattr(guard, "check_range", lambda base, head: ([], [], 0))
    monkeypatch.setattr(
        guard, "check_budget", lambda base, head: original_check_budget(base, head, root=root)
    )
    assert guard.main(["--base", base, "--head", head]) == 1
    output = capsys.readouterr()
    assert "غير مقاس / 100" in output.out
    assert "0 / 100" not in output.out
    assert "BUDGET_TARGET_" in output.err


@pytest.mark.parametrize("over_budget", [True, False], ids=["exceeded", "within"])
def test_the_command_line_exit_carries_the_budget_findings(guard, monkeypatch, capsys, over_budget):
    """``main()`` adds the budget findings to the blocking list it exits on.

    Found by mutation (2026-10-19): emptying ``budget_blocking`` in ``main()`` survived every
    test, because the budget tests call ``check_budget`` directly. The CLI is what CI runs.
    """
    found = guard.Finding("BUDGET_EXCEEDED", _HOT, "-", "HEAD", "probe: over the budget")
    monkeypatch.setattr(guard, "check_range", lambda base, head: ([], [], 0))
    monkeypatch.setattr(
        guard, "check_budget", lambda base, head: ([found] if over_budget else [], [])
    )
    code = guard.main(["--base", "HEAD", "--head", "HEAD"])
    out = capsys.readouterr()
    if over_budget:
        assert code == 1, out.out + out.err
        assert "BUDGET_EXCEEDED" in out.err
    else:
        assert code == 0, out.out + out.err
        assert "brain_append_only_guard_ok" in out.out


@pytest.mark.parametrize(
    "journal,tip",
    [
        pytest.param(_HOT, "أسطر فرعك وحدها", id="hot-md-the-readme-step"),
        pytest.param("sahool-brain/log.md", "كلا** الوالدَين", id="log-md-both-parents"),
    ],
)
def test_the_printed_remedy_of_a_dip_at_the_head(guard, monkeypatch, capsys, journal, tip):
    """What ``main()`` prints, not what ``shrink_remedy`` returns when called by hand.

    Found in review round 2 (2026-10-19): ``main()`` passed the head SHA as bytes, so no
    finding ever matched it and a dip at the head was also told it is carved in history and
    needs a force-push.
    """
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()
    found = guard.Finding("JOURNAL_SHRANK", journal, "a" * 40, head, "probe")
    monkeypatch.setattr(guard, "check_range", lambda base, head_ref: ([found], [], 1))
    monkeypatch.setattr(guard, "check_budget", lambda base, head_ref: ([], []))
    assert guard.main(["--base", "HEAD", "--head", "HEAD"]) == 1
    err = capsys.readouterr().err
    assert tip in err, err
    assert "محفورٌ في التاريخ" not in err, err


def test_the_committed_budget_holds_on_this_tree(guard):
    """The live number: hot.md at this tree fits the committed budget, which is a decision."""
    import json

    doc = json.loads((ROOT / _BUDGET).read_text(encoding="utf-8"))
    limit = doc["budgets"][_HOT]["max_bytes"]
    size = (ROOT / _HOT).stat().st_size
    assert size <= limit, f"hot.md is {size:,} bytes, budget {limit:,}"
    registry = json.loads(
        (ROOT / "docs/architecture/claim_base_registry.json").read_text(encoding="utf-8")
    )
    assert Path(_BUDGET).name in registry["decided"], "the budget is an owner decision"
    assert doc.get("adjudicated_on"), "a decision carries its date"


# ── what the guard reads: the objects as stored, never a replace ref ─────────
#
# `git replace` (refs/replace/*) makes every ordinary git read return another object in
# place of the one named: `git show <commit>:<path>` reads the replacement's tree, or the
# replacement blob. A clone or a mirror that holds such a ref could show the guard a
# journal that grew where the commit itself deleted text. CI's checkout does not fetch
# replace refs; a local preflight or a mirror can hold one. Synthetic objects, no skips.

_LOG = "sahool-brain/log.md"
_LOG_BEFORE = "line 1\nline 2\n"
_LOG_SHRUNK = "line 1\n"
_LOG_DECOY = "line 1\nline 2\nline 3\n"


def _shrink_behind_a_replace_ref(tmp_path: Path, replaced: str) -> tuple[Path, str, str]:
    """A commit that deletes a journal line, and a replace ref that shows a grown journal."""
    root = _archive_init(tmp_path)
    parent = _snapshot(root, {_LOG: _LOG_BEFORE})
    shrunk = _snapshot(root, {_LOG: _LOG_SHRUNK}, parent)
    if replaced == "commit":
        decoy = _snapshot(root, {_LOG: _LOG_DECOY}, parent)
        _archive_git(root, "replace", shrunk, decoy)
    else:
        real = _archive_git(root, "rev-parse", f"{shrunk}:{_LOG}")
        decoy = _archive_git(root, "hash-object", "-w", "--stdin", data=_LOG_DECOY.encode())
        _archive_git(root, "replace", real, decoy)
    return root, parent, shrunk


@pytest.mark.parametrize("replaced", ["commit", "blob"])
def test_a_replace_ref_cannot_hide_a_shrink(guard, tmp_path, monkeypatch, replaced):
    """The pair is judged on the commit's own objects, whatever refs/replace/ says."""
    # The caller's environment does not decide this: the guard must set the switch itself.
    monkeypatch.delenv("GIT_NO_REPLACE_OBJECTS", raising=False)
    root, parent, shrunk = _shrink_behind_a_replace_ref(tmp_path, replaced)
    # The replace ref is live, or this test would prove nothing: a plain read sees the decoy.
    assert _archive_git(root, "show", f"{shrunk}:{_LOG}") == _LOG_DECOY.rstrip("\n")
    blocking, _, pairs = guard.check_range(parent, shrunk, files=(_LOG,), archives={}, root=root)
    assert pairs == 1
    assert _codes(blocking) == ["JOURNAL_SHRANK"], "\n".join(str(f) for f in blocking)
    assert blocking[0].commit == shrunk
    assert "14 ← 7" in blocking[0].detail, blocking[0].detail


_SUBPROCESS_STARTS = frozenset(
    {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}
)
_OS_STARTS = ("system", "popen", "exec", "spawn", "posix_spawn")


def _process_calls_outside_git(source: str) -> list[int]:
    """Lines of ``source`` that could start a process without passing through ``_git``.

    ``subprocess.<a call that starts a process>``, a name taken out of ``subprocess`` by
    ``from subprocess import``, the module under another name (``import subprocess as``),
    and the ``os`` calls that start a process (``system``, ``popen``, ``exec*``, ``spawn*``).
    """
    import ast

    tree = ast.parse(source)
    helper = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_git"
    )
    inside = {id(node) for node in ast.walk(helper)}
    found = []
    for node in ast.walk(tree):
        if id(node) in inside:
            continue
        if isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            found.append(node.lineno)
        elif isinstance(node, ast.Import) and any(
            alias.name == "subprocess" and alias.asname for alias in node.names
        ):
            found.append(node.lineno)
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            module, name = node.value.id, node.attr
            if (module == "subprocess" and name in _SUBPROCESS_STARTS) or (
                module == "os" and name.startswith(_OS_STARTS)
            ):
                found.append(node.lineno)
    return sorted(found)


def test_every_git_call_of_the_guard_goes_through_the_one_helper():
    """``_git`` is where replace refs are switched off, so no git call may bypass it."""
    outside = _process_calls_outside_git(GUARD.read_text(encoding="utf-8"))
    assert not outside, f"git run outside _git (no GIT_NO_REPLACE_OBJECTS) at lines {outside}"


_SHOW = "'git', 'show', 'HEAD:sahool-brain/log.md'"


@pytest.mark.parametrize(
    "bypass",
    [
        pytest.param(f"subprocess.run([{_SHOW}])", id="run"),
        pytest.param(f"subprocess.check_output([{_SHOW}])", id="check_output"),
        pytest.param("subprocess.getoutput('git show HEAD:sahool-brain/log.md')", id="getoutput"),
        pytest.param(
            "subprocess.getstatusoutput('git show HEAD:sahool-brain/log.md')", id="getstatusoutput"
        ),
        pytest.param("from subprocess import check_output", id="from-import"),
        pytest.param("import subprocess as sp", id="aliased-import"),
        pytest.param("os.system('git show HEAD:sahool-brain/log.md')", id="os.system"),
        pytest.param("os.popen('git show HEAD:sahool-brain/log.md')", id="os.popen"),
        pytest.param(f"os.execvp('git', [{_SHOW}])", id="os.exec"),
        pytest.param(f"os.spawnvp(os.P_WAIT, 'git', [{_SHOW}])", id="os.spawn"),
        pytest.param(f"os.posix_spawnp('git', [{_SHOW}], {{}})", id="os.posix_spawn"),
    ],
)
def test_the_one_helper_check_sees_each_way_around_it(bypass):
    """A git call planted outside ``_git`` is found, on the line where it was planted."""
    source = GUARD.read_text(encoding="utf-8").rstrip("\n")
    planted_line = len(source.splitlines()) + 2
    found = _process_calls_outside_git(f"{source}\n\n{bypass}\n")
    assert found == [planted_line], f"{bypass!r} slipped past the check: {found}"
