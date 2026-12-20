"""Test files that run only when CI names them: keep every one named.

pytest.ini limits testpaths to tests_v9, so ``services/<name>/test_*.py`` runs only when a
workflow step, or a script a step calls, passes its path or its directory to pytest. On
main at 9accb437 two passing files were named by neither and so ran nowhere: supervisor-agent
``test_remote_sensing_skill_observation.py`` (12 tests) and qdrant-seed
``test_seed_claim_provenance.py`` (2). The lab also showed that removing a supervisor file
from its group went unnoticed (receipt c10-1961-v1, mutants Z04 and B4).

A directory argument covers every test file under it: Runtime Real Smoke runs
``services/edge-inference/tests`` through ``scripts/ci/runtime_real_smoke.sh``, the one
pull_request job that installs onnxruntime, which ``test_onnx_batch_contract.py`` needs. A
script counts only where a step executes it (``bash scripts/ci/x.sh`` or ``scripts/ci/x.sh``
at the start of a line), not where a step merely mentions it.

A command covers a file when it names the file or a directory above it, and does not take it
out again with ``--ignore``, ``--ignore=``, ``--ignore-glob`` (whatever the pattern starts
with, matching the file or a directory above it) or ``--deselect``. pytest 9 runs a path
named outright even when an ignore matches that same path; here such a line does not count,
so it has to be rewritten rather than trusted. pytest drops every test whose id starts with
the ``--deselect`` operand (measured on pytest 9: ``services/x/t`` drops every file whose
path starts so, and ``test_a.py::test`` every test whose name does), so a file is out when
its id and the operand share a start in either direction: the start of its path, the file
itself, or any id inside it, even one test's. Other files stay covered (hospital verdict on
PR 1976).

A command counts only when every word it gives pytest is understood (hospital verdict on
carrier C11). Understood are: paths; the exclusions above, with an operand written relative
to the repository root (``./`` is dropped; an empty, absolute, ``..`` or expanded operand
cannot be matched to a file, so the command is out); the options in FLAG and VALUED, which
change neither what is collected nor whether it runs; and ``-p no:cacheprovider`` and
``-o addopts=`` with exactly those values. Anything else puts the command out instead of
being guessed at: ``-k`` and ``-m`` in every spelling, ``--collect-only``, ``--setup-plan``,
``--fixtures``, ``--version``, ``-o`` rewriting the ini, ``-p`` switching a plugin on or
off, a bare ``--cov`` (which takes the next word as its source), any word the shell or the
runner expands (``$VAR``, ``"$@"``, ``${{ }}`` outside the value of a listed option), and a
``|``, ``||``, ``&`` or ``&&`` after the command: the shell does not stop at a failure left
of any of them (hospital verdict on PR 1976: ``pytest X && echo ok || true`` exits 0).
Redirections are dropped and ``;`` ends the command, unless a word that closes a compound
follows on the line (``; } || true``). Adding an option to a command that covers a listed
service means adding it to FLAG or VALUED here, deliberately. One test runs real pytest on
the rejected forms, so the reading here cannot drift from what pytest does (counter-review
of PR 1963, CR-01; lab mutant W13). Only what follows ``pytest`` or ``run_group`` is read
as pytest's, so the interpreter's own ``python -m`` is not a filter.

``run_group`` is a shell function, so its calls carry paths only and the options sit on the
one pytest line of its body, the line that takes ``"$@"``. Those options are read in front
of every call; a text with no such function, more than one, or more than one such line is
not read at all. Whether the body passes pytest's failure on is not read from its text: one
test runs each body under ``bash -e`` with a stand-in for python and requires the step to
stop on a failure, on a skip and on an empty run. bash runs a function before a program of
the same name, so a text that defines ``run_group`` a second time in any form
(``run_group() { true; }`` on one line, ``function run_group``), or a function named
``pytest``, ``py.test``, ``python`` or ``python3``, is not read either (lab receipt 1976-v2,
A05).

PYTEST_ADDOPTS from the workflow, job or step ``env`` (the nearest wins) is read as options
in front of every pytest command under it, scripts included (lab mutant W17); a value that
is an expression is a word nobody can read. A step whose text, or a script it mentions
(however the script is run), mentions PYTEST_ADDOPTS outside a comment may set it for itself
or, through ``GITHUB_ENV``, for every later step of the job: that step and the steps after
it do not count.

``addopts`` in the root pytest.ini is read the same way, in front of the environment's
options, unless the command or the environment empties it with ``-o addopts=`` (lab receipt
c11-1973-v1, probe P16). Only the root pytest.ini is read. pytest takes the first
configuration file it finds from the directory its arguments share upwards, so a file is
out when one sits in any directory between it and the root (``pytest.toml``,
``.pytest.toml``, ``pytest.ini``, ``.pytest.ini`` as they are; ``pyproject.toml``,
``tox.ini`` and ``setup.cfg`` when they carry pytest's section), and every file is out when
a ``pytest.toml`` or ``.pytest.toml`` stands beside the root pytest.ini, which pytest reads
first (lab receipt 1976-v2, B01: a ``pytest.ini`` in ``services/auth/tests`` with
``--collect-only``). What such a file says is not read. A ``conftest.py`` that drops files
from collection is not looked for.

Only workflows that run on every ``pull_request`` to main count. A file named only in a
workflow that runs by hand or on a schedule does not gate a change (lab receipt 1963-v1,
mutant W5), and neither does one whose trigger has a ``paths`` or ``paths-ignore`` filter, a
branch filter that leaves main out, or ``types`` without ``opened`` and ``synchronize`` (lab
mutants W15 and W16).

A job or a step with an ``if:`` counts only when the condition is one that holds on every
pull_request run that reaches it (``always()``, ``success()``, ``!cancelled()``, ``true``).
Any other condition is not evaluated, so its commands do not count: ``if: false`` leaves the
path in the text and runs nothing (CR-02). A job that ``needs`` another counts only when
every job it needs, however far back, always runs too, because a skipped job skips the jobs
that need it; ``always()`` and ``!cancelled()`` on the job itself run it regardless (probe
P11). A job or step with ``continue-on-error`` set to
anything but false does not count either: its failure is waved through.

In shell text a command counts only where the shell is known to stop at its failure
(hospital verdict on PR 1976). A step runs under ``bash -e`` when it names no shell or
``shell: bash`` (its own, else the job's default, else the workflow's); under any other
shell it does not count. A script runs in a shell of its own: its commands count only after
its own ``set -e`` / ``set -o errexit`` outside every ``if``, and only when the line that
executes it does not hide its result (``bash scripts/ci/x.sh || true``). Not followed, so
not counted: a branch under a literal ``if false`` / ``if ! true`` (alone or ``&&``-ed with
anything) or the ``else`` of ``if true`` (lab mutant W11); the body of a loop, a ``case``, a
function, a ``{ }`` group, a ``( )`` subshell or substitution left open at the end of a
line, and a here-document; an ``if`` whose ``fi`` is followed by anything (``fi || true``);
whatever follows an ``exit`` outside every ``if``; whatever follows a ``set`` that unsets
errexit, wherever it stands on its line and whatever other options it carries (``set +e``,
``set -u +e``, ``set +o errexit``, ``shopt -u -o errexit``; lab receipt 1976-v2, S01), and
the whole text when one sits in a body that is not followed; and a
text with a ``trap`` anywhere in it, which can rewrite the exit status. One test runs real
bash on each of these forms and on the forms that still count, so the reading here cannot
drift from what the shell does.

Paths are read from the repository root, where a step starts: a step with a
``working-directory`` (its own or a default) does not count, and neither does a text with a
``cd`` or ``pushd`` anywhere in it.

Still not seen: other shell conditions (``if [ -n "$X" ]``) are not evaluated and count as
reachable; ``eval``, ``source``, an alias, a function named like any other command the
text uses (``exit``, ``set``, ``bash``), an ``exit`` that is not the first word of a line
outside every ``if``, a ``cd`` or ``trap`` that is not the first word of its line, and a
compound opened in the middle of a line are not read; and an action (``uses:``) that sets
the environment is not seen. No job runs here: this reads what the
workflows say, and the proof that a file ran is its job's own log.

This covers the services whose service-local files are all named today. soil-service has its
own guard (test_soil_service_tests_are_wired.py). Services left out run their tests by glob
in their own jobs (decision-service, raster-service) or were not traced here, which this
file does not claim to have measured.
"""

from __future__ import annotations

import configparser
import os
import posixpath
import re
import shlex
import subprocess
import sys
from fnmatch import fnmatch
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
EXCLUDING = frozenset({"--ignore", "--ignore-glob", "--deselect"})
# Everything a command gives pytest has to be understood before the command counts. These
# leave what is collected and run alone; anything else is not read, so the command is out.
FLAG = re.compile(r"^(?:-[qvsxl]+|-r[A-Za-z]+|--cov-append)$")
VALUED = frozenset(
    {
        "--cov-config",
        "--cov-report",
        "--cov-fail-under",
        "--junitxml",
        "--tb",
        "-n",
        "--maxprocesses",
    }
)
# -p can switch collection off and -o can rewrite the ini: only the one value the tree uses.
PINNED = {"-p": "no:cacheprovider", "-o": "addopts="}
RUNNER = frozenset({"pytest", "run_group"})
EXPRESSION = re.compile(r"\$\{\{.*?\}\}")
REDIRECT = re.compile(r"\s\d*[<>]+(?:&\d+|\s*[^\s;|&()<>]+)")
WRAPPER = re.compile(r"^\s*run_group\s*\(\)\s*\{\n(.*?)^\s*\}\s*$", re.MULTILINE | re.DOTALL)
ALWAYS = frozenset({"always()", "success()", "!cancelled()", "true"})
# Of those, the ones that also hold when a job this one needs was skipped.
WHATEVER_NEEDS_DID = frozenset({"always()", "!cancelled()"})
IF = re.compile(r"^\s*if\s+(.*?)\s*(?:;\s*then\s*)?$")
FALSE = re.compile(r"^(?:false|!\s*true)$")
# run_group, pytest, python -m pytest, and "$PYTHON_BIN" -m pytest in scripts.
COMMAND = re.compile(r'^\s*(?:run_group|pytest|(?:python3?|"?\$\{?\w+\}?"?) -m pytest)(?:\s|$)')
SCRIPT = re.compile(r"^\s*(?:bash\s+)?(scripts/ci/[\w.-]+\.sh)(?=[\s;]|$)", re.MULTILINE)
SERVICES = (
    "ai_agronomist",
    "auth",
    "edge-inference",
    "field-segmentation",
    "guardrails-engine",
    "indicators-service",
    "knowledge-graph",
    "mcp_servers",
    "odoo-bridge",
    "qdrant-seed",
    "rag-retrieval",
    "supervisor-agent",
    "tts-service",
    "video-processor",
)


Command = tuple[frozenset[str], frozenset[str], frozenset[str]]
# Words that close a compound command, and the openers the guard does not follow into.
MENTIONED = re.compile(r"scripts/ci/[\w.-]+\.sh")
CLOSING = frozenset({"}", "fi", "done", "esac"})
HEREDOC = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)(\w+)\1")
# ``cd`` moves the directory pytest resolves its paths against; ``trap`` can rewrite the status.
UNREAD = re.compile(r"^\s*(?:cd|pushd|trap)(?:\s|$)")
ERREXIT_ON = re.compile(r"^\s*set\s+(?:-[A-Za-z]*e[A-Za-z]*(?:\s|$)|(?:-\w+\s+)*-o\s+errexit\b)")
# ``set`` or ``shopt`` with its words, wherever on the line it stands.
BUILTIN = re.compile(r"(?<![\w.-])(set|shopt)((?:[ \t]+[^\s;&|()]+)*)")
# Commands the guard reads by name: a function of the same name runs in their place.
READ_BY_NAME = frozenset({"run_group", "pytest", "py.test", "python", "python3"})
DEFINED = re.compile(r"(?<![\w.-])(?:function[ \t]+([\w.-]+)|([\w.-]+)[ \t]*\([ \t]*\))")
# Files pytest takes its configuration from, in the order it looks for them, and the
# section each needs before pytest takes it (none: the file is taken as it is).
CONFIGURATION = {
    "pytest.toml": None,
    ".pytest.toml": None,
    "pytest.ini": None,
    ".pytest.ini": None,
    "pyproject.toml": re.compile(r"^\s*\[tool\.pytest[.\]]", re.MULTILINE),
    "tox.ini": re.compile(r"^\s*\[pytest\]", re.MULTILINE),
    "setup.cfg": re.compile(r"^\s*\[tool:pytest\]", re.MULTILINE),
}
OUTRANKS_THE_ROOT_INI = ("pytest.toml", ".pytest.toml")


def _never(condition: str) -> bool:
    """A literal false, alone or as one operand of an ``&&`` chain with no ``||``."""
    if "||" in condition:
        return False
    return any(FALSE.match(operand.strip()) for operand in condition.split("&&"))


def _opens(word: str) -> str | None:
    """The pattern that closes the block this line opens, for a block the guard does not follow.

    A loop may run no times, a ``case`` may match nothing, a function may never be called, a
    group, a subshell or a substitution may sit where its result is not looked at, and the
    lines of a here-document are not commands: what is inside is not known to run and fail.
    """
    if found := HEREDOC.search(word):
        return re.escape(found.group(2)) + "$"
    if re.search(r"(?:^|[\s;])do$", word):
        return r"done\b"
    if re.match(r"case\b", word):
        return None if re.search(r"\besac\b", word) else r"esac\b"
    if re.search(r"(?:^|[\s)])\{$", word) or (
        re.match(r"\{\s", word) and not re.search(r";\s*\}", word)
    ):
        return r"\}"
    if word.endswith("(") or (word.startswith("(") and word.count("(") > word.count(")")):
        return r"\)"
    return None


def _reachable_lines(text: str) -> list[tuple[str, int]]:
    """(line, depth of ``if``) for each line that is known to run, in order.

    Left out: a branch under a literal false ``if``, everything inside a loop, a ``case``, a
    function body, a group or a subshell, an ``if`` whose ``fi`` is followed by anything (its
    result is hidden: ``fi || true``), and whatever follows an ``exit`` outside every ``if``.
    """
    lines: list[tuple[str, int]] = []
    # One frame per open ``if``: [this branch is dead, an earlier branch always runs, start].
    frames: list[list] = []
    closers: list[str] = []
    for line in text.replace("\\\n", " ").splitlines():
        code = line.split("#", 1)[0]
        word = code.strip().rstrip(";")
        if closers:
            if re.match(closers[-1], line.strip() if closers[-1].endswith("$") else word):
                closers.pop()
            # Nothing inside a here-document opens anything: its lines are text.
            elif not closers[-1].endswith("$") and (closer := _opens(word)):
                closers.append(closer)
            continue
        if closer := _opens(word):
            closers.append(closer)
            continue
        opened = IF.match(code)
        if opened and not re.search(r";\s*fi$", word):
            condition = opened.group(1).strip()
            frames.append([_never(condition), condition == "true", len(lines)])
        elif re.match(r"elif\b", word) and frames:
            condition = word[4:].split(";")[0].strip()
            taken = frames[-1][1]
            frames[-1][:2] = [taken or _never(condition), taken or condition == "true"]
        elif word == "else" and frames:
            frames[-1][0] = frames[-1][1]
        elif re.match(r"fi\b", word) and frames:
            start = frames.pop()[2]
            if word != "fi":
                del lines[start:]
        elif not any(frame[0] for frame in frames):
            if not frames and re.match(r"exit\b", word):
                break
            lines.append((line, len(frames)))
    return lines


def _switches_off(line: str) -> bool:
    """The line unsets errexit: ``set +e`` among other options, ``set +o errexit``, ``shopt -u``."""
    for name, rest in BUILTIN.findall(line.split("#", 1)[0]):
        words = rest.split()
        if name == "shopt":
            unsets = any(re.fullmatch(r"-[A-Za-z]*u[A-Za-z]*", word) for word in words)
            if unsets and "errexit" in words:
                return True
            continue
        for word, following in zip(words, [*words[1:], ""], strict=False):
            if word == "+o" and following == "errexit":
                return True
            if re.fullmatch(r"\+[A-Za-z]*e[A-Za-z]*", word):
                return True
    return False


def _replaces_a_command(text: str) -> bool:
    """A function stands where the guard reads a command by its name.

    The one ``run_group`` the guard reads is allowed; a second definition of it in any form,
    or a function named like pytest or the interpreter, is run by bash in their place.
    """
    names = [
        keyword or plain
        for line in text.splitlines()
        for keyword, plain in DEFINED.findall(line.split("#", 1)[0])
    ]
    replaced = [name for name in names if name in READ_BY_NAME]
    return replaced != ["run_group"] * len(WRAPPER.findall(text))


def _shadowed(path: str, root: Path = ROOT) -> bool:
    """pytest would read another configuration file than the root pytest.ini for this file.

    It takes the first one it finds from the directory its arguments share upwards, so one
    in any directory between the file and the root may be the one, and one beside the root
    pytest.ini that comes before it in pytest's order is. What such a file says is not read.
    """
    if any((root / name).is_file() for name in OUTRANKS_THE_ROOT_INI):
        return True
    folder = (root / path).parent
    while folder != root and root in folder.parents:
        for name, section in CONFIGURATION.items():
            file = folder / name
            if file.is_file() and (
                section is None or section.search(file.read_text(encoding="utf-8"))
            ):
                return True
        folder = folder.parent
    return False


def _live_lines(text: str, strict: bool = True) -> list[str]:
    """Reachable lines that run while the shell stops at a failed command.

    A step's shell starts that way (``bash -e``); a script runs in its own shell and has to
    say ``set -e`` itself, outside every ``if``. After ``set +e`` nothing counts, and nothing
    counts in a text that changes directory or sets a trap, wherever in the text it does.
    """
    live: list[str] = []
    if any(UNREAD.match(line.split("#", 1)[0]) for line in text.splitlines()):
        return live
    reachable = _reachable_lines(text)
    # A switch-off in a line that is not followed (a function body) may still be run.
    if sum(map(_switches_off, text.splitlines())) > sum(
        _switches_off(line) for line, _ in reachable
    ):
        return live
    for line, depth in reachable:
        code = line.split("#", 1)[0]
        if _switches_off(line):
            break
        if ERREXIT_ON.match(code):
            strict = strict or depth == 0
        elif strict:
            live.append(line)
    return live


def _own_words(tokens: list[str]) -> list[str] | None:
    """The words of one command, up to a ``;``; None when the shell hides its failure.

    bash -e does not stop at a failure left of ``&&``, ``||`` or ``|``, nor at one inside a
    compound whose closing word shows up later on the line.
    """
    for index, token in enumerate(tokens):
        if token == ";":
            rest = tokens[index:]
            # A closing word counts where a command starts, not as an argument (``echo done``).
            hidden = any(
                word[:1] == ")" or (word in CLOSING and before == ";")
                for before, word in zip(rest, rest[1:], strict=False)
            )
            return None if hidden else tokens[:index]
        if token[:1] in ("", ";", "&", "|", "(", ")", "<", ">"):
            return None
    return tokens


def _tokens(text: str) -> list[str]:
    """Shell words, with ``;``, ``&&``, ``||``, ``|`` and brackets as words of their own."""
    lexer = shlex.shlex(REDIRECT.sub(" ", " " + text), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = "#"
    return list(lexer)


def _read(tokens: list[str]) -> Command | None:
    """(named, excluded, deselected) operands of one pytest invocation; None when not understood.

    A word the shell or the runner expands (``$``), anything after the command that hides its
    result, an option outside the short list above: any of these can change what runs or
    whether its failure is seen, so none is guessed.
    """
    named: set[str] = set()
    excluded: set[str] = set()
    deselected: set[str] = set()
    own = _own_words(tokens)
    if own is None:
        return None
    rest = iter(own)
    for arg in rest:
        option, joined, value = arg.partition("=")
        if option in EXCLUDING:
            operand = value if joined else next(rest, "")
            operand = posixpath.normpath(operand) if operand else ""
            # pytest resolves the operand against its working directory; one that is empty,
            # absolute, above it or expanded cannot be matched to a path here.
            if not operand or "$" in operand or operand.startswith(("/", "..")):
                return None
            (deselected if option == "--deselect" else excluded).add(operand)
        elif FLAG.match(arg) or (joined and option in VALUED | {"--cov"}):
            continue
        elif arg in VALUED:
            next(rest, None)
        elif arg == "--cov":
            # Without ``=`` the next word is its source, not a path to run.
            return None
        elif arg in PINNED:
            if next(rest, None) != PINNED[arg]:
                return None
        elif arg.startswith("-") or "$" in arg:
            return None
        else:
            name = posixpath.normpath(arg)
            if name == "services" or name.startswith("services/"):
                named.add(name)
    return frozenset(named), frozenset(excluded), frozenset(deselected)


def _wrapper(text: str) -> list[str] | None:
    """Options ``run_group`` gives pytest in front of its own arguments; None when not read.

    The calls pass paths only; the options sit on the one pytest line of the function body,
    the line that takes ``"$@"``. Without exactly one such body and line nothing is assumed.
    """
    bodies = WRAPPER.findall(text)
    lines = [line for body in bodies for line in body.splitlines() if '"$@"' in line]
    if len(bodies) != 1 or len(lines) != 1:
        return None
    found = re.search(r"(?:^|[\s(])(?:\S+ -m )?pytest\s(.*)$", lines[0])
    if not found:
        return None
    tokens: list[str] = []
    for token in _tokens(found.group(1)):
        if token == "&&":
            return None
        if token[:1] in (";", ")"):
            break
        tokens.append(token)
    if tokens.count("$@") != 1:
        return None
    return [token for token in tokens if token != "$@"]


def _sets_addopts(text: str) -> bool:
    """The text mentions PYTEST_ADDOPTS outside a comment; what it does with it is not read."""
    return any("PYTEST_ADDOPTS" in line.split("#", 1)[0] for line in text.splitlines())


def _ini_addopts(root: Path) -> list[str]:
    """``addopts`` of the root pytest.ini: pytest reads them in front of every command line."""
    ini = root / "pytest.ini"
    if not ini.is_file():
        return []
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(ini.read_text(encoding="utf-8"))
    return shlex.split(parser.get("pytest", "addopts", fallback=""))


def _commands(
    text: str, addopts: str = "", ini: tuple[str, ...] = (), strict: bool = True
) -> list[Command]:
    """Operands of each supported command that runs its tests and whose failure is fatal.

    ``addopts`` is the PYTEST_ADDOPTS the step's environment gives every pytest under it and
    ``ini`` the ``addopts`` of the root pytest.ini, which ``-o addopts=`` empties. ``strict``
    says whether the text starts in a shell that stops at a failure: a step does, a script
    does not.
    """
    # The runner substitutes ${{ }} before the shell reads the text; its value is not known.
    text = EXPRESSION.sub("$EXPR", text)
    if _replaces_a_command(text):
        return []
    wrapper = _wrapper(text)
    environment = shlex.split(EXPRESSION.sub("$EXPR", addopts))
    commands: list[Command] = []
    for line in _live_lines(text, strict):
        if not COMMAND.match(line):
            continue
        tokens = _tokens(line)
        # What follows the runner is pytest's; ``python -m`` before it is the interpreter's.
        runner = next(index for index, token in enumerate(tokens) if token in RUNNER)
        own = tokens[runner + 1 :]
        if tokens[runner] == "run_group":
            if wrapper is None:
                continue
            own = [*wrapper, *own]
        given = [*environment, *own]
        emptied = ("-o", "addopts=") in zip(given, given[1:], strict=False)
        command = _read([*(() if emptied else ini), *given])
        if command is not None:
            commands.append(command)
    return commands


def _named(text: str) -> set[str]:
    return set().union(*(named for named, _, _ in _commands(text)))


def _patterns(value: object) -> list[str]:
    return [value] if isinstance(value, str) else [str(item) for item in value or ()]


def _runs_on_pull_request(workflow: dict) -> bool:
    """Triggered by every pull request to main: no path filter, main and its pushes not left out."""
    # PyYAML reads the bare key ``on`` as True.
    triggers = workflow.get("on", workflow.get(True))
    if isinstance(triggers, str):
        triggers = [triggers]
    if "pull_request" not in (triggers or ()):
        return False
    config = (triggers.get("pull_request") if isinstance(triggers, dict) else None) or {}
    if "paths" in config or "paths-ignore" in config:
        return False
    branches = _patterns(config.get("branches"))
    kept = [b for b in branches if not b.startswith("!")]
    dropped = [b[1:] for b in branches if b.startswith("!")]
    dropped += _patterns(config.get("branches-ignore"))
    if (kept and not any(fnmatch("main", b) for b in kept)) or any(
        fnmatch("main", b) for b in dropped
    ):
        return False
    return "types" not in config or {"opened", "synchronize"} <= set(_patterns(config["types"]))


def _condition(item: dict) -> str:
    """The item's ``if:`` without its ``${{ }}``; a YAML boolean reads as ``true`` or ``false``."""
    condition = item["if"]
    text = str(condition).lower() if isinstance(condition, bool) else str(condition).strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2].strip()
    return text


def _always_runs(item: dict) -> bool:
    """No ``if:``, or one that holds on every pull_request run that reaches the item."""
    return "if" not in item or _condition(item) in ALWAYS


def _reached(name: str, jobs: dict, seen: frozenset[str] = frozenset()) -> bool:
    """The job runs on every pull_request run: nothing it needs, however far back, is skipped.

    A skipped job skips every job that needs it, unless that job's own condition is one
    that holds whatever its needs did.
    """
    job = jobs.get(name)
    if not isinstance(job, dict) or name in seen or not _always_runs(job):
        return False
    if "if" in job and _condition(job) in WHATEVER_NEEDS_DID:
        return True
    return all(_reached(needed, jobs, seen | {name}) for needed in _patterns(job.get("needs")))


def _scripts(run: str, root: Path) -> list[str]:
    """Texts of the scripts a live line of the step executes without hiding the result."""
    return [
        (root / found.group(1)).read_text(encoding="utf-8")
        for line in _live_lines(run)
        if (found := SCRIPT.match(line))
        and _own_words(_tokens(line)) is not None
        and (root / found.group(1)).is_file()
    ]


def _setting(key: str, step: dict, job: dict, workflow: dict) -> object:
    """The step's ``shell`` or ``working-directory``: its own, else the job's default, else
    the workflow's, else None."""
    for level in (job, workflow):
        default = ((level.get("defaults") or {}).get("run") or {}).get(key)
        if key not in step and default is not None:
            return default
    return step.get(key)


def _gates(item: dict) -> bool:
    """Always runs, and a failure in it is not waved through."""
    return _always_runs(item) and not item.get("continue-on-error")


def _workflow_commands(workflows: Path = WORKFLOWS, root: Path = ROOT) -> list[Command]:
    """Commands of the steps that always run on pull_request, and of the scripts they call."""
    commands: list[Command] = []
    ini = tuple(_ini_addopts(root))
    for path in sorted(workflows.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not _runs_on_pull_request(workflow):
            continue
        jobs = workflow.get("jobs") or {}
        for name, job in jobs.items():
            if not (_gates(job) and _reached(name, jobs)):
                continue
            # A step can hand PYTEST_ADDOPTS to every step after it through GITHUB_ENV.
            handed_on = False
            for step in job.get("steps", []):
                run = step.get("run") or ""
                scripts = _scripts(run, root)
                # However a script the step mentions is run, it may write the variable.
                mentioned = [
                    (root / name).read_text(encoding="utf-8")
                    for name in sorted(set(MENTIONED.findall(run)))
                    if (root / name).is_file()
                ]
                handed_on = handed_on or any(_sets_addopts(text) for text in (run, *mentioned))
                # Only the runner's default shell and ``bash`` are known to run with -e, and
                # paths are read from the repository root, where a step starts by default.
                if (
                    handed_on
                    or not _gates(step)
                    or _setting("shell", step, job, workflow) not in (None, "bash")
                    or _setting("working-directory", step, job, workflow) is not None
                ):
                    continue
                # The nearest env wins, as on the runner.
                env = {**(workflow.get("env") or {}), **(job.get("env") or {})}
                addopts = str({**env, **(step.get("env") or {})}.get("PYTEST_ADDOPTS") or "")
                commands += _commands(run, addopts, ini)
                for script in scripts:
                    commands += _commands(script, addopts, ini, strict=False)
    return commands


def _under(path: str, operand: str) -> bool:
    return path == operand or path.startswith(operand + "/") or fnmatch(path, operand)


def _excluded(path: str, operand: str) -> bool:
    """The operand matches the file or a directory above it."""
    parts = path.split("/")
    return any(_under("/".join(parts[:end]), operand) for end in range(1, len(parts) + 1))


def _deselects(path: str, operand: str) -> bool:
    """pytest drops every test whose id starts with the operand; here a shared start is enough.

    ``services/x/t`` takes out every file that starts with it, and an id inside the file may be
    the start of all its tests, so the file does not count either way.
    """
    node = path + "::"
    return node.startswith(operand) or operand.startswith(node)


def _covered(path: str, commands: list[Command]) -> bool:
    return any(
        any(_under(path, arg) for arg in named)
        and not any(_excluded(path, operand) for operand in excluded)
        and not any(_deselects(path, operand) for operand in deselected)
        for named, excluded, deselected in commands
    )


def _unnamed(files: set[str], commands: list[Command], root: Path = ROOT) -> list[str]:
    """Files no command covers, or that pytest would read under another configuration."""
    return sorted(f for f in files if not _covered(f, commands) or _shadowed(f, root))


@pytest.mark.parametrize("service", SERVICES)
def test_every_service_local_test_file_is_named_by_a_workflow(service: str) -> None:
    base = ROOT / "services" / service
    files = {p.relative_to(ROOT).as_posix() for p in base.rglob("test_*.py")}
    assert files, f"{service} has no test files; drop it from SERVICES"
    unnamed = _unnamed(files, _workflow_commands())
    assert unnamed == [], (
        "no pull_request command that this guard can read in full names these files; "
        "a command with an option, expansion or operator outside the module's short list "
        "does not count (see the module docstring)"
    )


def test_excluded_paths_are_not_counted_as_named() -> None:
    text = (
        "pytest services/x/test_a.py --ignore services/x/test_b.py --deselect services/x/test_c.py"
    )
    assert _named(text) == {"services/x/test_a.py"}


def test_a_directory_covers_its_files_but_not_a_sibling_prefix() -> None:
    commands = _commands("pytest -q services/x/tests/")
    assert _named("pytest -q services/x/tests/") == {"services/x/tests"}
    assert _covered("services/x/tests/test_a.py", commands)
    assert not _covered("services/x/tests_other/test_a.py", commands)


@pytest.mark.parametrize(
    "line",
    [
        "pytest services/x/tests --ignore services/x/tests/test_a.py",
        "pytest services/x/tests --ignore=services/x/tests/test_a.py",
        "pytest services/x/tests --ignore-glob=services/x/tests/test_a*.py",
        "pytest services/x/tests --deselect services/x/tests/test_a.py",
        "pytest services/x/tests/test_a.py --collect-only",
        "pytest --co services/x/tests/test_a.py",
        'pytest -k "not onnx" services/x/tests/test_a.py',
        'pytest -k="not onnx" services/x/tests/test_a.py',
        'pytest "-knot onnx" services/x/tests/test_a.py',
        'pytest -qk "not onnx" services/x/tests/test_a.py',
        "pytest services/x/tests/test_a.py --collectonly",
        "pytest services/x/tests --ignore-glob=*test_a*",
        "pytest services/x/tests --ignore-glob '*/tests/test_a.py'",
        "pytest services/x --ignore-glob '*/x/tests'",
        "pytest services/x/tests --ignore-glob=services/*",
        'pytest -m "not onnx" services/x/tests/test_a.py',
        "pytest services/x/tests -m=slow",
        "pytest -mslow services/x/tests",
        "pytest -qm slow services/x/tests",
        '"$PY" -m pytest -q services/x/tests -m slow',
        "run_group services/x/tests -m slow",
        'pytest services/x/tests --ignore="$LEFT_OUT"',
        # Hospital verdict on carrier C11: forms that run nothing or hide the result.
        "pytest --setup-plan services/x/tests",
        "pytest --setup-only services/x/tests",
        "pytest --fixtures services/x/tests",
        "pytest --fixtures-per-test services/x/tests",
        "pytest --markers services/x/tests",
        "pytest --version services/x/tests",
        "pytest -V services/x/tests",
        "pytest --help services/x/tests",
        "pytest -o 'addopts=-k nothing' services/x/tests",
        "pytest -o python_files=nothing_*.py services/x/tests",
        "pytest --override-ini=python_files=nothing_*.py services/x/tests",
        "pytest -p no:python services/x/tests",
        "pytest -p some.plugin services/x/tests",
        "pytest -c other.ini services/x/tests",
        "pytest --rootdir=elsewhere services/x/tests",
        "pytest --cov services/x/tests",
        "pytest services/x/tests --ignore=./services/x/tests/test_a.py",
        "pytest services/x/tests --ignore ./services/x/tests/",
        "pytest services/x/tests --ignore-glob=./services/*",
        "pytest services/x/tests --ignore=/home/runner/work/r/r/services/x/tests/test_a.py",
        "pytest services/x/tests --ignore=../r/services/x/tests/test_a.py",
        "pytest services/x/tests --ignore=",
        "pytest services/x/tests --ignore",
        "pytest services/x/tests || true",
        "pytest services/x/tests||true",
        # Hospital verdict on PR 1976: bash -e does not stop at a failure left of ``&&``.
        "pytest services/x/tests && echo ok || true",
        "pytest services/x/tests && echo ok",
        "pytest services/x/tests &&",
        "pytest services/x/tests; } || true",
        "pytest services/x/tests; fi || true",
        "pytest services/x/tests; done",
        "pytest services/x/tests; esac",
        "pytest services/x/tests; ) || true",
        "pytest services/x/tests; echo ready; } || true",
        # Hospital verdict on PR 1976: pytest drops every test whose id starts with the operand.
        "pytest services/x/tests --deselect services/x/t",
        "pytest services/x/tests --deselect services",
        "pytest services/x/tests --deselect services/x/tests/test_a",
        "pytest services/x/tests --deselect services/x/tests/test_a.py::",
        "pytest services/x/tests --deselect services/x/tests/test_a.py::test_t",
        "pytest services/x/tests --deselect=services/x/tests/test_a.py::test_one",
        "pytest services/x/tests --deselect ./services/x/tests/test_a.py::test_one",
        "pytest services/x/tests || rc=$?",
        "pytest services/x/tests | tee log.txt",
        "pytest services/x/tests 2>&1 | tee log.txt",
        "pytest services/x/tests &",
        "pytest $EXTRA services/x/tests",
        'pytest "$@" services/x/tests',
        "pytest ${{ vars.EXTRA }} services/x/tests",
        "pytest $(cat options.txt) services/x/tests",
        "pytest services/x/tests --some-option-nobody-listed",
        "pytest tests_v9/test_$NAME.py services/x/tests",
    ],
)
def test_a_command_that_drops_or_does_not_run_the_file_does_not_cover_it(line) -> None:
    assert not _covered("services/x/tests/test_a.py", _commands(line))


@pytest.mark.parametrize(
    "line",
    [
        "pytest services/x/tests",
        "pytest -q -rs -p no:cacheprovider --cov=services --cov-append --cov-report= services/x/tests",
        "python -m pytest -v --tb=short services/x/tests 2>&1",
        "pytest -vv -x -s -l -ra services/x/tests",
        "pytest ./services/x/tests/",
        "pytest services",
        "pytest -o addopts= services/x/tests",
        "pytest -n auto --maxprocesses=4 services/x/tests",
        "pytest services/x/tests --junitxml=$RUNNER_TEMP/a.xml --cov-fail-under 43",
        "pytest services/x/tests --cov=${{ github.workspace }}/services/x --cov-config .coveragerc",
        "pytest services/x/tests > log.txt 2>&1",
        "pytest services/x/tests; echo done",
        "pytest services/x/tests --ignore=./services/x/tests/test_b.py",
        "pytest tests_v9/test_other.py services/x/tests  # trailing note",
        "pytest services/x/tests --junitxml $RUNNER_TEMP/a.xml",
        "pytest --cov=${{ github.workspace && 'services' }} services/x/tests",
    ],
)
def test_a_command_made_only_of_words_the_guard_understands_covers_the_file(line) -> None:
    assert _covered("services/x/tests/test_a.py", _commands(line))


_PYTEST = (
    sys.executable,
    "-m",
    "pytest",
    "-p",
    "no:cacheprovider",
    "-o",
    "addopts=",
    "--no-header",
)


@pytest.mark.parametrize(
    "options",
    [
        ["-k", "not test_a"],
        ["-k=not test_a"],
        ["-knot test_a"],
        ["-qk", "not test_a"],
        ["--collect-only"],
        ["--collectonly"],
        ["--co"],
        ["--ignore-glob=*test_a*"],
        ["--ignore-glob", "*/tests/test_a.py"],
        ["--ignore-glob", "*/x/tests"],
        ["--ignore-glob=services/*"],
        ["--ignore=services/x/tests/test_a.py"],
        ["--deselect", "services/x/tests/test_a.py"],
        ["--deselect", "services/x/tests/test_a"],
        ["--deselect", "services/x/tests/test_a.py::"],
        ["--deselect", "services/x/tests/test_a.py::test_t"],
        ["--deselect=services/x/tests/test_a.py::test"],
        ["-m", "slow"],
        ["-m=slow"],
        ["-mslow"],
        ["-qm", "slow"],
        ["--setup-plan"],
        ["--setup-only"],
        ["--fixtures"],
        ["--fixtures-per-test"],
        ["--markers"],
        ["--version"],
        ["-V"],
        ["--help"],
        ["-o", "addopts=-k nothing"],
        ["-o", "python_files=nothing_*.py"],
        ["--override-ini=python_files=nothing_*.py"],
        ["-p", "no:python"],
        ["--ignore=./services/x/tests/test_a.py"],
        ["--ignore", "./services/x/tests/"],
        ["--ignore-glob=./services/*"],
    ],
)
def test_pytest_itself_does_not_run_the_file_under_each_form_the_guard_rejects(
    options, tmp_path
) -> None:
    """Ties the guard's reading of an option to what pytest does with it (counter-review CR-01)."""
    tests = tmp_path / "services" / "x" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_a.py").write_text("def test_target():\n    assert True\n", encoding="utf-8")
    (tests / "test_b.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")
    environment = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"

    def run(*extra: str) -> str:
        done = subprocess.run(  # noqa: S603
            [*_PYTEST, "-rA", "--rootdir", str(tmp_path), *extra, "services"],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )
        # 5 is pytest's "nothing collected": a whole directory taken out.
        assert done.returncode in (0, 5), done.stdout + done.stderr
        return done.stdout

    assert "PASSED services/x/tests/test_a.py::test_target" in run()
    assert "PASSED services/x/tests/test_a.py::test_target" not in run(*options)
    line = shlex.join(["pytest", *options, "services"])
    assert not _covered("services/x/tests/test_a.py", _commands(line)), line
    # The same words without the options do cover it, so the line above is not out by default.
    assert _covered("services/x/tests/test_a.py", _commands("pytest services"))


def test_pytest_itself_obeys_an_absolute_ignore(tmp_path) -> None:
    """An absolute operand takes the file out for pytest; the guard cannot map it, so it is out."""
    tests = tmp_path / "services" / "x" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_a.py").write_text("def test_target():\n    assert True\n", encoding="utf-8")
    (tests / "test_b.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")
    environment = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    ignore = f"--ignore={tests / 'test_a.py'}"
    done = subprocess.run(  # noqa: S603
        [*_PYTEST, "-rA", "--rootdir", str(tmp_path), ignore, "services"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "PASSED services/x/tests/test_b.py::test_other" in done.stdout
    assert "PASSED services/x/tests/test_a.py::test_target" not in done.stdout
    assert not _covered("services/x/tests/test_a.py", _commands(f"pytest {ignore} services"))


def test_a_deselect_takes_its_file_out_and_leaves_the_others() -> None:
    """A test id is a prefix to pytest: ``::test_one`` also drops ``test_one_more``."""
    line = "pytest services/x/tests --deselect services/x/tests/test_a.py::test_one"
    commands = _commands(line)
    assert not _covered("services/x/tests/test_a.py", commands)
    assert _covered("services/x/tests/test_ab.py", commands)
    assert _covered("services/x/tests/test_b.py", commands)
    # A prefix that stops inside the file name reaches every file that starts with it.
    shorter = _commands("pytest services/x/tests --deselect services/x/tests/test_a")
    assert not _covered("services/x/tests/test_ab.py", shorter)
    assert _covered("services/x/tests/test_b.py", shorter)


def test_pytest_itself_treats_a_deselected_id_as_a_prefix(tmp_path) -> None:
    """Ties the reading above to pytest: one id takes out both tests that start with it."""
    tests = tmp_path / "services" / "x" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_a.py").write_text(
        "def test_one():\n    assert True\n\n\ndef test_one_more():\n    assert True\n",
        encoding="utf-8",
    )
    (tests / "test_b.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")
    environment = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    done = subprocess.run(  # noqa: S603
        [*_PYTEST, "-rA", "--deselect", "services/x/tests/test_a.py::test_one", "services"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "PASSED services/x/tests/test_b.py::test_other" in done.stdout
    assert "test_a.py::test_one" not in done.stdout


def test_a_script_counts_only_where_a_step_executes_it() -> None:
    assert SCRIPT.findall("bash scripts/ci/a.sh\nscripts/ci/b.sh --x\n") == [
        "scripts/ci/a.sh",
        "scripts/ci/b.sh",
    ]
    assert SCRIPT.findall("shellcheck scripts/ci/a.sh\nbash -n scripts/ci/b.sh\n") == []


@pytest.mark.parametrize(
    ("triggers", "counts"),
    [
        ({"pull_request": None, "push": {"branches": ["main"]}}, True),
        (["pull_request"], True),
        ("pull_request", True),
        ({"workflow_dispatch": None}, False),
        ({"schedule": [{"cron": "0 3 * * *"}], "workflow_dispatch": None}, False),
        ({"push": {"branches": ["main"]}}, False),
    ],
)
def test_only_pull_request_workflows_count(triggers, counts) -> None:
    assert _runs_on_pull_request({True: triggers, "jobs": {}}) is counts
    assert _runs_on_pull_request({"on": triggers, "jobs": {}}) is counts


def _tree(
    tmp_path: Path,
    workflow: dict,
    script: str | None = None,
    ini: str | None = None,
    strict: bool = True,
) -> list[Command]:
    """Commands of a one-workflow tree; its script stops at a failure unless ``strict`` is off."""
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "w.yml").write_text(yaml.safe_dump(workflow), encoding="utf-8")
    if ini is not None:
        (tmp_path / "pytest.ini").write_text(ini, encoding="utf-8")
    if script is not None:
        (tmp_path / "scripts" / "ci").mkdir(parents=True)
        if strict and not script.startswith("set -e"):
            script = "set -euo pipefail\n" + script
        (tmp_path / "scripts" / "ci" / "smoke.sh").write_text(script, encoding="utf-8")
    return _workflow_commands(workflows, tmp_path)


def _workflow(
    job: dict | None = None,
    step: dict | None = None,
    run: str = "",
    pull_request: dict | None = None,
    env: dict | None = None,
    steps: list[dict] | None = None,
) -> dict:
    return {
        "on": {"pull_request": pull_request},
        "env": env or {},
        "jobs": {
            "smoke": {
                "runs-on": "ubuntu-latest",
                **(job or {}),
                "steps": steps or [{"run": run or "pytest -q services/x/tests", **(step or {})}],
            }
        },
    }


_FILE = "services/x/tests/test_a.py"
_SCRIPT = 'set -e\nif "$PY" -m pytest --version; then\n  "$PY" -m pytest -q services/x/tests\nfi\n'


def test_a_step_that_always_runs_covers_its_files(tmp_path) -> None:
    assert _covered(_FILE, _tree(tmp_path, _workflow()))


@pytest.mark.parametrize("condition", ["always()", "${{ always() }}", "success()", True])
def test_a_condition_that_holds_on_every_pull_request_run_still_counts(condition, tmp_path) -> None:
    assert _covered(_FILE, _tree(tmp_path / "job", _workflow(job={"if": condition})))
    assert _covered(_FILE, _tree(tmp_path / "step", _workflow(step={"if": condition})))


@pytest.mark.parametrize(
    "condition",
    [
        False,
        "false",
        "${{ false }}",
        "github.event_name == 'workflow_dispatch'",
        "github.event_name != 'pull_request'",
        "always() && false",
    ],
)
def test_a_job_or_step_under_any_other_condition_does_not_count(condition, tmp_path) -> None:
    """``if: false`` on the job or the step leaves the path in the text but runs nothing."""
    assert not _covered(_FILE, _tree(tmp_path / "job", _workflow(job={"if": condition})))
    assert not _covered(_FILE, _tree(tmp_path / "step", _workflow(step={"if": condition})))


def test_a_conditional_step_that_calls_a_script_does_not_count_the_script(tmp_path) -> None:
    run = "bash scripts/ci/smoke.sh"
    assert _covered(_FILE, _tree(tmp_path / "live", _workflow(run=run), _SCRIPT))
    dead = _workflow(step={"if": False}, run=run)
    assert not _covered(_FILE, _tree(tmp_path / "dead", dead, _SCRIPT))


@pytest.mark.parametrize(
    "script",
    [
        _SCRIPT.replace('if "$PY" -m pytest --version; then', "if false; then"),
        _SCRIPT.replace('if "$PY" -m pytest --version; then', "if false\nthen"),
        _SCRIPT.replace('if "$PY" -m pytest --version; then', "if ! true; then"),
        # The lab's own W11: a literal false in front of the real condition.
        _SCRIPT.replace('if "$PY" -m pytest', 'if false && "$PY" -m pytest'),
        _SCRIPT.replace("--version; then", "--version && false; then"),
        'if true; then\n  echo skip\nelse\n  "$PY" -m pytest -q services/x/tests\nfi\n',
        'if "$PY" -m pytest --version; then\n  if false; then\n    pytest services/x/tests\n  fi\nfi\n',
    ],
)
def test_a_shell_branch_that_can_never_run_does_not_count(script, tmp_path) -> None:
    """Lab mutant W11: the smoke script's pytest block put under ``if false``."""
    commands = _tree(tmp_path, _workflow(run="bash scripts/ci/smoke.sh"), script)
    assert not _covered(_FILE, commands)


def test_the_other_branch_of_a_dead_condition_still_counts(tmp_path) -> None:
    script = (
        "if false; then\n  echo skip\nelse\n  pytest -q services/x/tests\nfi\npytest services/y\n"
    )
    commands = _tree(tmp_path, _workflow(run="bash scripts/ci/smoke.sh"), script)
    assert _covered(_FILE, commands)
    assert _covered("services/y/test_b.py", commands)


def test_a_false_operand_beside_an_or_is_not_read_as_dead(tmp_path) -> None:
    script = _SCRIPT.replace('if "$PY" -m pytest', 'if false || "$PY" -m pytest')
    commands = _tree(tmp_path, _workflow(run="bash scripts/ci/smoke.sh"), script)
    assert _covered(_FILE, commands)


def test_the_interpreters_own_dash_m_is_not_a_marker_filter() -> None:
    assert _covered(_FILE, _commands("python -m pytest -q services/x/tests"))
    assert _covered(_FILE, _commands('"$PY" -m pytest -q services/x/tests'))


@pytest.mark.parametrize(
    "pull_request",
    [
        {"paths": ["docs/**"]},
        {"paths": ["services/x/**"]},
        {"paths-ignore": ["docs/**"]},
        {"branches": ["release"]},
        {"branches": ["release/**", "develop"]},
        {"branches-ignore": ["main"]},
        {"branches-ignore": ["ma*"]},
        {"branches": ["**", "!main"]},
        {"types": ["labeled"]},
        {"types": ["opened"]},
    ],
)
def test_a_pull_request_trigger_that_leaves_some_pull_requests_out_does_not_count(
    pull_request, tmp_path
) -> None:
    """Lab mutants W15 and W16: a path or branch filter on the trigger."""
    assert not _covered(_FILE, _tree(tmp_path, _workflow(pull_request=pull_request)))


@pytest.mark.parametrize(
    "pull_request",
    [
        None,
        {},
        {"branches": ["main", "develop"]},
        {"branches": "main"},
        {"branches": ["**"]},
        {"branches-ignore": ["release/**"]},
        {"types": ["opened", "synchronize", "reopened", "edited"]},
    ],
)
def test_a_pull_request_trigger_that_takes_every_pull_request_to_main_counts(
    pull_request, tmp_path
) -> None:
    assert _covered(_FILE, _tree(tmp_path, _workflow(pull_request=pull_request)))


_ADDOPTS = {"PYTEST_ADDOPTS": '-k "not onnx_batch"'}


@pytest.mark.parametrize("level", ["workflow", "job", "step"])
def test_a_filter_in_the_environment_reaches_every_command_under_it(level, tmp_path) -> None:
    """Lab mutant W17: PYTEST_ADDOPTS deselects without touching the command line."""
    workflow = _workflow(
        env=_ADDOPTS if level == "workflow" else None,
        job={"env": _ADDOPTS} if level == "job" else None,
        step={"env": _ADDOPTS} if level == "step" else None,
        run="bash scripts/ci/smoke.sh\npytest -q services/x/tests",
    )
    assert not _covered(_FILE, _tree(tmp_path, workflow, _SCRIPT))


def test_environment_options_are_read_like_the_command_line(tmp_path) -> None:
    harmless = {"env": {"PYTEST_ADDOPTS": "--cov=${{ github.workspace }}/services/x --cov-append"}}
    assert _covered(_FILE, _tree(tmp_path / "cov", _workflow(job=harmless)))
    spaced = {"env": {"PYTEST_ADDOPTS": "--cov=${{ github.workspace && 'services' }} -q"}}
    assert _covered(_FILE, _tree(tmp_path / "expression", _workflow(job=spaced)))
    ignoring = {"env": {"PYTEST_ADDOPTS": "--ignore=services/x/tests/test_a.py"}}
    commands = _tree(tmp_path / "ignore", _workflow(step=ignoring))
    assert not _covered(_FILE, commands)
    assert _covered("services/x/tests/test_b.py", commands)


def test_the_nearest_environment_wins(tmp_path) -> None:
    workflow = _workflow(job={"env": _ADDOPTS}, step={"env": {"PYTEST_ADDOPTS": "-q"}})
    assert _covered(_FILE, _tree(tmp_path, workflow))


@pytest.mark.parametrize(
    "run",
    [
        'export PYTEST_ADDOPTS="-k not_onnx"\npytest -q services/x/tests',
        "PYTEST_ADDOPTS=-kx\npytest -q services/x/tests",
        "PYTEST_ADDOPTS=-kx pytest -q services/x/tests",
    ],
)
def test_options_set_in_shell_text_are_not_read_so_the_text_does_not_count(run, tmp_path) -> None:
    assert not _covered(_FILE, _tree(tmp_path / "run", _workflow(run=run)))
    step = _workflow(run="bash scripts/ci/smoke.sh")
    assert not _covered(_FILE, _tree(tmp_path / "script", step, run + "\n"))


def test_pytest_itself_obeys_the_environment_filter(tmp_path) -> None:
    """Ties the reading of PYTEST_ADDOPTS to what pytest does with it."""
    tests = tmp_path / "services" / "x" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_a.py").write_text("def test_target():\n    assert True\n", encoding="utf-8")
    (tests / "test_b.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")
    environment = dict(os.environ) | {
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": '-k "not test_a"',
    }
    done = subprocess.run(  # noqa: S603
        [*_PYTEST, "-rA", "--rootdir", str(tmp_path), "services"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "PASSED services/x/tests/test_b.py::test_other" in done.stdout
    assert "PASSED services/x/tests/test_a.py::test_target" not in done.stdout


_PYTEST_STEP = {"run": "pytest -q services/x/tests"}


@pytest.mark.parametrize(
    "writer",
    [
        {"run": 'echo "PYTEST_ADDOPTS=-k not_onnx" >> "$GITHUB_ENV"'},
        {"run": "printf 'PYTEST_ADDOPTS=%s\\n' '-k not_onnx' >> \"$GITHUB_ENV\""},
        {"run": 'echo "PYTEST_ADDOPTS=-k x" >> "$GITHUB_ENV"', "if": "failure()"},
        {"run": "bash scripts/ci/smoke.sh"},
        # However the script is run, and whether or not its own tests would count.
        {"run": "bash scripts/ci/smoke.sh || true"},
        {"run": "if true; then\n  bash scripts/ci/smoke.sh\nfi || true"},
        {"run": "set +e\nbash scripts/ci/smoke.sh"},
        {"run": "cd . && bash scripts/ci/smoke.sh"},
        {"run": "source scripts/ci/smoke.sh"},
        {"run": "hand_on() {\n  bash scripts/ci/smoke.sh\n}\nhand_on"},
        {"run": 'echo "PYTEST_ADDOPTS=-k x" >> "$GITHUB_ENV"', "shell": "sh"},
    ],
)
def test_options_a_step_hands_to_later_steps_take_those_steps_out(writer, tmp_path) -> None:
    """Hospital verdict on C11: PYTEST_ADDOPTS written to GITHUB_ENV filters every later step."""
    script = 'echo "PYTEST_ADDOPTS=-k not_onnx" >> "$GITHUB_ENV"\n'
    before = _tree(tmp_path / "before", _workflow(steps=[writer, _PYTEST_STEP]), script)
    assert not _covered(_FILE, before)
    # A step that ran before the writer is not reached by it.
    after = _tree(tmp_path / "after", _workflow(steps=[_PYTEST_STEP, writer]), script)
    assert _covered(_FILE, after)


def test_a_comment_that_mentions_the_variable_takes_nothing_out(tmp_path) -> None:
    note = {"run": "# PYTEST_ADDOPTS is left alone here\necho ready"}
    assert _covered(_FILE, _tree(tmp_path, _workflow(steps=[note, _PYTEST_STEP])))


@pytest.mark.parametrize(
    "value",
    ["${{ vars.EXTRA }}", "-q ${{ vars.EXTRA }}", "${{ inputs.filter }} -q", "$EXTRA"],
)
def test_environment_options_nobody_can_read_take_the_commands_out(value, tmp_path) -> None:
    """Hospital verdict on C11: an expression-valued PYTEST_ADDOPTS may hold any filter."""
    for level in ("env", "job", "step"):
        workflow = _workflow(
            env={"PYTEST_ADDOPTS": value} if level == "env" else None,
            job={"env": {"PYTEST_ADDOPTS": value}} if level == "job" else None,
            step={"env": {"PYTEST_ADDOPTS": value}} if level == "step" else None,
        )
        assert not _covered(_FILE, _tree(tmp_path / level, workflow)), level


@pytest.mark.parametrize("level", ["job", "step"])
@pytest.mark.parametrize("value", [True, "true", "${{ matrix.experimental }}"])
def test_a_job_or_step_whose_failure_is_waved_through_does_not_count(
    level, value, tmp_path
) -> None:
    item = {"continue-on-error": value}
    workflow = _workflow(job=item) if level == "job" else _workflow(step=item)
    assert not _covered(_FILE, _tree(tmp_path, workflow))


def test_continue_on_error_false_still_counts(tmp_path) -> None:
    workflow = _workflow(job={"continue-on-error": False}, step={"continue-on-error": False})
    assert _covered(_FILE, _tree(tmp_path, workflow))


_GROUP = (
    "run_group() {\n"
    "  if out=$(python -m pytest -q -rs -p no:cacheprovider --cov=services --cov-append"
    ' --cov-report= "$@" 2>&1); then\n'
    "    rc=0\n"
    "  else\n"
    "    rc=$?\n"
    "  fi\n"
    "  printf '%s\\n' \"$out\"\n"
    '  [ "$rc" -eq 0 ] || exit "$rc"\n'
    "}\n"
    "  run_group services/x/tests services/y/test_b.py\n"
)


def test_a_group_call_counts_with_the_options_its_function_gives_pytest() -> None:
    commands = _commands(_GROUP)
    assert _covered(_FILE, commands)
    assert _covered("services/y/test_b.py", commands)


@pytest.mark.parametrize(
    "body_options",
    [
        '-k "not onnx" "$@"',
        '-m slow "$@"',
        '"$@" -k x',
        '--collect-only "$@"',
        '--setup-plan "$@"',
        '-o addopts=-kx "$@"',
        '--ignore=services/x/tests "$@"',
        '--ignore-glob="*test_a*" "$@"',
        '$EXTRA "$@"',
        '"$@" || true',
        '"$@" && true',
        "services/x/tests",
        'services/y; echo "$@"',
    ],
)
def test_options_inside_the_group_function_reach_every_call(body_options) -> None:
    """Hospital verdict on C11: the guard read the call lines and not the function body."""
    text = _GROUP.replace('--cov-report= "$@"', "--cov-report= " + body_options)
    assert text != _GROUP
    assert not _covered(_FILE, _commands(text))


def test_an_ignore_inside_the_group_function_leaves_the_other_files_covered() -> None:
    text = _GROUP.replace('"$@"', '--ignore=services/x/tests/test_a.py "$@"')
    commands = _commands(text)
    assert not _covered(_FILE, commands)
    assert _covered("services/x/tests/test_b.py", commands)


@pytest.mark.parametrize(
    "text",
    [
        "run_group services/x/tests\n",
        _GROUP + _GROUP,
        _GROUP.replace("run_group() {", 'run_group() {\n  pytest -k x "$@"'),
        _GROUP.replace("    rc=0\n", '    rc=0\n    pytest -k x "$@"\n'),
    ],
)
def test_a_group_call_without_one_readable_function_does_not_count(text) -> None:
    assert not _covered(_FILE, _commands(text))


def test_a_script_named_only_in_a_dead_branch_is_not_read(tmp_path) -> None:
    """Hospital verdict on C11 (G12): scripts are taken from the lines that can run."""
    dead = "if false; then\n  bash scripts/ci/smoke.sh\nfi\n"
    assert not _covered(_FILE, _tree(tmp_path / "dead", _workflow(run=dead), _SCRIPT))
    live = "if false; then\n  echo skip\nelse\n  bash scripts/ci/smoke.sh\nfi\n"
    assert _covered(_FILE, _tree(tmp_path / "live", _workflow(run=live), _SCRIPT))


@pytest.mark.parametrize(
    ("script", "counts"),
    [
        ('if true; then\n  echo a\nelif "$A"; then\n  pytest services/x/tests\nfi\n', False),
        ("if false; then\n  echo a\nelif false; then\n  pytest services/x/tests\nfi\n", False),
        ('if false; then\n  echo a\nelif "$A"; then\n  pytest services/x/tests\nfi\n', True),
        (
            'if "$A"; then\n  echo a\nelif true; then\n  echo b\nelse\n'
            "  pytest services/x/tests\nfi\n",
            False,
        ),
        (
            'if "$A"; then\n  echo a\nelif false; then\n  echo b\nelse\n'
            "  pytest services/x/tests\nfi\n",
            True,
        ),
        ("if false; then\n  echo a\nelif true; then\n  pytest services/x/tests\nfi\n", True),
    ],
)
def test_elif_and_else_branches_follow_the_branches_before_them(script, counts, tmp_path) -> None:
    commands = _tree(tmp_path, _workflow(run="bash scripts/ci/smoke.sh"), script)
    assert _covered(_FILE, commands) is counts


def _needing(gate: dict, job: dict | None = None, middle: dict | None = None) -> dict:
    """A workflow whose ``smoke`` job needs ``gate``, directly or through ``middle``."""
    waiting = {"runs-on": "ubuntu-latest", "steps": [{"run": "echo ready"}]}
    jobs = {"gate": {**waiting, **gate}}
    if middle is not None:
        jobs["middle"] = {**waiting, "needs": "gate", **middle}
    needs = "middle" if middle is not None else ["gate"]
    jobs["smoke"] = {**waiting, "needs": needs, **(job or {}), "steps": [_PYTEST_STEP]}
    return {"on": {"pull_request": None}, "jobs": jobs}


@pytest.mark.parametrize("own", [None, "success()", True, "true"])
def test_a_job_that_needs_a_job_that_may_not_run_does_not_count(own, tmp_path) -> None:
    """Lab receipt c11-1973-v1, P11: a skipped job skips every job that needs it."""
    job = {} if own is None else {"if": own}
    skipped = {"if": "github.event_name == 'workflow_dispatch'"}
    assert not _covered(_FILE, _tree(tmp_path / "direct", _needing(skipped, job)))
    assert not _covered(_FILE, _tree(tmp_path / "chain", _needing(skipped, job, middle={})))
    assert _covered(_FILE, _tree(tmp_path / "control", _needing({}, job)))
    assert _covered(_FILE, _tree(tmp_path / "long", _needing({}, job, middle={})))


@pytest.mark.parametrize("own", ["always()", "${{ always() }}", "!cancelled()"])
def test_a_job_that_runs_whatever_its_needs_did_still_counts(own, tmp_path) -> None:
    skipped = {"if": False}
    assert _covered(_FILE, _tree(tmp_path / "direct", _needing(skipped, {"if": own})))
    assert _covered(_FILE, _tree(tmp_path / "chain", _needing(skipped, {"if": own}, middle={})))


def test_a_needed_job_that_runs_whatever_its_own_needs_did_restores_the_chain(tmp_path) -> None:
    workflow = _needing({"if": False}, middle={"if": "always()"})
    assert _covered(_FILE, _tree(tmp_path, workflow))


def test_a_job_that_needs_a_job_the_workflow_does_not_define_does_not_count(tmp_path) -> None:
    workflow = _needing({})
    workflow["jobs"]["smoke"]["needs"] = ["gate", "absent"]
    assert not _covered(_FILE, _tree(tmp_path, workflow))


def test_jobs_that_need_each_other_do_not_count(tmp_path) -> None:
    workflow = _needing({"needs": "smoke"})
    assert not _covered(_FILE, _tree(tmp_path, workflow))


def test_a_needed_job_whose_failure_is_waved_through_does_not_take_the_job_out(tmp_path) -> None:
    """Only whether the needed job runs matters here; its own tests are judged separately."""
    assert _covered(_FILE, _tree(tmp_path, _needing({"continue-on-error": True})))


@pytest.mark.parametrize(
    "addopts",
    [
        '-k "not test_a"',
        "-m unit",
        "--collect-only",
        "-v --ignore=services/x/tests",
        "\n    -v\n    -k not_a",
        "--strict-markers",
    ],
)
def test_options_in_the_root_ini_reach_every_command(addopts, tmp_path) -> None:
    """Lab receipt c11-1973-v1, P16: ``addopts`` in pytest.ini is read like the command line."""
    ini = f"[pytest]\naddopts = {addopts}\n"
    assert not _covered(_FILE, _tree(tmp_path / "ini", _workflow(), ini=ini))
    script = _tree(tmp_path / "script", _workflow(run="bash scripts/ci/smoke.sh"), _SCRIPT, ini)
    assert not _covered(_FILE, script)
    # ``-o addopts=`` empties the ini's addopts, on the command line or from the environment.
    cleared = _workflow(run="pytest -q -o addopts= services/x/tests")
    assert _covered(_FILE, _tree(tmp_path / "cleared", cleared, ini=ini))
    environment = _workflow(env={"PYTEST_ADDOPTS": "-o addopts="})
    assert _covered(_FILE, _tree(tmp_path / "environment", environment, ini=ini))


@pytest.mark.parametrize(
    "ini",
    [
        "[pytest]\naddopts =\n    -v\n    --tb=short\n",
        "[pytest]\ntestpaths = tests_v9\n",
        "[pytest]\naddopts =\n",
        "[other]\naddopts = -k nothing\n",
    ],
)
def test_an_ini_whose_options_are_understood_leaves_the_commands_in(ini, tmp_path) -> None:
    assert _covered(_FILE, _tree(tmp_path, _workflow(), ini=ini))


def test_an_ignore_in_the_root_ini_leaves_the_other_files_covered(tmp_path) -> None:
    ini = "[pytest]\naddopts = --ignore=services/x/tests/test_b.py\n"
    commands = _tree(tmp_path, _workflow(run="pytest -q services/x"), ini=ini)
    assert _covered(_FILE, commands)
    assert not _covered("services/x/tests/test_b.py", commands)


def test_the_root_ini_of_this_repository_is_read() -> None:
    """The real file has an ``addopts``; an empty reading would mean the parser missed it."""
    assert _ini_addopts(ROOT)


@pytest.mark.parametrize(
    ("extra", "addopts", "ran"),
    [((), None, False), (("-o", "addopts="), None, True), ((), "-o addopts=", True)],
    ids=["ini", "emptied-on-the-command-line", "emptied-from-the-environment"],
)
def test_pytest_itself_obeys_the_ini_options_until_they_are_emptied(
    extra, addopts, ran, tmp_path
) -> None:
    """Ties the reading of the ini's ``addopts`` to what pytest does with it."""
    tests = tmp_path / "services" / "x" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_a.py").write_text("def test_target():\n    assert True\n", encoding="utf-8")
    (tests / "test_b.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")
    (tmp_path / "pytest.ini").write_text('[pytest]\naddopts = -k "not test_a"\n', encoding="utf-8")
    environment = dict(os.environ) | {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    environment.pop("PYTEST_ADDOPTS", None)
    if addopts is not None:
        environment["PYTEST_ADDOPTS"] = addopts
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-rA", *extra, "services"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "PASSED services/x/tests/test_b.py::test_other" in done.stdout
    assert ("PASSED services/x/tests/test_a.py::test_target" in done.stdout) == ran


_REPLACED = {
    "group-function-defined-again-on-one-line": _GROUP.replace(
        "  run_group services", "run_group() { true; }\n  run_group services"
    ),
    "group-function-defined-again-by-keyword": _GROUP.replace(
        "  run_group services", "function run_group { true; }\n  run_group services"
    ),
    "group-function-defined-again-hiding-the-result": _GROUP.replace(
        "  run_group services",
        'run_group() { python -m pytest "$@" || true; }\n  run_group services',
    ),
    "python-is-a-function": "python() { true; }\n" + _GROUP,
    "python-is-a-function-by-keyword": "function python { true; }\n" + _GROUP,
    "pytest-is-a-function": "pytest() { true; }\npytest -q services/x/tests\n",
    "pytest-is-a-function-over-lines": "pytest() {\n  true\n}\npytest -q services/x/tests\n",
    "python3-is-a-function": ("python3() { true; }\npython3 -m pytest -q services/x/tests\n"),
}


@pytest.mark.parametrize("text", _REPLACED.values(), ids=_REPLACED.keys())
def test_a_function_in_place_of_a_command_the_guard_reads_does_not_count(text, tmp_path) -> None:
    """Lab receipt 1976-v2, A05: bash runs the function, and the step passes with no test run."""
    done = subprocess.run(  # noqa: S603
        ["bash", "-e", "-c", text],  # noqa: S607
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert not _covered(_FILE, _commands(text))
    assert not _covered("services/y/test_b.py", _commands(text))


def test_another_function_beside_the_group_function_leaves_the_calls_in() -> None:
    text = "note() { echo ready; }\nfunction mark {\n  echo ready\n}\n" + _GROUP
    assert _covered(_FILE, _commands(text))


# A configuration file pytest reads in place of the root pytest.ini, each with the options
# that make pytest collect and run nothing.
_RIVALS = {
    "pytest.ini": "[pytest]\naddopts = --collect-only\n",
    ".pytest.ini": "[pytest]\naddopts = --collect-only\n",
    "pytest.toml": '[pytest]\naddopts = ["--collect-only"]\n',
    ".pytest.toml": '[pytest]\naddopts = ["--collect-only"]\n',
    "pyproject.toml": '[tool.pytest.ini_options]\naddopts = "--collect-only"\n',
    "tox.ini": "[pytest]\naddopts = --collect-only\n",
    "setup.cfg": "[tool:pytest]\naddopts = --collect-only\n",
}
# The same names without a pytest section: pytest goes on to the root pytest.ini.
_BYSTANDERS = {
    "pyproject.toml": '[project]\nname = "x"\n',
    "tox.ini": "[tox]\nenvlist = py312\n",
    "setup.cfg": "[metadata]\nname = x\n",
}


def _failing_tree(tmp_path: Path) -> Path:
    tests = tmp_path / "services" / "x" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_a.py").write_text("def test_target():\n    assert False\n", encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    return tests


def _pytest_in(tmp_path: Path) -> int:
    environment = dict(os.environ) | {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    environment.pop("PYTEST_ADDOPTS", None)
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "services/x/tests"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    return done.returncode


@pytest.mark.parametrize("where", ["services/x/tests", "services/x", "services"])
@pytest.mark.parametrize("name", _RIVALS)
def test_a_configuration_file_nearer_than_the_root_ini_takes_the_file_out(
    name, where, tmp_path
) -> None:
    """Lab receipt 1976-v2, B01. pytest itself confirms the failing test is not run."""
    _failing_tree(tmp_path)
    assert _pytest_in(tmp_path) == 1
    assert not _shadowed(_FILE, tmp_path)
    (tmp_path / where / name).write_text(_RIVALS[name], encoding="utf-8")
    assert _pytest_in(tmp_path) == 0
    assert _shadowed(_FILE, tmp_path)


@pytest.mark.parametrize("name", ["pytest.toml", ".pytest.toml"])
def test_a_configuration_file_that_outranks_the_root_ini_takes_every_file_out(
    name, tmp_path
) -> None:
    _failing_tree(tmp_path)
    (tmp_path / name).write_text(_RIVALS[name], encoding="utf-8")
    assert _pytest_in(tmp_path) == 0
    assert _shadowed(_FILE, tmp_path)


@pytest.mark.parametrize("name", _BYSTANDERS)
def test_a_file_without_a_pytest_section_leaves_the_file_in(name, tmp_path) -> None:
    tests = _failing_tree(tmp_path)
    (tests / name).write_text(_BYSTANDERS[name], encoding="utf-8")
    assert _pytest_in(tmp_path) == 1
    assert not _shadowed(_FILE, tmp_path)


def test_a_file_under_a_nearer_configuration_file_is_reported_as_unnamed(tmp_path) -> None:
    """What the guard reports for this repository goes through the same rule."""
    tests = _failing_tree(tmp_path)
    commands = _commands(_COMMAND + "\n")
    assert _unnamed({_FILE}, commands, tmp_path) == []
    (tests / "pytest.ini").write_text(_RIVALS["pytest.ini"], encoding="utf-8")
    assert _unnamed({_FILE}, commands, tmp_path) == [_FILE]
    assert _unnamed({_FILE}, [], tmp_path / "elsewhere") == [_FILE]


def test_a_configuration_file_beside_another_service_leaves_the_file_in(tmp_path) -> None:
    _failing_tree(tmp_path)
    other = tmp_path / "services" / "y"
    other.mkdir()
    (other / "pytest.ini").write_text(_RIVALS["pytest.ini"], encoding="utf-8")
    below = tmp_path / "services" / "x" / "tests" / "data"
    below.mkdir()
    (below / "pytest.ini").write_text(_RIVALS["pytest.ini"], encoding="utf-8")
    assert _pytest_in(tmp_path) == 1
    assert not _shadowed(_FILE, tmp_path)


_COMMAND = "pytest -q services/x/tests"
# Shell texts in which a failing command does not fail the script under ``bash -e``.
_SWALLOWED = {
    "and-or": "CMD && echo ok || true\n",
    "and-then-more-lines": "CMD && echo ok\necho end\n",
    "and-continued-on-the-next-line": "CMD &&\n  echo ok || true\necho end\n",
    "or": "CMD || true\n",
    "function-never-called": "check() {\n  CMD\n}\necho end\n",
    "function-keyword-never-called": "function check {\n  CMD\n}\necho end\n",
    "loop-over-nothing": "for s in; do\n  CMD\ndone\necho end\n",
    "while-false": "while false; do\n  CMD\ndone\necho end\n",
    "until-true": "until true; do\n  CMD\ndone\necho end\n",
    "case-not-taken": "case none in\n  some)\n    CMD\n    ;;\nesac\necho end\n",
    "group-or": "{\n  CMD\n} || true\n",
    "subshell-or": "(\n  CMD\n) || true\n",
    "if-or": "if true; then\n  CMD\nfi || true\n",
    "if-and": "if true; then\n  CMD\nfi && echo ok\necho end\n",
    "if-piped": "if true; then\n  CMD\nfi | cat\n",
    "after-exit": "exit 0\nCMD\n",
    "after-exit-below-a-one-line-if": "if true; then echo ready; fi\nexit 0\nCMD\n",
    "errexit-switched-off": "set +e\nCMD\necho end\n",
    "errexit-switched-off-by-name": "set +o errexit\nCMD\necho end\n",
    "errexit-switched-off-after-another-option": "set -u +e\nCMD\necho end\n",
    "errexit-switched-off-with-another-option": "set +ue\nCMD\necho end\n",
    "errexit-switched-off-after-a-named-option": "set -o pipefail +o errexit\nCMD\necho end\n",
    "errexit-switched-off-by-shopt": "shopt -u -o errexit\nCMD\necho end\n",
    "errexit-switched-off-by-shopt-in-one-word": "shopt -uo errexit\nCMD\necho end\n",
    "errexit-switched-off-after-a-command": "echo ready; set +e\nCMD\necho end\n",
    "errexit-switched-off-after-and": "true && set +e\nCMD\necho end\n",
    "errexit-switched-off-in-a-function": "relax() {\n  set +e\n}\nrelax\nCMD\necho end\n",
    "exit-trap": "trap 'exit 0' EXIT\nCMD\n",
    "error-trap": "trap 'exit 0' ERR\nCMD\necho end\n",
    "trap-set-in-a-function": "arm() {\n  trap 'exit 0' EXIT\n}\narm\nCMD\n",
    "group-opened-with-a-command": "{ echo ready\n  CMD\n} || true\n",
    "group-after-and": "true && {\n  CMD\n} || true\n",
    "group-opened-with-an-expansion": '{ echo "${HOME}"\n  CMD\n} || true\n',
    "subshell-opened-with-a-command": "(echo ready\n  CMD\n) || true\n",
    "piped-loop-over-nothing": ": | while read -r s; do\n  CMD\ndone\necho end\n",
    "inside-a-substitution": 'echo "$(\n  CMD\n)"\necho end\n',
    "inside-a-here-document": "cat <<EOF\nCMD\nEOF\n",
    "inside-a-quoted-here-document": "cat <<-'EOF'\nCMD\nEOF\n",
    "loop-over-a-word-that-reads-done": "for s in ${done:-}; do\n  CMD\ndone\necho end\n",
}
# Shell texts in which the same failure does fail the script.
_FATAL = {
    "plain": "CMD\necho end\n",
    "then-semicolon": "CMD; echo end\n",
    "inside-if": "if true; then\n  CMD\nfi\necho end\n",
    "after-a-loop": "for s in a b; do\n  echo ready\ndone\nCMD\necho end\n",
    "after-a-one-line-loop": "for s in a b; do echo ready; done\nCMD\n",
    "after-a-function": "check() {\n  if true; then\n    echo ready\n  fi\n}\ncheck\nCMD\n",
    "after-a-case": "case one in\n  one)\n    echo ready\n    ;;\nesac\nCMD\n",
    "after-a-group": "{\n  echo ready\n}\nCMD\n",
    "after-a-conditional-exit": "if false; then\n  exit 0\nfi\nCMD\n",
    "after-an-exit-under-a-condition-not-met": 'if [ -n "${NEVER:-}" ]; then\n  exit 0\nfi\nCMD\n',
    "after-a-one-line-if": "if true; then echo ready; fi\nCMD\n",
    "after-a-group-opened-with-a-command": "{ echo ready\n}\nCMD\n",
    "after-a-one-line-group": "{ echo ready; }\nCMD\n",
    "after-a-one-line-subshell": "(echo ready)\nCMD\n",
    "after-a-piped-loop": "echo a | while read -r s; do\n  echo ready\ndone\nCMD\n",
    "after-a-substitution": 'echo "$(\n  echo ready\n)"\nCMD\n',
    "after-a-here-document": "cat <<EOF\nready\nEOF\nCMD\n",
    "after-a-here-document-of-code": (
        "python3 - <<'PY'\nfor s in (1, 2):\n    d = {\n        s: (\n        )\n    }\nPY\nCMD\n"
    ),
    "after-a-here-document-with-an-open-brace": "cat <<EOF\nopen {\nEOF\nCMD\n",
    "after-a-here-string": "cat <<<ready\nCMD\n",
    "after-another-option-is-set": "set -u\nCMD\necho end\n",
    "after-another-option-is-unset": "set +u +x\nCMD\necho end\n",
    "after-a-named-option-is-unset": "set +o pipefail\nCMD\necho end\n",
    "after-shopt-sets-another-option": "shopt -s nullglob\nCMD\necho end\n",
    "after-shopt-unsets-another-option": "shopt -u nullglob\nCMD\necho end\n",
    "after-errexit-is-set-again": "set -u -e\nCMD\necho end\n",
    "after-shopt-sets-errexit": "shopt -s -o errexit\nCMD\necho end\n",
}


def _bash(text: str) -> int:
    done = subprocess.run(  # noqa: S603
        ["bash", "-e", "-c", text.replace("CMD", "false")],  # noqa: S607
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    return done.returncode


@pytest.mark.parametrize("text", _SWALLOWED.values(), ids=_SWALLOWED.keys())
def test_a_failure_the_shell_swallows_does_not_count(text, tmp_path) -> None:
    """Hospital verdict on PR 1976. bash itself confirms each text exits 0 on a failure."""
    assert _bash(text) == 0
    step = text.replace("CMD", _COMMAND)
    assert not _covered(_FILE, _tree(tmp_path / "step", _workflow(run=step)))
    script = _tree(tmp_path / "script", _workflow(run="bash scripts/ci/smoke.sh"), step)
    assert not _covered(_FILE, script)


@pytest.mark.parametrize("text", _FATAL.values(), ids=_FATAL.keys())
def test_a_failure_the_shell_stops_at_still_counts(text, tmp_path) -> None:
    assert _bash(text) != 0
    step = text.replace("CMD", _COMMAND)
    assert _covered(_FILE, _tree(tmp_path / "step", _workflow(run=step)))
    script = _tree(tmp_path / "script", _workflow(run="bash scripts/ci/smoke.sh"), step)
    assert _covered(_FILE, script)


@pytest.mark.parametrize(
    "call",
    [
        "bash scripts/ci/smoke.sh || true",
        "bash scripts/ci/smoke.sh && echo ok",
        "bash scripts/ci/smoke.sh | tee log.txt",
        "scripts/ci/smoke.sh || echo failed",
        "bash scripts/ci/smoke.sh &",
        "check() {\n  bash scripts/ci/smoke.sh\n}\n",
        "bash scripts/ci/smoke.sh; fi || true",
    ],
)
def test_a_script_whose_result_the_step_hides_does_not_count(call, tmp_path) -> None:
    assert not _covered(_FILE, _tree(tmp_path / "hidden", _workflow(run=call), _SCRIPT))
    plain = _workflow(run="bash scripts/ci/smoke.sh --fast; echo done")
    assert _covered(_FILE, _tree(tmp_path / "plain", plain, _SCRIPT))
    bare = _workflow(run="scripts/ci/smoke.sh; echo done")
    assert _covered(_FILE, _tree(tmp_path / "bare", bare, _SCRIPT))


@pytest.mark.parametrize(
    "script",
    [
        _COMMAND + "\n",
        "set -u\n" + _COMMAND + "\n",
        "set -euo pipefail\nset +e\n" + _COMMAND + "\n",
        "set -euo pipefail\nset -u +e\n" + _COMMAND + "\n",
        "set -e\nshopt -uo errexit\n" + _COMMAND + "\n",
        "if true; then\n  set -e\nfi\n" + _COMMAND + "\n",
        _COMMAND + "\nset -e\n",
    ],
)
def test_a_script_that_goes_on_after_a_failure_does_not_count(script, tmp_path) -> None:
    """A script runs in its own shell: without its own ``set -e`` a failed pytest is not fatal."""
    workflow = _workflow(run="bash scripts/ci/smoke.sh")
    assert not _covered(_FILE, _tree(tmp_path, workflow, script, strict=False))


@pytest.mark.parametrize("first", ["set -e", "set -euo pipefail", "set -o errexit", "set -eu"])
def test_a_script_that_stops_at_a_failure_counts(first, tmp_path) -> None:
    script = f"#!/usr/bin/env bash\n# strict\n{first}\n{_COMMAND}\n"
    workflow = _workflow(run="bash scripts/ci/smoke.sh")
    assert _covered(_FILE, _tree(tmp_path, workflow, script, strict=False))


@pytest.mark.parametrize("shell", ["bash {0}", "sh", "python", "pwsh", "bash --noprofile {0}"])
def test_a_step_under_a_shell_the_guard_does_not_know_does_not_count(shell, tmp_path) -> None:
    """Only the runner's default shell and ``bash`` are known to stop at a failed command."""
    assert not _covered(_FILE, _tree(tmp_path / "step", _workflow(step={"shell": shell})))
    defaults = {"defaults": {"run": {"shell": shell}}}
    assert not _covered(_FILE, _tree(tmp_path / "job", _workflow(job=defaults)))
    workflow = {**_workflow(), **defaults}
    assert not _covered(_FILE, _tree(tmp_path / "workflow", workflow))
    # The nearest setting wins, as on the runner.
    restored = {**_workflow(step={"shell": "bash"}), **defaults}
    assert _covered(_FILE, _tree(tmp_path / "restored", restored))


def test_a_job_default_shell_is_nearer_than_the_workflow_default(tmp_path) -> None:
    sh, bash = ({"defaults": {"run": {"shell": name}}} for name in ("sh", "bash"))
    assert _covered(_FILE, _tree(tmp_path / "job-wins", {**_workflow(job=bash), **sh}))
    assert not _covered(_FILE, _tree(tmp_path / "job-loses", {**_workflow(job=sh), **bash}))


def test_every_file_that_says_it_runs_in_live_pg_proofs_is_run_there() -> None:
    """A live proof that the job stops naming would skip silently everywhere else."""
    claims = sorted(
        p.relative_to(ROOT).as_posix()
        for p in (ROOT / "tests_v9").glob("test_*.py")
        if p.resolve() != Path(__file__).resolve()
        and 'Runs in "Live PG Proofs"' in p.read_text(encoding="utf-8")
    )
    assert "tests_v9/test_crop_sample_query_live_pg.py" in claims
    workflow = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    runs = " ".join(
        step.get("run") or ""
        for step in workflow["jobs"]["live-pg-fake-connection-proofs"]["steps"]
    ).split()
    assert [path for path in claims if path not in runs] == []


@pytest.mark.parametrize(
    "before",
    [
        "cd elsewhere",
        "pushd elsewhere",
        "cd elsewhere && echo moved",
        "move() {\n  cd elsewhere\n}\nmove",
        "if true; then\n  cd elsewhere\nfi",
    ],
)
def test_a_text_that_changes_directory_does_not_count(before, tmp_path) -> None:
    """pytest resolves the paths it is given against the directory it starts in."""
    step = f"{before}\n{_COMMAND}\n"
    assert not _covered(_FILE, _tree(tmp_path / "step", _workflow(run=step)))
    script = _tree(tmp_path / "script", _workflow(run="bash scripts/ci/smoke.sh"), step)
    assert not _covered(_FILE, script)
    # The step moves, then runs the script from there.
    moved = f"{before}\nbash scripts/ci/smoke.sh\n"
    assert not _covered(_FILE, _tree(tmp_path / "moved", _workflow(run=moved), _COMMAND + "\n"))
    # A word that only starts like one of these is not one of them.
    named = "cdk synth\ntraps=0\n" + _COMMAND + "\n"
    assert _covered(_FILE, _tree(tmp_path / "named", _workflow(run=named)))


def test_a_step_that_starts_in_another_directory_does_not_count(tmp_path) -> None:
    elsewhere = {"working-directory": "elsewhere"}
    assert not _covered(_FILE, _tree(tmp_path / "step", _workflow(step=elsewhere)))
    defaults = {"defaults": {"run": elsewhere}}
    assert not _covered(_FILE, _tree(tmp_path / "job", _workflow(job=defaults)))
    assert not _covered(_FILE, _tree(tmp_path / "all", {**_workflow(), **defaults}))
    # A script the step runs starts where the step does.
    called = _workflow(step={"run": "bash scripts/ci/smoke.sh", **elsewhere})
    assert not _covered(_FILE, _tree(tmp_path / "script", called, _COMMAND + "\n"))
    # Other defaults leave the step where it is.
    other = {"defaults": {"run": {"shell": "bash"}}}
    assert _covered(_FILE, _tree(tmp_path / "other", {**_workflow(job=other), **other}))


def _group_bodies() -> list[str]:
    """Body of every ``run_group`` a workflow step defines."""
    bodies = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for job in (workflow.get("jobs") or {}).values():
            for step in job.get("steps", []):
                bodies += WRAPPER.findall(step.get("run") or "")
    return bodies


@pytest.mark.parametrize(
    ("summary", "status", "passes"),
    [
        ("3 passed in 0.10s", 0, True),
        ("1 failed, 2 passed in 0.10s", 1, False),
        ("2 passed, 1 skipped in 0.10s", 0, False),
        ("no tests ran in 0.10s", 5, False),
    ],
)
def test_the_group_function_itself_stops_the_step_when_pytest_does_not_pass(
    summary, status, passes
) -> None:
    """The guard reads the options of ``run_group`` and takes on trust that its body passes a
    failure on. This runs the body under ``bash -e`` with a stand-in for python that prints a
    pytest summary and returns its status: the step must go on only after a clean pass.
    """
    bodies = _group_bodies()
    assert bodies, "no workflow step defines run_group"
    for body in bodies:
        text = (
            f"python() {{ printf '%s\\n' '{summary}'; return {status}; }}\n"
            f"run_group() {{\n{body}\n}}\n"
            "run_group services/x/tests\necho went-on\n"
        )
        done = subprocess.run(  # noqa: S603
            ["bash", "-e", "-c", text],  # noqa: S607
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
        assert summary in done.stdout, done.stderr
        assert (done.returncode == 0) is passes, done.stdout + done.stderr
        assert ("went-on" in done.stdout) is passes
