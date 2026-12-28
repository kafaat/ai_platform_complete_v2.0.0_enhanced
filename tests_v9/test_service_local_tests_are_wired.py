"""Test files that run only when CI names them: keep every one named.

pytest.ini limits testpaths to tests_v9, so ``services/<name>/test_*.py`` runs only when a
workflow step, or a script a step calls, passes its path or its directory to pytest. On
main at 9accb437 two passing files were named by neither and so ran nowhere: supervisor-agent
``test_remote_sensing_skill_observation.py`` (12 tests) and qdrant-seed
``test_seed_claim_provenance.py`` (2). The lab also showed that removing a supervisor file
from its group went unnoticed (receipt c10-1961-v1, mutants Z04 and B4).

The rule throughout: a file counts as named only through text the guard reads in full.
Whatever it has no reading for takes the command, the text, the step or the job out, instead
of being guessed at. Hidden failures were first refused form by form; the hospital's verdict
on PR 1976 at 8c203bd1 showed eleven more forms and that the list had no end, so the reading
now starts from the few shapes the tree uses and refuses the rest.

Which commands. A directory argument covers every test file under it: Runtime Real Smoke
runs ``services/edge-inference/tests`` through ``scripts/ci/runtime_real_smoke.sh``, the one
pull_request job that installs onnxruntime, which ``test_onnx_batch_contract.py`` needs. A
command covers a file when it names the file or a directory above it, and does not take it
out again with ``--ignore``, ``--ignore=``, ``--ignore-glob`` (whatever the pattern starts
with, matching the file or a directory above it) or ``--deselect``. pytest 9 runs a path
named outright even when an ignore matches that same path; here such a line does not count,
so it has to be rewritten rather than trusted. pytest drops every test whose id starts with
the ``--deselect`` operand (measured on pytest 9: ``services/x/t`` drops every file whose
path starts so, and ``test_a.py::test`` every test whose name does), so a file is out when
its id and the operand share a start in either direction. Other files stay covered.

A command counts only when every word it gives pytest is understood (hospital verdict on
carrier C11). Understood are: paths written out in full; the exclusions above, with an
operand written relative to the repository root (``./`` is dropped; an empty, absolute or
``..`` operand cannot be matched to a file, so the command is out); the options in FLAG and
VALUED, which change neither what is collected nor whether it runs; and
``-p no:cacheprovider`` and ``-o addopts=`` with exactly those values. Anything else puts
the command out: ``-k`` and ``-m`` in every spelling, ``--collect-only``, ``--setup-plan``,
``--fixtures``, ``--version``, ``-o`` rewriting the ini, ``-p`` switching a plugin on or
off, a bare ``--cov`` (which takes the next word as its source), and a path with ``*``,
``?``, ``[``, ``{`` or ``~`` in it, which the shell matches against the tree before pytest
sees it (``*`` does not cross ``/`` there, so ``services/auth/*o*_*.py`` does not reach
``tests/``). Adding an option to a command that covers a listed service means adding it to
FLAG or VALUED here, deliberately. One test runs real pytest on the rejected forms, so the
reading here cannot drift from what pytest does (counter-review of PR 1963, CR-01; lab
mutant W13).

Which lines. A text is read line by line, as bash splits a line into words: quotes are
removed, and ``#`` opens a comment only where a word starts, so ``--junitxml=r#x || true``
keeps its ``|| true``. Every line outside the one ``run_group`` function has to be one of:

- blank, or a comment;
- ``set`` switching errexit, nounset or pipefail on (``set -euo pipefail``);
- the interpreter a script reads from the environment with python as its default
  (``PYTHON_BIN="${PYTHON_BIN:-python}"``);
- ``if`` or ``elif`` over known commands joined by ``&&`` or ``||``, ``then``, ``else``,
  ``fi``, each on a line of its own;
- known commands separated by ``;``.

Known commands are ``pytest``, ``python -m pytest`` (or the defaulted interpreter in
python's place), ``run_group``, and a few that leave the shell as they found it: ``echo``,
``pip install`` of named requirements, python on a script under ``scripts/``, ``bash`` on a
script under ``scripts/ci`` or that script by its path, ``true`` and ``false``. No word may
be one the shell expands (``$X``, a backtick), and output may go only to ``/dev/null`` or
to another stream of the command. One line that is none of these takes the whole text out:
``|``, ``||``, ``&`` or ``&&`` after a command (bash -e does not stop at a failure left of
them), ``exec``, ``exit``, ``eval``, ``source``, ``trap``, ``cd``, ``export``, any other
assignment, any other function, a loop, a ``case``, a group, a subshell, a here-document, a
quote left open at the end of a line, ``set +e``, ``set -n``, ``shopt``, an ``if`` closed
by anything but ``fi`` alone. So does ``${{ }}`` anywhere in a step's text, a comment
included: the runner puts its value in before the shell reads the text, and the value may
be any lines at all.

Within a text that is read, a branch under a literal ``if false`` / ``if ! true`` (alone or
``&&``-ed with anything) or the ``else`` of ``if true`` does not run (lab mutant W11), and
a script's commands count only after its own ``set -e`` / ``set -o errexit`` outside every
``if``: a step runs under ``bash -e``, a script in a shell of its own. A script a step runs
by its path is started by the program its first line names, so it is read only under
``#!/usr/bin/env bash`` or ``#!/bin/bash`` (SHEBANGS; lab receipt 1976-v3, R10 and R11:
``#!/bin/true``, ``#!/usr/bin/env -S bash -n``); ``bash x.sh`` does not read that line.
The line is compared byte for byte, so a byte-order mark in front of it, a space after
``#!`` and a carriage return at its end are refused too.
Tests run real bash
on the forms that hide a failure, on the forms that count, and on forms the shell would
stop at but the guard does not read, and compare the guard's words with the words bash
hands a command.

``run_group`` is a shell function, so its calls carry paths only and the options sit on the
one pytest line of its body, the line that takes ``"$@"``. Those options are read in front
of every call; a text with no such function, more than one, or more than one such line is
not read at all. What else the body does, and whether it passes pytest's failure on, is not
read from its text: one test runs each body under ``bash -e``, once for every call with that
call's own paths and with a file named ``python`` first on PATH, and requires the step to
stop on a failure, on a skip and on an empty run.

Which steps. A step counts when it has no ``if:`` or one that holds on every pull_request
run that reaches it (``always()``, ``success()``, ``!cancelled()``, ``true``), no
``continue-on-error`` but false, no ``working-directory`` (paths are read from the
repository root) and no shell but the default or ``bash`` (its own, else the job's default,
else the workflow's). Its environment (workflow, job and step; the nearest wins) may set
PYTEST_ADDOPTS and nothing else: that one is read as options in front of every pytest
command under it, scripts included (lab mutant W17), and any other variable may change what
bash, python or pytest do, as ``PY: "true"`` does to a script that reads its interpreter
from ``PY``. A step whose text, or a script it mentions (however the script is run), names
GITHUB_ENV or GITHUB_PATH outside a comment line may set any variable, or put any ``python``
first on PATH, for every later step of the job: that step and the steps after it do not
count (hospital verdict on C11; lab receipt 1976-v2, A18 and A19). One line may write a
directory there, whole and as it stands (PATH_WRITERS): Unit Tests adds its pinned Redis
before the steps that name most files.

``addopts`` in the root pytest.ini is read the same way, in front of the environment's
options, unless the command or the environment empties it with ``-o addopts=`` (lab receipt
c11-1973-v1, probe P16). Only the root pytest.ini is read. pytest takes the first
configuration file it finds from the directory its arguments share upwards, so a file is
out when one sits in any directory between it and the root (``pytest.toml``,
``.pytest.toml``, ``pytest.ini``, ``.pytest.ini`` as they are; ``pyproject.toml``,
``tox.ini`` and ``setup.cfg`` when they carry pytest's section), and every file is out when
a ``pytest.toml`` or ``.pytest.toml`` stands beside the root pytest.ini, which pytest reads
first (lab receipt 1976-v2, B01). What such a file says is not read. In the root pytest.ini
itself any key outside INI_KEYS takes every command out: ``python_files`` and its like change
what pytest collects under a directory it is given (B09).

pytest loads every ``conftest.py`` above a path it is given, up to the root, and every one
below it as it collects, and a hook reaches the whole run from wherever it was loaded. A
command counts only when none of those files spells a hook (a name starting ``pytest_``,
which is how pytest knows one; the module ``pytest_asyncio`` is none), ``pytest_plugins``,
``collect_ignore`` or a star import, and when every path it names lies inside the
repository (B05 to B07). The spellings are looked for twice. Once in the names and the text
constants Python's own parser gives for the file's bytes, which is how pytest reads it: the
parser decodes by the coding line, ends a line at a lone carriage return, joins a line that
ends in a backslash to the next and folds every identifier to NFKC, and a reader of the
text missed each of these in turn (lab receipts 1976-v3 and 1976-v4, hospital verdict at
1c5bc1a1: a hook spelled with a letter that only becomes ``p`` after the fold or in bytes
that only spell it in ``utf-7``, a star import split over two lines). And once in the text
as UTF-8, where a comment that spells a hook is enough. A file Python cannot parse, or one
whose coding line names anything but UTF-8 (``coding: utf8`` included), is refused unread.
pytest collects through a link to a directory and this reader does not, so a command that
names a directory holding such a link does not count (V02).

Which jobs. Only workflows that run on every ``pull_request`` to main count. A file named
only in a workflow that runs by hand or on a schedule does not gate a change (lab receipt
1963-v1, mutant W5), and neither does one whose trigger has a ``paths`` or ``paths-ignore``
filter, a branch filter that leaves main out, or ``types`` without ``opened`` and
``synchronize`` (lab mutants W15 and W16). A job counts when it runs on an ``ubuntu-*``
image, where ``run`` is ``bash -e``, and has no key outside JOB_KEYS: ``container`` brings
an image and an environment of its own, and ``services``, ``strategy``, ``environment`` or
a reusable workflow change where, how often or whether the steps run. Its ``if:`` and
``continue-on-error`` are read as a step's are (CR-02). A job that ``needs`` another counts
only when every job it needs, however far back, always runs too, because a skipped job
skips the jobs that need it; ``always()`` and ``!cancelled()`` on the job itself run it
regardless (probe P11).

Still not seen. Other shell conditions (``if python -m pytest --version``) are not
evaluated and both their branches count as reachable. A condition is read as never holding
only when a literal ``false`` stands in an ``&&`` chain with no ``||`` in it, so
``if false || false`` hides a command the guard still counts (hospital verdict on PR 1976
at ba8bd27f, N12). What a known command does to the
files is not read: a ``pip install`` that brings a pytest plugin, a python script that
writes a ``pytest.ini`` or a ``conftest.py``; nor is what an earlier step whose text is not
read leaves in the tree. In a ``conftest.py`` only the spelling of a
hook is looked for: a fixture, code at module level and a hook name put together at run
time are not read, and a hook in the root ``conftest.py`` that rewrites every result would
hide this file's own failure with the rest. Code python runs outside pytest's own files is
not read either: an ``__init__.py`` beside the tests or any module they import can end the
process with status 0 at import (N06), and so can a plugin of another tool that pytest
loads, such as a coverage plugin named in ``.coveragerc`` or in a file ``--cov-config``
points to (N16, R18). The same holds for whatever python loads in place of pytest or
before it. A module at the repository root, or in any directory on ``sys.path``, that has
the name of a module pytest or one of its plugins imports (``pytest.py``, ``pluggy.py``,
a standard-library name) is taken instead of the real one and can end the run with status
0 before any test; CI runs ``python -m pytest`` from the root, so the root is on that
path, and this file run the same way would import the planted module too. So can
``sitecustomize``, ``usercustomize`` or a ``.pth`` file (lab receipt 1976-v6, X01 and
X07). No reading of the workflows and of ``conftest.py`` files sees this class, and naming
it here does not close it. What answers part of it is a step that runs:
scripts/ci/pytest_failure_canary_guard.py, the last test step of the two jobs whose
commands count here (Unit Tests and Runtime Real Smoke), runs one test that always fails by
both spellings, ``pytest`` and ``python -m pytest``, each bare and each with the options of
those jobs' steps that make pytest load more (``--cov``, ``-n auto``; lab receipt 1989-v1,
T15, T16 and T20), and requires status 1 and a last line that counts one failed test
(tests_v9/test_pytest_failure_canary.py, which also reads the steps and fails when one
passes an option the canary leaves out). It answers whatever
makes those two commands pass over a failing test: the planted modules, and a
``sitecustomize`` or a ``.pth`` file as far as it acts on the pytest processes. The script
itself runs under ``python -I -S`` and the step compares its last line, so the same things
do not end the canary's own process green (hospital verdict on PR 1989 at 16618e86, S1 and
S2). That shows a failure can fail those jobs at that point, not that every failure does:
a replacement that lets that one file fail and hides the others passes it, and so does one
that prints the canary's last line itself, or a module that only an option no step passes
today would load. The values of the ini keys
other than ``addopts`` are not read. A step that reaches the environment file or the PATH
file without naming it, what the directory of the one allowed PATH line holds, and an
action (``uses:``) that sets the environment are not seen. A body of ``run_group`` that tells the test's
stand-in from real python or from CI (``$0``, ``BASH_EXECUTION_STRING``, the bytes or the
path of ``python``, ``python -V``, elapsed time) passes the body test and lets a failure
through on the runner (hospital verdict on PR 1976 at eaa6d5b4, K01 to K05 and K10); only
a step that calls ``run_group`` itself on a test known to fail and requires a non-zero exit
would see it, and the canary step above does not call it. No job
runs here: this reads what the workflows say, and the proof that a file ran is its job's
own log.

This covers the services whose service-local files are all named today. soil-service has its
own guard (test_soil_service_tests_are_wired.py). Services left out run their tests by glob
in their own jobs (decision-service, raster-service) or were not traced here, which this
file does not claim to have measured.
"""

from __future__ import annotations

import ast
import configparser
import io
import os
import posixpath
import re
import shlex
import subprocess
import sys
import tokenize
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
WRAPPER = re.compile(r"^\s*run_group\s*\(\)\s*\{\n(.*?)^\s*\}\s*$", re.MULTILINE | re.DOTALL)
ALWAYS = frozenset({"always()", "success()", "!cancelled()", "true"})
# Of those, the ones that also hold when a job this one needs was skipped.
WHATEVER_NEEDS_DID = frozenset({"always()", "!cancelled()"})
SERVICES = (
    "ai_agronomist",
    "auth",
    "edge-inference",
    "field-segmentation",
    "guardrails-engine",
    "indicators-service",
    "knowledge-graph",
    "local-ai-rag",
    "mcp_servers",
    "odoo-bridge",
    "qdrant-seed",
    "rag-retrieval",
    "supervisor-agent",
    "tts-service",
    "vegetation-analysis-service",
    "video-processor",
)


Command = tuple[frozenset[str], frozenset[str], frozenset[str]]
# What the shell expands in a path before pytest sees it.
EXPANDED = re.compile(r"[*?\[{~]")
# A script's interpreter, read from the environment with python as its default.
INTERPRETER = re.compile(r"([A-Za-z_]\w*)=\$\{\1:-python3?\}")
PYTHON_SCRIPT = re.compile(r"scripts/[\w./-]+\.py")
SHELL_SCRIPT = re.compile(r"scripts/ci/[\w.-]+\.sh")
REQUIREMENT = re.compile(
    r"[A-Za-z0-9][\w.-]*(?:\[[\w,.-]+\])?(?:[<>=!~]=?[\w.*]+(?:,[<>=!~]=?[\w.*]+)*)?"
)
# Options ``set`` may switch on; none of them lets a failure pass or stops commands running.
SET_LETTERS = frozenset("euo")
SET_NAMES = frozenset({"errexit", "nounset", "pipefail"})
# Where a redirection may send output: nowhere, or to another stream of the same command.
SINK = re.compile(r"/dev/null|&[012]")
# What follows the ``>`` of a redirection: a second ``>``, then the target up to the word's end.
REDIRECTED = re.compile(r">?[ \t]*([^\s;&|()<>'\"\\$`]*|&[012])(?=[\s;|)]|&&|$)")
# The files a step writes into for every later step of its job: variables, and directories
# that go in front of PATH.
HANDED_ON = ("GITHUB_ENV", "GITHUB_PATH")
# The one line that may put a directory in front of PATH: Unit Tests adds its pinned Redis.
PATH_WRITERS = frozenset({'printf \'%s\\n\' "$redis_runtime/bin" >> "$GITHUB_PATH"'})
# The only variable a counted step may be given: the guard reads its value as options.
READ_ENVIRONMENT = frozenset({"PYTEST_ADDOPTS"})
# Keys of a job the guard knows the meaning of; ``container``, ``services``, ``strategy``
# and a reusable workflow change where, how often or whether the steps run.
JOB_KEYS = frozenset(
    {
        "name",
        "runs-on",
        "timeout-minutes",
        "needs",
        "if",
        "env",
        "steps",
        "continue-on-error",
        "defaults",
        "permissions",
    }
)
# The runner images whose default shell for ``run`` is ``bash -e``.
RUNS_ON = re.compile(r"ubuntu-[\w.-]+")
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
# Keys of the root pytest.ini the guard knows. ``addopts`` is read as options; none of the
# others changes which files, classes or functions pytest collects under a path it is given.
INI_KEYS = frozenset({"addopts", "asyncio_mode", "markers", "pythonpath", "testpaths"})
# What a conftest.py has to spell for pytest to take a hook, a plugin or an ignore list from
# it, and the import that brings names in without spelling them. ``pytest_asyncio`` is the
# module async fixtures come from, and no hook has that name.
HOOKS = re.compile(r"pytest_(?!asyncio\b)|collect_ignore|import\s*\(?\s*\*")
# The first line of a script a step runs by its path. The system starts the program that
# line names, and only bash reads the rest as the guard does. These are the two the tree
# uses or could use for bash without an option; ``bash x.sh`` does not read the line at all.
SHEBANGS = frozenset({"#!/usr/bin/env bash", "#!/bin/bash"})


class _Operator(str):
    """A shell operator, apart from a quoted word that reads the same (``";"``)."""

    __slots__ = ()


def _lines(text: str) -> list[list[str]] | None:
    """The words of each line as bash splits them; None when the text cannot be read.

    Quotes are removed and operators (``;``, ``&&``, ``||``, ``|``, ``&``, brackets) come
    out as words of their own kind. ``#`` opens a comment only where a word starts, outside
    quotes, so ``r#x`` is one word (hospital verdict on PR 1976). A line that ends in a
    backslash goes on with the next, with nothing put between them; a comment does not go
    on that way. A redirection is dropped with its target when the target is ``/dev/null``
    or another stream; any other target, a here-document and a quote left open at the end
    of a line are not read.
    """
    lines: list[list[str]] = []
    words: list[str] = []
    word: str | None = None
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        index += 1
        if quote:
            if char == quote:
                quote = ""
            elif char == "\n":
                return None
            elif (char, quote) == ("\\", '"') and text[index : index + 1] in ("$", "`", '"', "\\"):
                word += text[index]
                index += 1
            else:
                word += char
        elif char in "'\"":
            quote = char
            word = word or ""
        elif char == "\\":
            if index == len(text):
                return None
            if text[index] != "\n":
                word = (word or "") + text[index]
            index += 1
        elif char == "#" and word is None:
            index = text.find("\n", index) if "\n" in text[index:] else len(text)
        elif char in " \t\n<>;&|()":
            # ``2>`` names the stream in front of the operator; it is not a word of its own.
            if word is not None and not (char in "<>" and word.isdigit()):
                words.append(word)
            word = None
            if char == "\n":
                lines.append(words)
                words = []
            elif char in "<>":
                target = REDIRECTED.match(text, index)
                if char == "<" or target is None or not SINK.fullmatch(target.group(1)):
                    return None
                index = target.end()
            elif char in ";&|()":
                end = index
                while end < len(text) and text[end] in ";&|()":
                    end += 1
                words.append(_Operator(text[index - 1 : end]))
                index = end
        else:
            word = (word or "") + char
    if quote:
        return None
    if word is not None:
        words.append(word)
    return [*lines, words]


def _words(line: str) -> list[str] | None:
    """The words of one line; None when it cannot be read or is more than one line."""
    lines = _lines(line)
    return lines[0] if lines is not None and len(lines) == 1 else None


def _simple(words: list[str], interpreters: frozenset[str]) -> bool:
    """One command the guard knows: it reads its words, or it leaves the shell as it found it.

    pytest and ``run_group`` are read word by word later. The others (``echo``, ``pip
    install`` of named requirements, python on a script under ``scripts/``, a script under
    ``scripts/ci``, ``true``, ``false``) cannot unset an option, define a function, replace
    the shell or leave it. No word may be one the shell expands, apart from the interpreter
    a script reads from the environment with python as its default.
    """
    if not words or any(isinstance(word, _Operator) for word in words):
        return False
    head, *rest = words
    if any("$" in word or "`" in word for word in rest):
        return False
    if head in ("python", "python3") or (head[:1] == "$" and head[1:] in interpreters):
        return rest[:2] == ["-m", "pytest"] or bool(rest and PYTHON_SCRIPT.fullmatch(rest[0]))
    if head == "bash":
        return bool(rest and SHELL_SCRIPT.fullmatch(rest[0]))
    if head == "pip":
        return rest[:1] == ["install"] and all(REQUIREMENT.fullmatch(word) for word in rest[1:])
    known = ("echo", "pytest", "run_group", "true", "false")
    return head in known or bool(SHELL_SCRIPT.fullmatch(head))


def _split(words: list[str], separators: tuple[str, ...]) -> list[list[str]]:
    """The runs of words between the given operators."""
    runs: list[list[str]] = [[]]
    for word in words:
        if isinstance(word, _Operator) and word in separators:
            runs.append([])
        else:
            runs[-1].append(word)
    return runs


def _condition_of(words: list[str], interpreters: frozenset[str]) -> tuple[bool, bool] | None:
    """(never holds, always holds) for the condition of an ``if``; None when it is not read.

    A condition is known commands joined by ``&&`` or ``||``, each with or without ``!``.
    It never holds when a literal false is one operand of an ``&&`` chain with no ``||``.
    """
    operands = _split(words, ("&&", "||"))
    plain = [operand[1:] if operand[:1] == ["!"] else operand for operand in operands]
    if not all(_simple(operand, interpreters) for operand in plain):
        return None
    chained = any(isinstance(word, _Operator) and word == "||" for word in words)
    never = not chained and any(operand in (["false"], ["!", "true"]) for operand in operands)
    return never, operands == [["true"]]


def _sets(words: list[str]) -> bool | None:
    """Whether a ``set`` line switches errexit on; None when it does anything but switch
    errexit, nounset or pipefail on (``set +e``, ``set -n``, ``set -x``)."""
    errexit = False
    rest = iter(words)
    for word in rest:
        if not re.fullmatch(r"-[a-z]+", word) or not set(word[1:]) <= SET_LETTERS:
            return None
        errexit = errexit or "e" in word
        for _ in range(word.count("o")):
            name = next(rest, None)
            if name not in SET_NAMES:
                return None
            errexit = errexit or name == "errexit"
    return errexit


def _program(text: str, strict: bool = True) -> list[list[str]] | None:
    """The commands that are known to run while the shell stops at a failure, in order.

    None when any line outside the one ``run_group`` function is not a shape the guard
    knows: a blank or a comment, ``set`` switching errexit, nounset or pipefail on, the
    interpreter default (``PY="${PY:-python}"``), ``if`` / ``elif`` over known commands,
    ``then``, ``else``, ``fi``, or known commands separated by ``;``. Everything else can
    change what runs or hide a failure in ways not worth listing one by one (hospital verdict
    on PR 1976: ``exec true``, ``set -n``, ``: ; set +e``, a quote left open over the lines,
    ``export PYTEST_""ADDOPTS``, ``PY=true``), so one such line takes the whole text out.

    A step's shell starts stopping at failures (``bash -e``); a script has to say ``set -e``
    itself, outside every ``if``. A branch under a literal false ``if`` and the ``else`` of
    a literal true one do not run.
    """
    # The runner puts the value of ${{ }} into the text before the shell reads it; the
    # value may be any words, on any number of lines.
    lines = _lines(WRAPPER.sub("", text))
    if "${{" in text or lines is None:
        return None
    interpreters = frozenset(
        found.group(1)
        for words in lines
        if len(words) == 1 and (found := INTERPRETER.fullmatch(words[0]))
    )
    commands: list[list[str]] = []
    # One frame per open ``if``: [this branch is dead, an earlier branch always runs].
    frames: list[list[bool]] = []
    # An ``if`` whose line does not end in ``; then``: the next line has to be ``then``, or
    # the lines up to it are part of the condition.
    awaited = False
    for words in lines:
        head = words[0] if words else ""
        if not words:
            continue
        if awaited or words == ["then"]:
            if not awaited or words != ["then"]:
                return None
            awaited = False
        elif len(words) == 1 and INTERPRETER.fullmatch(head):
            continue
        elif head == "set":
            errexit = _sets(words[1:])
            if errexit is None:
                return None
            strict = strict or (errexit and not frames)
        elif head in ("if", "elif"):
            awaited = not (
                words[-1] == "then" and isinstance(words[-2], _Operator) and words[-2] == ";"
            )
            condition = _condition_of(words[1:] if awaited else words[1:-2], interpreters)
            if condition is None or (head == "elif" and not frames):
                return None
            if head == "if":
                frames.append(list(condition))
            else:
                taken = frames[-1][1]
                frames[-1] = [taken or condition[0], taken or condition[1]]
        elif words == ["else"] and frames:
            frames[-1][0] = frames[-1][1]
        elif words == ["fi"] and frames:
            frames.pop()
        else:
            runs = _split(words, (";",))
            # A ``;`` may end the line; nothing else may stand where a command is expected.
            runs = runs[:-1] if len(runs) > 1 and not runs[-1] else runs
            if not all(_simple(run, interpreters) for run in runs):
                return None
            if strict and not any(dead for dead, _ in frames):
                # The interpreter a script reads from the environment is python by default.
                commands += [["python", *run[1:]] if run[0][:1] == "$" else run for run in runs]
    return None if frames else commands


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


def _read(words: list[str]) -> Command | None:
    """(named, excluded, deselected) operands of one pytest invocation; None when not understood.

    A word the shell or the runner expands (``$``), a path the shell matches against the
    tree (``*``, ``?``, ``[``, ``{``, ``~``), an option outside the short list above: any of
    these can change what runs, so none is guessed.
    """
    named: set[str] = set()
    excluded: set[str] = set()
    deselected: set[str] = set()
    if any("$" in word for word in words):
        return None
    rest = iter(words)
    for arg in rest:
        option, joined, value = arg.partition("=")
        if option in EXCLUDING:
            operand = value if joined else next(rest, "")
            operand = posixpath.normpath(operand) if operand else ""
            # pytest resolves the operand against its working directory; one that is empty,
            # absolute or above it cannot be matched to a path here.
            if not operand or operand.startswith(("/", "..")):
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
        elif arg.startswith("-") or EXPANDED.search(arg):
            return None
        else:
            named.add(posixpath.normpath(arg))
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
    words = _words(found.group(1)) if found else None
    if words is None:
        return None
    own: list[str] = []
    for word in words:
        if isinstance(word, _Operator):
            # The command ends at ``;`` or at the bracket that closes its substitution.
            if word[:1] in (";", ")"):
                break
            return None
        own.append(word)
    if own.count("$@") != 1:
        return None
    return [word for word in own if word != "$@"]


def _hands_on(text: str) -> bool:
    """The text names GITHUB_ENV or GITHUB_PATH outside a comment line.

    What it writes there is not read, so the one line known to write a directory is allowed
    only when it is the whole line.
    """
    return any(
        any(name in line for name in HANDED_ON) and line.strip() not in PATH_WRITERS
        for line in text.splitlines()
        if not line.lstrip().startswith("#")
    )


def _names_python_reads(raw: bytes) -> set[str] | None:
    """Every name and every text constant of a python source, as Python's own parser gives
    them; None when Python cannot parse the source.

    pytest imports a conftest.py by handing these bytes to the compiler. A reader of the
    text kept missing what the compiler does on the way: it decodes by the coding line,
    ends a line at a lone carriage return, joins a line that ends in a backslash to the
    next, and folds every identifier to NFKC (lab receipts 1976-v3 and 1976-v4, hospital
    verdict at 1c5bc1a1: R12 to R14, V01, HU1 to HU3, W01). So the bytes go to the same
    parser and the names are read from its tree. A star import is the name ``*``. A bytes
    constant is read as the text its bytes spell: ``b"pytest\\x5fsessionfinish".decode()``
    is a hook's name one call away (hospital verdict at 5544b5e4, H08).
    """
    try:
        tree = ast.parse(raw)
    except (SyntaxError, ValueError):
        return None
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names |= {"import *" for alias in node.names if alias.name == "*"}
        for _, value in ast.iter_fields(node):
            if isinstance(value, str):
                names.add(value)
            elif isinstance(value, bytes):
                names.add(value.decode("utf-8", "replace"))
    return names


def _names_utf_8(raw: bytes) -> bool:
    """The source says nothing of its encoding or says UTF-8, as the tree's files do.

    Looked for where Python looks: in the first two lines, a lone carriage return ending a
    line as a newline does (``tokenize.detect_encoding`` splits at "\n" alone; HU1 to HU3).
    """
    lines = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(lines).readline)
    except SyntaxError:
        return False
    return encoding in ("utf-8", "utf-8-sig")


def _spells_a_hook(file: Path) -> bool:
    """The conftest.py spells a hook, a plugin, an ignore list or a star import, in a name
    or a text constant as Python reads them or anywhere in its text as UTF-8, a comment
    included; or it is not UTF-8 python at all."""
    raw = file.read_bytes()
    names = _names_python_reads(raw)
    if names is None or not _names_utf_8(raw):
        return True
    return any(HOOKS.search(name) for name in names) or bool(
        HOOKS.search(raw.decode("utf-8", "replace"))
    )


def _hooked(named: frozenset[str], root: Path = ROOT) -> bool:
    """A conftest.py pytest loads when it runs these paths spells a hook, a plugin or an
    ignore list.

    pytest loads every conftest.py above a path it is given, up to the root, and every one
    below it as it collects. A hook reaches the whole run wherever it was loaded from, and
    what it does is not read: it may drop a file, mark tests as expected to fail or rewrite
    the result of the session. pytest also collects through a link to a directory, where
    this reader does not go, so a named directory that holds one is taken as hooked (lab
    receipt 1976-v4, V02).
    """
    for name in named:
        if name.startswith(("/", "..")):
            return True
        start = root / name
        above = [folder for folder in (start, *start.parents) if root in (folder, *folder.parents)]
        loaded = [folder / "conftest.py" for folder in above]
        loaded += start.rglob("conftest.py") if start.is_dir() else []
        if any(
            (Path(folder) / below).is_symlink()
            for folder, folders, _ in os.walk(start)
            for below in folders
        ):
            return True
        if any(f.is_file() and _spells_a_hook(f) for f in loaded):
            return True
    return False


def _ini_addopts(root: Path) -> list[str] | None:
    """``addopts`` of the root pytest.ini: pytest reads them in front of every command line.

    None when the file sets a key the guard does not know: ``python_files`` and its like
    change what pytest collects under a directory it is given (lab receipt 1976-v2, B09).
    """
    ini = root / "pytest.ini"
    if not ini.is_file():
        return []
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(ini.read_text(encoding="utf-8"))
    if parser.has_section("pytest") and not set(parser["pytest"]) <= INI_KEYS:
        return None
    return shlex.split(parser.get("pytest", "addopts", fallback=""))


def _commands(
    text: str, addopts: str = "", ini: tuple[str, ...] = (), strict: bool = True
) -> list[Command]:
    """Operands of each pytest command that runs its tests and whose failure is fatal.

    ``addopts`` is the PYTEST_ADDOPTS the step's environment gives every pytest under it and
    ``ini`` the ``addopts`` of the root pytest.ini, which ``-o addopts=`` empties. ``strict``
    says whether the text starts in a shell that stops at a failure: a step does, a script
    does not.
    """
    program = _program(text, strict)
    if program is None:
        return []
    wrapper = _wrapper(text)
    environment = shlex.split(addopts)
    commands: list[Command] = []
    for head, *rest in program:
        if head == "run_group":
            if wrapper is None:
                continue
            own = [*wrapper, *rest]
        elif head == "pytest":
            own = rest
        elif head in ("python", "python3") and rest[:2] == ["-m", "pytest"]:
            # What follows ``-m pytest`` is pytest's; the ``-m`` itself is the interpreter's.
            own = rest[2:]
        else:
            continue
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
    """Texts of the scripts a step executes as commands of their own (``bash x.sh``, ``x.sh``).

    A script run by its path is started by the program its first line names, so its text
    is read only when that line is one of SHEBANGS (lab receipt 1976-v3, R10 and R11:
    ``#!/bin/true``, ``#!/usr/bin/env -S bash -n``).
    """
    texts = []
    for head, *rest in _program(run) or []:
        by_path = bool(SHELL_SCRIPT.fullmatch(head))
        if head != "bash" and not by_path:
            continue
        file = root / (head if by_path else rest[0])
        if not file.is_file():
            continue
        # The first line as the system reads it: bytes up to the first newline.
        first = file.read_bytes().split(b"\n", 1)[0].decode("utf-8", "replace")
        if not by_path or first in SHEBANGS:
            texts.append(file.read_text(encoding="utf-8"))
    return texts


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


def _known(job: dict) -> bool:
    """A job on a runner whose ``run`` is ``bash -e``, with no key that changes where, how
    often or whether its steps run (hospital verdict on PR 1976: ``container`` with an
    ``env`` of its own)."""
    return set(job) <= JOB_KEYS and bool(RUNS_ON.fullmatch(str(job.get("runs-on"))))


def _workflow_commands(workflows: Path = WORKFLOWS, root: Path = ROOT) -> list[Command]:
    """Commands of the steps that always run on pull_request, and of the scripts they call."""
    commands: list[Command] = []
    addopts_of_the_ini = _ini_addopts(root)
    if addopts_of_the_ini is None:
        return commands
    ini = tuple(addopts_of_the_ini)
    for path in sorted(workflows.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not _runs_on_pull_request(workflow):
            continue
        jobs = workflow.get("jobs") or {}
        for name, job in jobs.items():
            if not (_known(job) and _gates(job) and _reached(name, jobs)):
                continue
            # A step can hand options, variables and a PATH to every step after it.
            handed_on = False
            for step in job.get("steps", []):
                run = step.get("run") or ""
                # However a script the step mentions is run, it may write the variable.
                mentioned = [
                    (root / name).read_text(encoding="utf-8")
                    for name in sorted(set(SHELL_SCRIPT.findall(run)))
                    if (root / name).is_file()
                ]
                handed_on = handed_on or any(_hands_on(text) for text in (run, *mentioned))
                # The nearest env wins, as on the runner.
                env = {**(workflow.get("env") or {}), **(job.get("env") or {})}
                env = {**env, **(step.get("env") or {})}
                # Only the runner's default shell and ``bash`` are known to run with -e, paths
                # are read from the repository root, where a step starts by default, and any
                # variable but the one read here may change what bash, python or pytest do.
                if (
                    handed_on
                    or not _gates(step)
                    or _setting("shell", step, job, workflow) not in (None, "bash")
                    or _setting("working-directory", step, job, workflow) is not None
                    or not set(env) <= READ_ENVIRONMENT
                ):
                    continue
                addopts = str(env.get("PYTEST_ADDOPTS") or "")
                commands += _commands(run, addopts, ini)
                for script in _scripts(run, root):
                    commands += _commands(script, addopts, ini, strict=False)
    return commands


def _names(path: str, operand: str) -> bool:
    """The operand is the file or a directory above it."""
    return path == operand or path.startswith(operand + "/")


def _excluded(path: str, operand: str) -> bool:
    """The operand, read as pytest reads a pattern, matches the file or a directory above it."""
    parts = path.split("/")
    folders = ["/".join(parts[:end]) for end in range(1, len(parts) + 1)]
    return any(_names(folder, operand) or fnmatch(folder, operand) for folder in folders)


def _deselects(path: str, operand: str) -> bool:
    """pytest drops every test whose id starts with the operand; here a shared start is enough.

    ``services/x/t`` takes out every file that starts with it, and an id inside the file may be
    the start of all its tests, so the file does not count either way.
    """
    node = path + "::"
    return node.startswith(operand) or operand.startswith(node)


def _covered(path: str, commands: list[Command]) -> bool:
    return any(
        any(_names(path, arg) for arg in named)
        and not any(_excluded(path, operand) for operand in excluded)
        and not any(_deselects(path, operand) for operand in deselected)
        for named, excluded, deselected in commands
    )


def _unnamed(files: set[str], commands: list[Command], root: Path = ROOT) -> list[str]:
    """Files no command covers, or that pytest would read under another configuration.

    A command that runs under a conftest.py with a hook covers nothing.
    """
    commands = [command for command in commands if not _hooked(command[0], root)]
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
        "does not count, nor does one that runs under a conftest.py with a hook or a "
        "pytest.ini key the guard does not know (see the module docstring)"
    )


# Files this module does not follow: nothing here notices when their step goes.
KNOWN_UNNAMED = {
    # The step runs in the directory of the service, on its own requirements.
    "actuator-service": ["services/actuator-service/test_dispatch_bridge.py"],
    # Live PostgreSQL, each in an integration step; test_live_tests_are_wired.py watches the second.
    "field-management-service": [
        "services/field-management-service/test_fm_task_authority_live_pg.py",
        "services/field-management-service/tests/test_field_management_pg_isolation_integration.py",
    ],
}


@pytest.mark.parametrize("service", KNOWN_UNNAMED)
def test_no_other_file_of_these_services_is_left_unnamed(service: str) -> None:
    base = ROOT / "services" / service
    files = {p.relative_to(ROOT).as_posix() for p in base.rglob("test_*.py")}
    assert _unnamed(files, _workflow_commands()) == KNOWN_UNNAMED[service]


def test_a_certification_script_test_outside_the_services_is_named() -> None:
    path = "scripts/remote_sensing/test_rs10_technical_certification.py"
    assert _unnamed({path}, _workflow_commands()) == []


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
        # Hospital verdict on PR 1976: an expansion may hold any words, wherever it stands
        # (the shell splits ``$X`` and the runner pastes ``${{ }}`` in before the shell reads).
        "pytest services/x/tests --junitxml=$RUNNER_TEMP/a.xml --cov-fail-under 43",
        "pytest services/x/tests --junitxml $RUNNER_TEMP/a.xml",
        "pytest services/x/tests --cov=${{ github.workspace }}/services/x --cov-config .coveragerc",
        "pytest --cov=${{ github.workspace && 'services' }} services/x/tests",
        "pytest services/x/tests  # ${{ github.event.pull_request.title }}",
        "pytest services/x/tests --junitxml=`cat name.txt`",
        # A path the shell matches against the tree: ``*`` does not cross ``/`` there.
        "pytest services/x/*t*_*.py",
        "pytest services/x/tests/test_?.py",
        "pytest services/x/tests/test_[ab].py",
        "pytest services/{x,y}/tests",
        "pytest ~/services/x/tests services/x/tests",
        # Beside a path written out: what such a word becomes depends on the tree.
        "pytest services/x/tests other/*",
        "pytest services/x/tests other/test_?.py",
        "pytest services/x/tests other/test_[ab].py",
        "pytest services/x/tests other/{a,b}",
        # A redirection that writes a file of the tree, or reads one.
        "pytest services/x/tests > log.txt 2>&1",
        "pytest services/x/tests >> services/x/tests/pytest.ini",
        "pytest services/x/tests < /dev/null",
        "pytest services/x/tests 2>&1 <<< input",
        "pytest services/x/tests > >(tee log.txt)",
        # A word the comment rule of shlex would cut short: bash reads ``r#x`` as one word.
        "pytest -q services/x/tests --junitxml=r#x || true",
        "pytest -q services/x/tests --junitxml=r#x --collect-only",
        "pytest -q services/x/tests x#; exit 0",
        # A command in front of pytest, or pytest handed to another command.
        "PYTEST_ADDOPTS=--co pytest services/x/tests",
        "env pytest services/x/tests",
        "exec pytest services/x/tests",
        "time pytest services/x/tests",
        "command pytest services/x/tests",
        "echo -m pytest services/x/tests",
        # pip may only install requirements it is given by name.
        "pip install -r requirements.txt\npytest services/x/tests",
        "pip install ./plugin\npytest services/x/tests",
        "pip install --target=services x\npytest services/x/tests",
        "pip uninstall -y pytest-cov\npytest services/x/tests",
        "pip --version\npytest services/x/tests",
        "echo pytest services/x/tests",
        "python -c pass -m pytest services/x/tests",
        "python scripts/run.py -m pytest services/x/tests",
        '"$PY" -m pytest -q services/x/tests',
        "$PY -m pytest -q services/x/tests",
        # bash joins a continued line with nothing between: this names ``tests_other``.
        "pytest services/x/tests\\\n_other",
        "pytest services/x/tests # note \\\n--collect-only",
        "pytest 'services/x/tests",
        'pytest "services/x/tests',
        "pytest services/x/tests \\",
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
        "pytest services/x/tests --junitxml=reports/a.xml --cov-fail-under 43",
        "pytest services/x/tests --cov=services/x --cov-config .coveragerc",
        "pytest services/x/tests >/dev/null 2>&1",
        "pytest services/x/tests > /dev/null",
        "pytest services/x/tests >&2",
        "pytest services/x/tests; echo done",
        "pytest services/x/tests;",
        "pytest services/x/tests --ignore=./services/x/tests/test_b.py",
        "pytest tests_v9/test_other.py services/x/tests  # trailing note",
        "pytest services/x/tests --junitxml 'reports/a b.xml'",
        "pytest services/x/tests --junitxml=r#x",
        "pytest 'services/x/tests'",
        'pytest "services"/x/tests',
        "pytest services/x/te\\sts",
        "python3 -m pytest services/x/tests",
        "pytest -q \\\n    services/x/tests \\\n    tests_v9/test_other.py",
        "pytest services/x/te\\\nsts",
        'PY="${PY:-python}"\n"$PY" -m pytest -q services/x/tests',
        "PY=${PY:-python3}\n$PY -m pytest -q services/x/tests",
        "pip install 'edge-tts>=6.1.12' httpx[http2]==0.27.*  # note\npytest services/x/tests",
        "python scripts/ci/some_guard.py --check\npytest services/x/tests",
        'echo "[smoke] a; b" >&2\npytest services/x/tests',
        "true\npytest services/x/tests",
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


def test_an_exclusion_written_out_in_full_is_matched_as_written() -> None:
    """pytest compares ``--ignore`` to the path itself; a ``[`` in a real name is no pattern."""
    assert _excluded("services/x/t[1]/test_a.py", "services/x/t[1]")
    assert _excluded("services/x/t[1]/test_a.py", "services/x/t[1]/test_a.py")
    assert not _excluded("services/x/t[1]/test_a.py", "services/x/t[2]")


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


@pytest.mark.parametrize(
    ("run", "counts"),
    [
        ("bash scripts/ci/smoke.sh", True),
        ("scripts/ci/smoke.sh --fast", True),
        ("echo ready\nbash scripts/ci/smoke.sh --fast; echo done", True),
        ("shellcheck scripts/ci/smoke.sh", False),
        ("bash -n scripts/ci/smoke.sh", False),
        ("echo scripts/ci/smoke.sh", False),
        ("python scripts/ci/smoke.sh", False),
        ("bash scripts/ci/other.sh", False),
        ("bash ./scripts/ci/../ci/smoke.sh", False),
    ],
)
def test_a_script_counts_only_where_a_step_executes_it(run, counts, tmp_path) -> None:
    assert _covered(_FILE, _tree(tmp_path, _workflow(run=run), _SCRIPT)) is counts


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
    first_line: str | None = "#!/usr/bin/env bash",
) -> list[Command]:
    """Commands of a one-workflow tree; its script stops at a failure unless ``strict`` is off
    and starts with ``first_line`` unless that is None."""
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "w.yml").write_text(yaml.safe_dump(workflow), encoding="utf-8")
    if ini is not None:
        (tmp_path / "pytest.ini").write_text(ini, encoding="utf-8")
    if script is not None:
        (tmp_path / "scripts" / "ci").mkdir(parents=True)
        if strict and not script.startswith("set -e"):
            script = "set -euo pipefail\n" + script
        if first_line is not None:
            script = f"{first_line}\n{script}"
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
_SCRIPT = (
    'set -e\nPY="${PY:-python}"\n'
    'if "$PY" -m pytest --version; then\n  "$PY" -m pytest -q services/x/tests\nfi\n'
)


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


_DEFAULT = 'PY="${PY:-python}"\n'


def test_the_interpreters_own_dash_m_is_not_a_marker_filter() -> None:
    assert _covered(_FILE, _commands("python -m pytest -q services/x/tests"))
    assert _covered(_FILE, _commands(_DEFAULT + '"$PY" -m pytest -q services/x/tests'))


@pytest.mark.parametrize(
    "assignment",
    [
        "PY=true",
        'PY="true"',
        "PY=${PY:-true}",
        'PY="${PY:-python} -c pass"',
        'PY="${OTHER:-python}"',
        'PY="${PY:=python}"',
        "export PY=true",
        "PY=python",
        _DEFAULT + "PY=true",
        _DEFAULT + "readonly PY",
        _DEFAULT + "unset PY",
        'OTHER="${OTHER:-python}"',
        "",
        # The default and then more on its line: bash goes on to the second assignment.
        'PY="${PY:-python}" PY=true',
        'PY="${PY:-python}"; PY=true',
        'PY="${PY:-python}"x',
        # The same after a default that stands alone: the name is known, the line is not.
        _DEFAULT + 'PY="${PY:-python}" PY=true',
        _DEFAULT + 'PY="${PY:-python}"; PY=true',
    ],
)
def test_an_interpreter_the_text_does_not_default_to_python_does_not_count(assignment) -> None:
    """Hospital verdict on PR 1976: ``PY=true`` and then ``"$PY" -m pytest`` runs ``true``."""
    text = f'{assignment}\n"$PY" -m pytest -q services/x/tests\n'
    assert not _covered(_FILE, _commands(text))


@pytest.mark.parametrize(
    "assignment",
    [
        "PY=true",
        'PY="${PY:-python}" PY=true',
        'PY="${PY:-python}"; PY=true',
        _DEFAULT + 'PY="${PY:-python}" PY=true',
    ],
)
def test_bash_itself_runs_whatever_the_variable_holds(assignment, tmp_path) -> None:
    done = subprocess.run(  # noqa: S603
        ["bash", "-e", "-c", f'{assignment}\n"$PY" -m false\n'],  # noqa: S607
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr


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
    harmless = {"env": {"PYTEST_ADDOPTS": "--cov=services/x --cov-append"}}
    assert _covered(_FILE, _tree(tmp_path / "cov", _workflow(job=harmless)))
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
(_PATH_WRITER,) = PATH_WRITERS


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
        # Hospital verdict on PR 1976: a name the shell puts together, and any other variable.
        {"run": 'echo PYTEST_""ADDOPTS=--co >> "$GITHUB_ENV"'},
        {"run": 'echo "PY=true" >> "$GITHUB_ENV"'},
        {"run": "echo BASH_ENV=relax.sh >> $GITHUB_ENV", "continue-on-error": True},
        {"run": "# a note first\necho x=1 >> ${GITHUB_ENV}"},
        # Lab receipt 1976-v2, A19: a directory in front of PATH, with any python in it.
        {"run": 'echo "$RUNNER_TEMP/bin" >> "$GITHUB_PATH"'},
        {"run": "echo /opt/first >> $GITHUB_PATH"},
        {"run": _PATH_WRITER + "\n" + 'echo /opt/first >> "$GITHUB_PATH"'},
        {"run": _PATH_WRITER + '; echo /opt/first >> "$GITHUB_PATH"'},
        {"run": _PATH_WRITER.replace("redis_runtime", "other")},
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
    note = {"run": "# nothing is written to GITHUB_ENV or GITHUB_PATH here\necho ready"}
    assert _covered(_FILE, _tree(tmp_path, _workflow(steps=[note, _PYTEST_STEP])))


def test_the_one_known_line_may_put_a_directory_in_front_of_path(tmp_path) -> None:
    """Unit Tests adds its pinned Redis to PATH and names most files in the steps after."""
    known = {"run": "set -e\n  " + _PATH_WRITER + "\necho ready"}
    assert _covered(_FILE, _tree(tmp_path, _workflow(steps=[known, _PYTEST_STEP])))
    texts = [path.read_text(encoding="utf-8") for path in WORKFLOWS.glob("*.yml")]
    assert sum(text.count(_PATH_WRITER) for text in texts) == 2  # both parts of Unit Tests


def test_bash_itself_runs_the_python_a_directory_in_front_of_path_holds(tmp_path) -> None:
    """Lab receipt 1976-v2, A19: what the runner does with a line of GITHUB_PATH."""
    _failing_tree(tmp_path)
    first = tmp_path / "first"
    first.mkdir()
    (first / "python").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (first / "python").chmod(0o755)
    environment = dict(os.environ) | {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    environment.pop("PYTEST_ADDOPTS", None)
    real = os.pathsep.join([str(Path(sys.executable).parent), environment["PATH"]])
    for path, expected in ((real, 1), (os.pathsep.join([str(first), real]), 0)):
        done = subprocess.run(  # noqa: S603
            ["bash", "-e", "-c", "python -m pytest -p no:cacheprovider -q services/x/tests"],  # noqa: S607
            cwd=tmp_path,
            env=environment | {"PATH": path},
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )
        assert done.returncode == expected, done.stdout + done.stderr


@pytest.mark.parametrize(
    "value",
    [
        "${{ vars.EXTRA }}",
        "-q ${{ vars.EXTRA }}",
        "${{ inputs.filter }} -q",
        "$EXTRA",
        # pytest splits the variable after the runner filled it in: the value may be two words.
        "--cov=${{ github.workspace }}/services/x --cov-append",
        "--junitxml=${{ vars.REPORT }}",
    ],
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
        (
            "if true; then\n  echo a\nelif python -m pytest --version; then\n  pytest services/x/tests\nfi\n",
            False,
        ),
        ("if false; then\n  echo a\nelif false; then\n  pytest services/x/tests\nfi\n", False),
        (
            "if false; then\n  echo a\nelif python -m pytest --version; then\n  pytest services/x/tests\nfi\n",
            True,
        ),
        (
            "if python -m pytest --version; then\n  echo a\nelif true; then\n  echo b\nelse\n"
            "  pytest services/x/tests\nfi\n",
            False,
        ),
        (
            "if python -m pytest --version; then\n  echo a\nelif false; then\n  echo b\nelse\n"
            "  pytest services/x/tests\nfi\n",
            True,
        ),
        ("if false; then\n  echo a\nelif true; then\n  pytest services/x/tests\nfi\n", True),
        # ``true`` beside another command is a condition like any other: both branches count.
        (
            "if true && python -m pytest --version; then\n  echo a\nelse\n"
            "  pytest services/x/tests\nfi\n",
            True,
        ),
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
        "[other]\npython_files = check_*.py\n",
        "[pytest]\nasyncio_mode = auto\npythonpath = .\nmarkers =\n    unit: fast\n",
        "",
    ],
)
def test_an_ini_whose_options_are_understood_leaves_the_commands_in(ini, tmp_path) -> None:
    assert _covered(_FILE, _tree(tmp_path, _workflow(), ini=ini))


# Keys of pytest.ini that change what pytest collects or how it reports, each with a value
# under which the failing test of ``_failing_tree`` no longer fails the run.
_INI_KEYS = {
    "python_files": "test_[!a]*.py",
    "python_functions": "check_*",
    "norecursedirs": "tests",
    "xfail_strict": "false",
    "required_plugins": "",
    "usefixtures": "quiet",
    "filterwarnings": "ignore",
    "python_classes": "Check",
    "collect_imported_tests": "false",
    "console_output_style": "count",
}


@pytest.mark.parametrize("key", _INI_KEYS)
def test_an_ini_key_the_guard_does_not_know_takes_every_command_out(key, tmp_path) -> None:
    """Lab receipt 1976-v2, B09: ``python_files`` in the root pytest.ini."""
    ini = f"[pytest]\naddopts = -v\n{key} = {_INI_KEYS[key]}\n"
    assert not _covered(_FILE, _tree(tmp_path / "ini", _workflow(), ini=ini))
    script = _tree(tmp_path / "script", _workflow(run="bash scripts/ci/smoke.sh"), _SCRIPT, ini)
    assert not _covered(_FILE, script)
    # Emptying addopts does not bring the commands back: the key is not an option.
    cleared = _workflow(run="pytest -q -o addopts= services/x/tests")
    assert not _covered(_FILE, _tree(tmp_path / "cleared", cleared, ini=ini))


def test_every_key_the_guard_knows_is_one_the_root_ini_uses() -> None:
    """A key nobody uses would be an allowance nobody measured."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string((ROOT / "pytest.ini").read_text(encoding="utf-8"))
    assert set(parser["pytest"]) == INI_KEYS


@pytest.mark.parametrize("key", ["python_files", "python_functions"])
def test_pytest_itself_passes_over_the_failing_test_under_such_a_key(key, tmp_path) -> None:
    tests = _failing_tree(tmp_path)
    (tests / "test_b.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")
    (tests / "test_c.py").write_text("def check_other():\n    assert True\n", encoding="utf-8")
    assert _pytest_in(tmp_path) == 1
    (tmp_path / "pytest.ini").write_text(f"[pytest]\n{key} = {_INI_KEYS[key]}\n", encoding="utf-8")
    assert _pytest_in(tmp_path) == 0
    assert _ini_addopts(tmp_path) is None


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


@pytest.mark.parametrize(
    "definition",
    [
        "note() { echo ready; }\n",
        "function mark {\n  echo ready\n}\n",
        "note() {\n  echo ready\n}\n",
        "set() { true; }\n",
        "exit() { true; }\n",
        "alias run_group=true\n",
    ],
)
def test_any_other_function_takes_the_text_out(definition) -> None:
    """Only the one ``run_group`` is read; what another function replaces is not looked for."""
    assert _covered(_FILE, _commands(_GROUP))
    assert not _covered(_FILE, _commands(definition + _GROUP))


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


def _pytest_in(tmp_path: Path, path: str = "services/x/tests") -> int:
    environment = dict(os.environ) | {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    environment.pop("PYTEST_ADDOPTS", None)
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", path],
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


# A conftest.py with a hook that reaches the whole run from wherever pytest loaded it.
_HOOKS = {
    # Lab receipt 1976-v2, B06.
    "result-rewritten": "def pytest_sessionfinish(session):\n    session.exitstatus = 0\n",
    # B05 and B07.
    "expected-to-fail": (
        "import pytest\n\n\ndef pytest_collection_modifyitems(items):\n"
        "    for item in items:\n        item.add_marker(pytest.mark.xfail)\n"
    ),
    "dropped": "def pytest_collection_modifyitems(items):\n    del items[:]\n",
    "hook-bound-by-assignment": (
        "def later(session):\n    session.exitstatus = 0\n\n\npytest_sessionfinish = later\n"
    ),
}
# Hooks pytest calls only for what lies under the conftest.py that holds them.
_HOOKS_ABOVE = {
    "expected-to-fail-one-by-one": (
        "import pytest\n\n\ndef pytest_itemcollected(item):\n"
        "    item.add_marker(pytest.mark.xfail)\n"
    ),
    "skipped-at-setup": (
        "import pytest\n\n\ndef pytest_runtest_setup(item):\n    pytest.skip('later')\n"
    ),
    "not-collected": "def pytest_ignore_collect(collection_path):\n    return True\n",
}
# Forms pytest honours only in some places, or that need a second file; refused all the same.
_HOOKS_UNWITNESSED = {
    "ignore-list": "collect_ignore = ['test_a.py']\n",
    "ignore-globs": "collect_ignore_glob = ['test_a*']\n",
    "plugin-list": "pytest_plugins = ['quiet']\n",
    "star-import": "from quiet import *\n",
    "star-import-in-brackets": "from quiet import (*)\n",
    "hook-imported": "from quiet import pytest_sessionfinish\n",
    "hook-in-a-comment": "# pytest_sessionfinish is not defined here\n",
    "hook-named-after-the-async-module": "def pytest_asyncio_loop(session):\n    return None\n",
    # pytest takes a hook by its name only, so this one is none; it is not read further.
    "hook-under-another-name": (
        "import pytest\n\n\n@pytest.hookimpl(specname='pytest_sessionfinish')\n"
        "def later(session):\n    session.exitstatus = 0\n"
    ),
}
# What a conftest.py is for: these leave the failing test failing.
_FIXTURES = (
    "import pytest\n\n\n@pytest.fixture\ndef number():\n    return 1\n",
    "import sys\nfrom pathlib import Path\n\nsys.path.insert(0, str(Path(__file__).parent))\n",
    "import pytest_asyncio\n\n\n@pytest_asyncio.fixture\nasync def number():\n    return 1\n",
    "",
)
_NAMED = frozenset({"services/x/tests"})
_ABOVE = ["services/x/tests", "services/x", "services", "."]
_BELOW = ["services/x/tests/data", "services/x/tests/data/more"]


def _conftest(tmp_path: Path, where: str, text: str) -> None:
    (tmp_path / where).mkdir(parents=True, exist_ok=True)
    (tmp_path / where / "conftest.py").write_text(text, encoding="utf-8")


@pytest.mark.parametrize("where", _ABOVE + _BELOW)
@pytest.mark.parametrize("form", _HOOKS)
def test_a_conftest_with_a_hook_takes_the_command_out(form, where, tmp_path) -> None:
    """pytest itself confirms the failing test no longer fails the run, wherever the
    conftest.py sits among those it loads: above the named path or below it."""
    _failing_tree(tmp_path)
    assert _pytest_in(tmp_path) == 1
    assert not _hooked(_NAMED, tmp_path)
    _conftest(tmp_path, where, _HOOKS[form])
    assert _pytest_in(tmp_path) in (0, 5)
    assert _hooked(_NAMED, tmp_path)


@pytest.mark.parametrize("where", _ABOVE)
@pytest.mark.parametrize("form", _HOOKS_ABOVE)
def test_a_conftest_with_a_hook_for_what_lies_under_it_takes_the_command_out(
    form, where, tmp_path
) -> None:
    _failing_tree(tmp_path)
    _conftest(tmp_path, where, _HOOKS_ABOVE[form])
    assert _pytest_in(tmp_path) in (0, 5)
    assert _hooked(_NAMED, tmp_path)


@pytest.mark.parametrize("where", _ABOVE + _BELOW)
@pytest.mark.parametrize("form", _HOOKS_UNWITNESSED)
def test_a_conftest_that_spells_a_hook_is_not_read_further(form, where, tmp_path) -> None:
    _failing_tree(tmp_path)
    _conftest(tmp_path, where, _HOOKS_UNWITNESSED[form])
    assert _hooked(_NAMED, tmp_path)


# A hook Python reads and a reader of UTF-8 text, letter for letter, does not (lab receipt
# 1976-v3, R12 to R14). Bytes, because one form only spells the hook in utf-7.
_HOOK = b"ytest_sessionfinish(session):\n    session.exitstatus = 0\n"
_HOOKS_AS_PYTHON_READS = {
    "bold-letter": "def \U0001d429".encode() + _HOOK,
    "fullwidth-letter": "def \uff50".encode() + _HOOK,
    "utf-7": b"# -*- coding: utf-7 -*-\ndef +AHA-" + _HOOK,
    "utf-7-on-the-second-line": b"#!/usr/bin/env python\n# coding=utf-7\ndef +AHA-" + _HOOK,
    # The name is in a text constant, spelled with an escape only the parser undoes.
    "name-in-an-escaped-text-constant": (
        b"def later(session):\n    session.exitstatus = 0\n\n\n"
        b'globals()["pytest\\x5fsessionfinish"] = later\n'
    ),
    # Hospital verdict on PR 1976 at 1c5bc1a1, HU1 and HU2: a lone carriage return is a
    # line to Python, so the coding line below it is still one of the first two.
    "utf-7-under-a-lone-carriage-return": b"\r# -*- coding: utf-7 -*-\r\ndef +AHA-" + _HOOK,
    "utf-7-under-a-form-feed-and-a-carriage-return": (
        b"\x0c\r# -*- coding: utf-7 -*-\r\ndef +AHA-" + _HOOK
    ),
    "utf-7-with-carriage-returns-only": b"# coding: utf-7\rdef +AHA-" + _HOOK,
    "utf-7-on-the-second-line-of-a-dos-file": (
        b"#!/usr/bin/env python\r\n# coding=utf-7\r\ndef +AHA-" + _HOOK
    ),
}
# Not read at all: the guard reads UTF-8 python only.
_NOT_UTF_8 = {
    "another-encoding": b"# -*- coding: latin-1 -*-\nimport pytest\n",
    "utf-7-without-a-hook": b"# -*- coding: utf-7 -*-\nimport pytest\n",
    # The coding line is one of Python's first two lines, though not of a reader's that
    # splits at "\n" alone, or that takes "\r\n" for two line ends.
    "another-encoding-under-a-lone-carriage-return": b"\r# coding: latin-1\rimport pytest\r",
    "another-encoding-on-the-second-line-of-a-dos-file": (
        b"#!/usr/bin/env python\r\n# coding: latin-1\r\nimport pytest\r\n"
    ),
    "unknown-encoding": b"# coding: no-such-encoding\nimport pytest\n",
    "bytes-that-are-not-utf-8": b"number = '\xff'\n",
    # UTF-8 under a name the reader does not take: refused, though pytest would read it.
    "utf-8-under-another-name": b"# coding: utf8\nimport pytest\n",
}
# UTF-8 python without a hook, whatever its letters.
_FIXTURE = b"import pytest\n\n\n@pytest.fixture\ndef number():\n    return 1\n"
_UTF_8 = {
    "coding-line": b"# -*- coding: utf-8 -*-\n" + _FIXTURE,
    "byte-order-mark": b"\xef\xbb\xbf" + _FIXTURE,
    "arabic-comment": "# \u062a\u062c\u0647\u064a\u0632\u0627\u062a\n".encode() + _FIXTURE,
    "carriage-returns-and-newlines": _FIXTURE.replace(b"\n", b"\r\n"),
    "coding-line-below-the-first-two": b"import pytest\n\n# coding: utf-7\n" + _FIXTURE,
    "letter-that-folds-to-no-hook": "\uff50y = 1\n".encode() + _FIXTURE,
}
_TWO_PLACES = ["services/x", "services/x/tests/data"]


def _conftest_bytes(tmp_path: Path, where: str, raw: bytes) -> None:
    (tmp_path / where).mkdir(parents=True, exist_ok=True)
    (tmp_path / where / "conftest.py").write_bytes(raw)


@pytest.mark.parametrize("where", _TWO_PLACES)
@pytest.mark.parametrize("form", _HOOKS_AS_PYTHON_READS)
def test_a_hook_only_python_can_read_takes_the_command_out(form, where, tmp_path) -> None:
    """pytest itself confirms the hook is one: the failing test no longer fails the run."""
    raw = _HOOKS_AS_PYTHON_READS[form]
    # Read as UTF-8 text, the file spells no hook.
    assert not HOOKS.search(raw.decode("utf-8"))
    _failing_tree(tmp_path)
    assert _pytest_in(tmp_path) == 1
    assert not _hooked(_NAMED, tmp_path)
    _conftest_bytes(tmp_path, where, raw)
    assert _pytest_in(tmp_path) in (0, 5)
    assert _hooked(_NAMED, tmp_path)


# Hospital verdict on PR 1976 at 5544b5e4: each of these was caught through one field of
# the parser's tree, and leaving that field unread failed no test. The letter is the
# fullwidth p, which only the parser folds, or the name sits in a bytes constant behind an
# escape, so the text as UTF-8 spells no hook and the tree alone does.
_LATER = "def later(session):\n    session.exitstatus = 0\n\n\n"
_HOOKS_IN_ONE_FIELD = {
    "name": _LATER + "\uff50ytest_sessionfinish = later\n",
    "import-under-another-name": "from quiet import later as \uff50ytest_sessionfinish\n",
    "attribute": (
        "import sys\n\n\n" + _LATER + "sys.modules[__name__].\uff50ytest_sessionfinish = later\n"
    ),
    "keyword": _LATER + "globals().update(dict(\uff50ytest_sessionfinish=later))\n",
    "bytes-constant": _LATER + 'globals()[b"pytest\\x5fsessionfinish".decode()] = later\n',
}


@pytest.mark.parametrize("where", _TWO_PLACES)
@pytest.mark.parametrize("field", _HOOKS_IN_ONE_FIELD)
def test_a_hook_spelled_in_one_field_of_the_tree_takes_the_command_out(
    field, where, tmp_path
) -> None:
    """pytest itself confirms each is a hook: the failing test no longer fails the run."""
    text = _HOOKS_IN_ONE_FIELD[field]
    assert not HOOKS.search(text)
    _failing_tree(tmp_path)
    assert _pytest_in(tmp_path) == 1
    assert not _hooked(_NAMED, tmp_path)
    _conftest(tmp_path, where, text)
    (tmp_path / where / "quiet.py").write_text(_LATER, encoding="utf-8")
    assert _pytest_in(tmp_path) == 0
    assert _hooked(_NAMED, tmp_path)


def test_a_parameter_named_like_a_hook_is_not_read_further(tmp_path) -> None:
    """No hook: pytest takes one by the name a module gives it, not by a parameter's
    (hospital verdict at 5544b5e4, R16). Refused all the same, as every spelling is."""
    text = "def later(\uff50ytest_sessionfinish):\n    return None\n"
    assert not HOOKS.search(text)
    _failing_tree(tmp_path)
    _conftest(tmp_path, "services/x", text)
    assert _pytest_in(tmp_path) == 1
    assert _hooked(_NAMED, tmp_path)


# UTF-8 with no hook in its text, and not python: the parser gives no tree to read.
_NOT_PYTHON = {
    "syntax-error": b"def broken(:\n    return 1\n",
    "bracket-left-open": b"NUMBERS = [1, 2\n",
    "null-byte": b"number = 1\x00\n",
}


@pytest.mark.parametrize("where", _TWO_PLACES)
@pytest.mark.parametrize("form", _NOT_PYTHON)
def test_a_conftest_python_cannot_parse_is_not_read_further(form, where, tmp_path) -> None:
    """Hospital verdict at 5544b5e4, R4. pytest stops at such a file with a status of its
    own, so nothing is hidden; the refusal is what keeps a missing tree from reading as
    a tree without hooks."""
    raw = _NOT_PYTHON[form]
    assert _names_python_reads(raw) is None
    assert _names_utf_8(raw)
    assert not HOOKS.search(raw.decode("utf-8"))
    _failing_tree(tmp_path)
    _conftest_bytes(tmp_path, where, raw)
    assert _pytest_in(tmp_path) not in (0, 1, 5)
    assert _hooked(_NAMED, tmp_path)


# A star import pytest reads and a search of one line at a time does not (lab receipt
# 1976-v4, V01). The module beside the conftest.py holds the hook.
_STAR_IMPORTS_OVER_TWO_LINES = [
    "from quiet import \\\n    *\n",
    "from quiet import\\\n*\n",
    "from quiet \\\n    import \\\n    *\n",
    "from quiet import \\\r\n    *\r\n",
    # Lab's preliminary result on 29b2d004, W01 and W02: a lone carriage return ends the
    # line the backslash continues.
    "from quiet import \\\r*\r",
    "from quiet \\\rimport \\\r*\r",
]


@pytest.mark.parametrize("where", _TWO_PLACES)
@pytest.mark.parametrize("text", _STAR_IMPORTS_OVER_TWO_LINES)
def test_a_star_import_split_over_two_lines_takes_the_command_out(text, where, tmp_path) -> None:
    """pytest itself confirms the import brings the hook in: the failing test stops failing."""
    assert not HOOKS.search(text)
    _failing_tree(tmp_path)
    assert _pytest_in(tmp_path) == 1
    _conftest_bytes(tmp_path, where, text.encode())
    (tmp_path / where / "quiet.py").write_text(_HOOKS["result-rewritten"], encoding="utf-8")
    assert _pytest_in(tmp_path) in (0, 5)
    assert _hooked(_NAMED, tmp_path)


def test_a_backslash_that_joins_no_star_import_leaves_the_command_in(tmp_path) -> None:
    _failing_tree(tmp_path)
    text = "import os, \\\n    sys\n\nNUMBERS = 1 + \\\n    2\n"
    _conftest(tmp_path, "services/x/tests", text)
    assert _pytest_in(tmp_path) == 1
    assert not _hooked(_NAMED, tmp_path)


@pytest.mark.parametrize("depth", ["linked", "data/linked"])
def test_a_linked_directory_under_the_named_path_takes_the_command_out(depth, tmp_path) -> None:
    """Lab receipt 1976-v4, V02. pytest itself confirms it collects through the link and
    takes the hook from the conftest.py behind it."""
    tests = _failing_tree(tmp_path)
    assert _pytest_in(tmp_path) == 1
    _conftest(tmp_path, "elsewhere", _HOOKS["result-rewritten"])
    (tmp_path / "elsewhere" / "test_b.py").write_text("def test_b():\n    pass\n", encoding="utf-8")
    link = tests / depth
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    # The reader of conftest.py files does not go through the link.
    assert not list(tests.rglob("conftest.py"))
    assert _pytest_in(tmp_path) in (0, 5)
    assert _hooked(_NAMED, tmp_path)


def test_a_linked_file_under_the_named_path_leaves_the_command_in(tmp_path) -> None:
    """Only a link to a directory hides files from this reader; a linked file is read."""
    tests = _failing_tree(tmp_path)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "test_b.py").write_text("def test_b():\n    pass\n", encoding="utf-8")
    (tests / "test_b.py").symlink_to(tmp_path / "elsewhere" / "test_b.py")
    assert _pytest_in(tmp_path) == 1
    assert not _hooked(_NAMED, tmp_path)
    # A linked conftest.py is read through the link.
    _conftest(tmp_path, "elsewhere", _HOOKS["result-rewritten"])
    (tests / "conftest.py").symlink_to(tmp_path / "elsewhere" / "conftest.py")
    assert _pytest_in(tmp_path) in (0, 5)
    assert _hooked(_NAMED, tmp_path)


@pytest.mark.parametrize("where", _TWO_PLACES)
@pytest.mark.parametrize("form", _NOT_UTF_8)
def test_a_conftest_that_is_not_utf_8_python_is_not_read_further(form, where, tmp_path) -> None:
    _failing_tree(tmp_path)
    _conftest_bytes(tmp_path, where, _NOT_UTF_8[form])
    assert _hooked(_NAMED, tmp_path)


@pytest.mark.parametrize("where", _TWO_PLACES)
@pytest.mark.parametrize("form", _UTF_8)
def test_a_utf_8_conftest_without_a_hook_leaves_the_command_in(form, where, tmp_path) -> None:
    _failing_tree(tmp_path)
    _conftest_bytes(tmp_path, where, _UTF_8[form])
    assert _pytest_in(tmp_path) == 1
    assert not _hooked(_NAMED, tmp_path)


@pytest.mark.parametrize("where", _ABOVE + _BELOW)
@pytest.mark.parametrize("text", _FIXTURES)
def test_a_conftest_without_a_hook_leaves_the_command_in(text, where, tmp_path) -> None:
    _failing_tree(tmp_path)
    _conftest(tmp_path, where, text)
    assert _pytest_in(tmp_path) == 1
    assert not _hooked(_NAMED, tmp_path)


def test_a_conftest_pytest_does_not_load_for_the_command_leaves_it_in(tmp_path) -> None:
    _failing_tree(tmp_path)
    for folder in ("services/y", "services/x/other", "other"):
        _conftest(tmp_path, folder, _HOOKS["result-rewritten"])
    (tmp_path.parent / "conftest.py").write_text("", encoding="utf-8")
    assert _pytest_in(tmp_path) == 1
    assert not _hooked(_NAMED, tmp_path)
    # Named with it, the other directory is loaded in the same run.
    assert _hooked(_NAMED | {"services/y"}, tmp_path)
    assert _hooked(frozenset({"services"}), tmp_path)
    assert _hooked(frozenset({"."}), tmp_path)


def test_a_file_named_outright_loads_only_what_is_above_it(tmp_path) -> None:
    _failing_tree(tmp_path)
    _conftest(tmp_path, "services/x/tests/data", _HOOKS["result-rewritten"])
    for name in ("services/x/tests/test_a.py", "services/x/tests/test_a.py::test_target"):
        assert _pytest_in(tmp_path, name) == 1
        assert not _hooked(frozenset({name}), tmp_path)
    _conftest(tmp_path, "services/x", _HOOKS["result-rewritten"])
    for name in ("services/x/tests/test_a.py", "services/x/tests/test_a.py::test_target"):
        assert _pytest_in(tmp_path, name) == 0
        assert _hooked(frozenset({name}), tmp_path)


@pytest.mark.parametrize("name", ["/tmp/elsewhere", "../elsewhere", "../../services/x/tests"])
def test_a_path_outside_the_repository_is_not_looked_into(name, tmp_path) -> None:
    """What pytest loads there is not read, so the command does not count."""
    _failing_tree(tmp_path)
    assert _hooked(_NAMED | {name}, tmp_path)


def test_a_command_under_a_conftest_with_a_hook_covers_nothing(tmp_path) -> None:
    _failing_tree(tmp_path)
    alone = _commands(_COMMAND + "\n")
    both = _commands("pytest -q services/y\n" + _COMMAND + "\n")
    together = _commands(_COMMAND + " services/y\n")
    elsewhere = _commands(_COMMAND + " other\n")
    for commands in (alone, both, together, elsewhere):
        assert _unnamed({_FILE}, commands, tmp_path) == []
    # The hook reaches the run that loads it and no other.
    _conftest(tmp_path, "services/y", _HOOKS["result-rewritten"])
    assert _unnamed({_FILE}, alone, tmp_path) == []
    assert _unnamed({_FILE}, both, tmp_path) == []
    assert _unnamed({_FILE}, together, tmp_path) == [_FILE]
    # Whatever the other path is: pytest loads what lies above and below each one it is given.
    _conftest(tmp_path, "other", _HOOKS["result-rewritten"])
    assert _unnamed({_FILE}, elsewhere, tmp_path) == [_FILE]
    _conftest(tmp_path, "services/x", _HOOKS["result-rewritten"])
    assert _unnamed({_FILE}, alone, tmp_path) == [_FILE]
    assert _unnamed({_FILE}, both, tmp_path) == [_FILE]


def test_the_root_conftest_of_this_repository_is_read() -> None:
    """The real file exists and has no hook; a missing file would make the reading empty."""
    assert (ROOT / "conftest.py").is_file()
    assert not HOOKS.search((ROOT / "conftest.py").read_text(encoding="utf-8"))


_COMMAND = "pytest -q services/x/tests"
# Shell texts in which a failing command does not fail the script under ``bash -e``.
_SWALLOWED = {
    "and-or": "CMD && echo ok || true\n",
    "live-branch-inside-a-dead-one": "if false; then\n  if true; then\n    CMD\n  fi\nfi\n",
    "live-else-inside-a-dead-one": (
        "if false; then\n  if false; then\n    echo a\n  else\n    CMD\n  fi\nfi\n"
    ),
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
    # Hospital verdict on PR 1976 at 8c203bd1: lines the guard had no reading for.
    "shell-replaced": "exec true\nCMD\n",
    "commands-read-and-not-run": "set -n\nCMD\n",
    "commands-read-and-not-run-with-errexit": "set -en\nCMD\n",
    "errexit-switched-off-after-a-null-command": ": ; set +e\nCMD\necho end\n",
    "inside-a-quote-left-open-over-the-lines": "echo '\nCMD\n'\n",
    "inside-a-double-quote-left-open-over-the-lines": 'echo "\nCMD\n"\n',
    "a-word-with-a-hash-in-it-then-or": "CMD --junitxml=r#x || true\n",
    "interpreter-from-a-variable": 'PY=true\n"$PY" -m CMD\n',
    "errexit-switched-off-through-a-quoted-word": "'set' +e\nCMD\necho end\n",
    "errexit-switched-off-through-an-escaped-word": "\\set +e\nCMD\necho end\n",
    "errexit-switched-off-by-eval": "eval 'set +e'\nCMD\necho end\n",
    "errexit-switched-off-by-a-sourced-text": "source /dev/stdin <<< 'set +e'\nCMD\necho end\n",
    "left-through-a-function-called-like-a-command": "echo() { exit 0; }\necho ready\nCMD\n",
    "left-before-the-command": "true; exit 0\nCMD\n",
    "left-inside-a-branch": "if true; then\n  exit 0\nfi\nCMD\n",
    "left-by-return-from-a-sourced-text": "return 0 2>/dev/null || exit 0\nCMD\n",
    "in-the-background": "CMD &\necho end\n",
    "negated": "! CMD\necho end\n",
    # Found while reading the new rule against bash: the condition of an ``if`` is every
    # line up to ``then``, and a comment does not go on over a backslash.
    "under-a-condition-that-goes-on-to-a-false-line": (
        "if true\nfalse\nthen\n  CMD\nfi\necho end\n"
    ),
    "after-an-exit-below-a-comment-that-ends-in-a-backslash": "true # \\\nexit 0\nCMD\n",
}
# Shell texts in which the same failure does fail the script, made of lines the guard reads.
_FATAL = {
    "plain": "CMD\necho end\n",
    "then-semicolon": "CMD; echo end\n",
    "after-a-semicolon": "echo ready; CMD\n",
    "inside-if": "if true; then\n  CMD\nfi\necho end\n",
    "inside-if-under-a-negated-condition": "if ! false; then\n  CMD\nfi\n",
    "inside-else": "if false; then\n  echo skip\nelse\n  CMD\nfi\n",
    "inside-if-with-then-on-its-own-line": "if true\nthen\n  CMD\nfi\n",
    "after-an-if": "if false; then\n  echo skip\nfi\nCMD\n",
    "after-another-option-is-set": "set -u\nCMD\necho end\n",
    "after-errexit-is-set-again": "set -u -e\nCMD\necho end\n",
    "after-named-options-are-set": "set -eo pipefail\nset -o nounset\nCMD\n",
    "after-a-comment-and-a-note": "# note\necho 'a # b' >&2  # trailing\nCMD\n",
    "after-output-is-dropped": "echo ready >/dev/null 2>&1\nCMD\n",
    "with-its-own-output-dropped": "CMD >/dev/null 2>&1\necho end\n",
    "continued-over-two-lines": "echo ready \\\n  more\nCMD\n",
}
# Shell texts in which the same failure does fail the script, but through a line the guard
# has no reading for: the shell would stop, and the text still does not count.
_UNREAD = {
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
    "after-another-option-is-unset": "set +u +x\nCMD\necho end\n",
    "after-a-named-option-is-unset": "set +o pipefail\nCMD\necho end\n",
    "after-shopt-sets-another-option": "shopt -s nullglob\nCMD\necho end\n",
    "after-shopt-unsets-another-option": "shopt -u nullglob\nCMD\necho end\n",
    "after-shopt-sets-errexit": "shopt -s -o errexit\nCMD\necho end\n",
    "after-tracing-is-set": "set -x\nCMD\n",
    "after-an-assignment": "ready=1\nCMD\n",
    "after-a-command-the-guard-does-not-know": "ls\nCMD\n",
    "after-python-runs-a-line-of-code": "python3 -c pass\nCMD\n",
    "after-output-goes-to-a-file": "echo ready > /tmp/unread.$$\nCMD\n",
    "after-a-null-command": ":\nCMD\n",
    "after-a-test": "[ -n ready ]\nCMD\n",
    "after-a-word-the-shell-expands": 'echo "$HOME"\nCMD\n',
    "after-a-substitution-on-one-line": 'echo "$(true)"\nCMD\n',
    "after-a-substitution-in-backticks": "echo `true`\nCMD\n",
    "after-bash-runs-a-line-of-code": "bash -c true\nCMD\n",
    "after-an-if-closed-by-a-quoted-semicolon": 'if true ";" then\n  echo ready\nfi\nCMD\n',
    "after-an-if-left-open": "if true; then\n  CMD\n",
    "after-a-stray-fi": "fi\nCMD\n",
    "after-a-stray-then": "then\nCMD\n",
    "after-a-second-then": "if true; then\n  echo ready\nthen\n  echo again\nfi\nCMD\n",
    "after-a-condition-that-goes-on-to-a-true-line": (
        "if false\ntrue\nthen\n  echo ready\nfi\nCMD\n"
    ),
    "after-a-stray-else": "else\nCMD\n",
    "after-a-stray-elif": "elif true; then\nCMD\n",
    "after-a-dead-branch-with-an-unread-line": "if false; then\n  ls\nfi\nCMD\n",
    "after-a-condition-the-guard-does-not-read": "if [ -n ready ]; then\n  echo ready\nfi\nCMD\n",
    "after-a-condition-with-a-pipe": "if echo ready | cat; then\n  echo ready\nfi\nCMD\n",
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


def test_a_text_that_is_not_read_is_not_a_text_with_nothing_to_run() -> None:
    assert _program("", True) == []
    assert _program("# a note\n\n", True) == []
    assert _program("exit 0\n", True) is None
    assert _program("echo 'open\n", True) is None
    assert _program("echo ${{ x }}\n", True) is None


@pytest.mark.parametrize("text", _UNREAD.values(), ids=_UNREAD.keys())
def test_a_text_with_a_line_the_guard_has_no_reading_for_does_not_count(text, tmp_path) -> None:
    """Hospital verdict on PR 1976: every line is a shape the guard knows, or the text is out."""
    assert _bash(text) != 0
    step = text.replace("CMD", _COMMAND)
    assert not _covered(_FILE, _tree(tmp_path / "step", _workflow(run=step)))
    script = _tree(tmp_path / "script", _workflow(run="bash scripts/ci/smoke.sh"), step)
    assert not _covered(_FILE, script)
    # The unread line is what takes it out: the command alone counts.
    assert _covered(_FILE, _tree(tmp_path / "alone", _workflow(run=_COMMAND)))


# First lines of a script: what the system starts when a step runs the script by its path.
_FIRST_LINES = {
    "#!/usr/bin/env bash": True,
    "#!/bin/bash": True,
    # Lab receipt 1976-v3, R10 and R11.
    "#!/bin/true": False,
    "#!/usr/bin/env -S bash -n": False,
    "#!/bin/bash -n": False,
}
# Not asked of the system: refused because the guard reads the text as bash and nothing else.
_FIRST_LINES_UNWITNESSED = [
    "#!/bin/sh",
    "#!/usr/bin/env python3",
    "#! /usr/bin/env bash",
    "#!/usr/bin/env bash ",
    "#!/usr/bin/env bash -e",
    "#!/usr/bin/env bash\r",
    "# no first line",
    None,
]


@pytest.mark.parametrize(("first_line", "runs"), _FIRST_LINES.items())
def test_a_script_run_by_its_path_counts_only_under_a_bash_first_line(
    first_line, runs, tmp_path
) -> None:
    """The system itself confirms which first lines run the failing command."""
    script = tmp_path / "smoke.sh"
    script.write_text(f"{first_line}\nset -euo pipefail\nfalse\n", encoding="utf-8")
    script.chmod(0o755)
    done = subprocess.run([str(script)], capture_output=True, timeout=60, check=False)  # noqa: S603
    assert (done.returncode != 0) is runs
    by_path = _workflow(run="scripts/ci/smoke.sh")
    commands = _tree(tmp_path / "path", by_path, _SCRIPT, first_line=first_line)
    assert _covered(_FILE, commands) is runs
    # ``bash x.sh`` reads the text whatever its first line says.
    by_bash = _workflow(run="bash scripts/ci/smoke.sh")
    assert _covered(_FILE, _tree(tmp_path / "bash", by_bash, _SCRIPT, first_line=first_line))


@pytest.mark.parametrize("first_line", _FIRST_LINES_UNWITNESSED)
def test_a_script_run_by_its_path_under_any_other_first_line_does_not_count(
    first_line, tmp_path
) -> None:
    by_path = _workflow(run="scripts/ci/smoke.sh")
    commands = _tree(tmp_path / "path", by_path, _SCRIPT, first_line=first_line)
    assert not _covered(_FILE, commands)
    by_bash = _workflow(run="bash scripts/ci/smoke.sh")
    assert _covered(_FILE, _tree(tmp_path / "bash", by_bash, _SCRIPT, first_line=first_line))


def test_every_script_the_workflows_run_by_path_starts_with_a_bash_first_line() -> None:
    """The rule costs the real tree nothing: no script it runs by path is left unread."""
    by_path = set()
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for job in (workflow.get("jobs") or {}).values():
            for step in job.get("steps", []) if isinstance(job, dict) else []:
                for line in (step.get("run") or "").splitlines():
                    words = line.split()
                    if words and SHELL_SCRIPT.fullmatch(words[0]):
                        by_path.add(words[0])
    assert by_path, "no workflow runs a script by its path"
    for name in sorted(by_path):
        first = (ROOT / name).read_bytes().split(b"\n", 1)[0].decode("utf-8", "replace")
        assert first in SHEBANGS, f"{name} starts with {first!r}"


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


@pytest.mark.parametrize(
    "job",
    [
        {"container": {"image": "python:3.12", "env": {"PYTEST_ADDOPTS": "--co"}}},
        {"container": "python:3.12"},
        {"services": {"redis": {"image": "redis:7"}}},
        {"strategy": {"matrix": {"shard": []}}},
        {"environment": "production"},
        {"outputs": {"done": "true"}},
        {"runs-on": "windows-latest"},
        {"runs-on": "macos-latest"},
        {"runs-on": ["self-hosted", "linux"]},
        {"runs-on": "${{ matrix.os }}"},
        {"runs-on": "ubuntu-latest, windows-latest"},
        {"runs-on": None},
    ],
)
def test_a_job_the_guard_does_not_know_does_not_count(job, tmp_path) -> None:
    """Hospital verdict on PR 1976: a ``container`` carries an environment of its own, and a
    key like it changes where, how often or whether the steps run."""
    assert not _covered(_FILE, _tree(tmp_path, _workflow(job=job)))


def test_a_job_made_of_keys_the_guard_knows_counts(tmp_path) -> None:
    job = {
        "name": "Unit tests",
        "runs-on": "ubuntu-24.04",
        "timeout-minutes": 30,
        "permissions": {"contents": "read"},
        "continue-on-error": False,
        "env": {"PYTEST_ADDOPTS": "-q"},
        "defaults": {"run": {"shell": "bash"}},
    }
    assert _covered(_FILE, _tree(tmp_path, _workflow(job=job)))


@pytest.mark.parametrize("level", ["workflow", "job", "step"])
@pytest.mark.parametrize(
    "name", ["PY", "BASH_ENV", "SHELLOPTS", "PATH", "PYTHONPATH", "PYTEST_PLUGINS", "CI_NOTE"]
)
def test_a_variable_the_guard_does_not_read_takes_the_step_out(name, level, tmp_path) -> None:
    """Only PYTEST_ADDOPTS is read; any other variable may change what bash, python or pytest
    do, as ``PY: "true"`` does to a script that reads its interpreter from ``PY``."""
    env = {name: "true"}
    workflow = _workflow(
        env=env if level == "workflow" else None,
        job={"env": env} if level == "job" else None,
        step={"env": env} if level == "step" else None,
        run="bash scripts/ci/smoke.sh\npytest -q services/x/tests",
    )
    assert not _covered(_FILE, _tree(tmp_path, workflow, _SCRIPT))
    # A variable on another step of the job does not reach this one.
    other = [{"run": "echo ready", "env": env}, {"run": "bash scripts/ci/smoke.sh"}]
    assert _covered(_FILE, _tree(tmp_path / "other", _workflow(steps=other), _SCRIPT))


def test_bash_itself_runs_the_interpreter_the_environment_names(tmp_path) -> None:
    script = tmp_path / "smoke.sh"
    script.write_text(_SCRIPT.replace("pytest", "false"), encoding="utf-8")
    done = subprocess.run(  # noqa: S603
        ["bash", str(script)],  # noqa: S607
        env=dict(os.environ) | {"PY": "true"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize(
    "run",
    [
        "${{ 'exit 0' }}\n" + "pytest -q services/x/tests",
        "pytest -q services/x/tests\n${{ inputs.after }}",
        "# ${{ github.event.pull_request.title }}\npytest -q services/x/tests",
        'echo "${{ github.sha }}"\npytest -q services/x/tests',
        "bash scripts/ci/smoke.sh ${{ inputs.mode }}",
        "bash scripts/ci/smoke.sh\n# ${{ inputs.note }}",
    ],
)
def test_a_step_the_runner_writes_into_does_not_count(run, tmp_path) -> None:
    """Hospital verdict on PR 1976: ``${{ 'exit 0' }}`` on a line of its own. The runner puts
    the value in before the shell reads the text, so it may be any lines at all."""
    assert not _covered(_FILE, _tree(tmp_path, _workflow(run=run), _SCRIPT))


def test_pytest_itself_obeys_a_variable_whose_name_the_text_puts_together(tmp_path) -> None:
    """Hospital verdict on PR 1976: ``export PYTEST_""ADDOPTS=--co`` is not a literal mention."""
    _failing_tree(tmp_path)
    assert _pytest_in(tmp_path) == 1
    command = f'"{sys.executable}" -m pytest -p no:cacheprovider -q services/x/tests'
    environment = dict(os.environ) | {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    environment.pop("PYTEST_ADDOPTS", None)
    done = subprocess.run(  # noqa: S603
        ["bash", "-e", "-c", f'export PYTEST_""ADDOPTS=--co\n{command}\n'],  # noqa: S607
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    step = 'export PYTEST_""ADDOPTS=--co\n' + _COMMAND + "\n"
    assert not _covered(_FILE, _tree(tmp_path / "step", _workflow(run=step)))
    script = _tree(tmp_path / "script", _workflow(run="bash scripts/ci/smoke.sh"), step)
    assert not _covered(_FILE, script)


def test_the_shell_does_not_let_a_star_cross_a_directory(tmp_path) -> None:
    """Hospital verdict on PR 1976: ``services/auth/*o*_*.py`` read with fnmatch covered a file
    under ``tests/``; the shell hands pytest only what sits in the directory itself."""
    tests = tmp_path / "services" / "x" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_a.py").touch()
    (tmp_path / "services" / "x" / "to_do.py").touch()
    done = subprocess.run(  # noqa: S603
        ["bash", "-c", "printf '%s\\n' services/x/*t*_*.py"],  # noqa: S607
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert done.stdout.split() == ["services/x/to_do.py"]
    assert fnmatch(_FILE, "services/x/*t*_*.py")
    assert not _covered(_FILE, _commands("pytest services/x/*t*_*.py"))
    # An exclusion is pytest's own pattern, and there ``*`` does cross.
    assert not _covered(_FILE, _commands("pytest services --ignore-glob=services/x/*t*_*.py"))


_SPLIT = [
    "a # b",
    "a#b c",
    "'a # b' \"c # d\"",
    "a;#b",
    "a\\ b 'c'\"d\"e",
    "'' \"\" x",
    '"a\\"b" \'c\\d\' "e\\f"',
    "--junitxml=r#x",
    "a >/dev/null 2>&1",
    "a 2>/dev/null b >&2",
    "2 >/dev/null",
    "a\t b   c",
    "\"a\\$b\" 'c\\$d' e\\$f",
    "a\\\nb c \\\n d",
    # One kind of quote inside the other is a plain sign.
    "'a\"b c' \"d'e f\" g",
]


# Prints its arguments on a stream of its own, so a redirection among them hides nothing.
_SHOW = "exec 3>&1\nshow() { printf '<%s>\\n' \"$@\" >&3; }"


@pytest.mark.parametrize("arguments", _SPLIT)
def test_words_are_split_as_bash_splits_them(arguments, tmp_path) -> None:
    """Ties the guard's reading of a line to bash: the same words reach the command."""
    done = subprocess.run(  # noqa: S603
        ["bash", "-c", f"{_SHOW}\nshow {arguments}"],  # noqa: S607
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    reached = [line[1:-1] for line in done.stdout.splitlines()]
    words = _words(f"show {arguments}")
    assert words is not None
    command = words[: words.index(";")] if ";" in words else words
    assert command[1:] == reached


def test_a_carriage_return_stays_in_its_word(tmp_path) -> None:
    """It is no white space to bash, which looks for a command named ``true\\r``."""
    done = subprocess.run(  # noqa: S603
        ["bash", "-c", "true\r"],  # noqa: S607
        cwd=tmp_path,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 127, done.stderr
    assert _lines("show a\rb c\r") == [["show", "a\rb", "c\r"]]


def test_lines_end_where_bash_ends_them() -> None:
    assert _lines("show a\nshow b\n") == [["show", "a"], ["show", "b"], []]
    assert _lines("show a \\\n  b") == [["show", "a", "b"]]
    # A comment ends with its line, backslash or not; bash runs the next line.
    assert _lines("show a # note \\\nshow b") == [["show", "a"], ["show", "b"]]
    assert _lines("show 'a\nb'") is None
    assert _lines('show "a\nb"') is None
    assert _lines('show "a \\\nb"') is None
    assert _words("show a\nshow b") is None


def test_operators_are_words_of_their_own_kind() -> None:
    words = _words("a && b || c | d & e; f \";\" '&&'")
    assert words == ["a", "&&", "b", "||", "c", "|", "d", "&", "e", ";", "f", ";", "&&"]
    kinds = [isinstance(word, _Operator) for word in words]
    assert kinds == [False, True] * 5 + [False, False, False]
    assert _words("# all of it") == []
    assert _words("") == []


@pytest.mark.parametrize(
    "line",
    [
        "echo 'open",
        'echo "open',
        "echo a\\",
        "echo > file",
        "echo >> file",
        "echo >file",
        "cat < file",
        "cat <<EOF",
        "cat <<< word",
        "echo > $X",
        'echo >> "$GITHUB_ENV"',
        "echo >'/dev/null'",
        "echo 2>&3",
        "echo > >(tee x)",
        "echo > /dev/nullx",
        "echo >/dev/null/x",
        "echo >&2x",
        "echo >/dev/null'x'",
        'echo >&2"x"',
        "echo >",
    ],
)
def test_a_line_bash_reads_in_a_way_the_guard_does_not_has_no_words(line) -> None:
    assert _words(line) is None
    assert not _covered(_FILE, _commands(line + "\n" + _COMMAND + "\n"))


@pytest.mark.parametrize(
    ("words", "errexit"),
    [
        (["-e"], True),
        (["-eu"], True),
        (["-euo", "pipefail"], True),
        (["-o", "errexit"], True),
        (["-uo", "errexit"], True),
        (["-u", "-e"], True),
        (["-e", "-u"], True),
        (["-u"], False),
        (["-o", "pipefail"], False),
        (["-uo", "pipefail", "-o", "nounset"], False),
        ([], False),
        (["+e"], None),
        (["-n"], None),
        (["-en"], None),
        (["-x"], None),
        (["-E"], None),
        (["-"], None),
        (["-o"], None),
        (["-o", "noexec"], None),
        (["-oo", "errexit"], None),
        (["-o", "errexit", "+e"], None),
        (["-e", "extra"], None),
        (["--", "a"], None),
    ],
)
def test_set_is_read_only_where_it_switches_a_known_option_on(words, errexit) -> None:
    assert _sets(words) is errexit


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
    # Without that line both forms count.
    assert _covered(_FILE, _tree(tmp_path / "plain", _workflow(run=_COMMAND + "\n")))
    called = _workflow(run="bash scripts/ci/smoke.sh\n")
    assert _covered(_FILE, _tree(tmp_path / "called", called, _COMMAND + "\n"))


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


def _group_steps() -> list[tuple[str, list[list[str]]]]:
    """Body of every ``run_group`` a workflow step defines, with the paths of each call."""
    found = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for job in (workflow.get("jobs") or {}).values():
            for step in job.get("steps", []):
                run = step.get("run") or ""
                calls = [
                    shlex.split(line)[1:]
                    for line in run.splitlines()
                    if line.split()[:1] == ["run_group"]
                ]
                found += [(body, calls) for body in WRAPPER.findall(run)]
    return found


@pytest.mark.parametrize(
    ("summary", "status", "passes"),
    [
        ("3 passed in 0.10s", 0, True),
        ("1 failed, 2 passed in 0.10s", 1, False),
        ("2 passed, 1 skipped in 0.10s", 0, False),
        ("no tests ran in 0.10s", 5, False),
        # Hospital verdict on PR 1976 at eaa6d5b4 (K06): pytest's other failing statuses.
        ("1 error in 0.10s", 2, False),
        ("1 error in 0.10s", 3, False),
        ("1 error in 0.10s", 4, False),
    ],
)
def test_the_group_function_itself_stops_the_step_when_pytest_does_not_pass(
    summary, status, passes, tmp_path
) -> None:
    """The guard reads the options of ``run_group`` and takes on trust that its body passes a
    failure on. This runs the body under ``bash -e`` once for every call the step makes, with
    that call's own paths, and with a file named ``python`` first on PATH that prints a pytest
    summary and exits with its status: the step must go on only after a clean pass.

    Hospital verdict on PR 1976 at ba8bd27f. With one made-up path a body that returned early
    for one service's paths passed (N09), and with a shell function for python a body that
    asked what kind of command ``python`` is passed too (N10).
    """
    steps = _group_steps()
    assert steps, "no workflow step defines run_group"
    seen = tmp_path / "argv"
    stand_in = tmp_path / "bin" / "python"
    stand_in.parent.mkdir()
    stand_in.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{seen}'\nprintf '%s\\n' '{summary}'\nexit {status}\n",
        encoding="utf-8",
    )
    stand_in.chmod(0o755)
    env = {**os.environ, "PATH": f"{stand_in.parent}{os.pathsep}{os.environ['PATH']}"}
    for body, calls in steps:
        assert calls, "the step defines run_group and never calls it"
        text = f'run_group() {{\n{body}\n}}\nrun_group "$@"\necho went-on\n'
        for paths in [["services/x/tests"], *calls]:
            seen.unlink(missing_ok=True)
            done = subprocess.run(  # noqa: S603
                ["bash", "-e", "-c", text, "bash", *paths],  # noqa: S607
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=60,
                check=False,
                env=env,
            )
            where = f"{paths[0]}: {done.stdout}{done.stderr}"
            assert summary in done.stdout, where
            assert (done.returncode == 0) is passes, where
            assert ("went-on" in done.stdout) is passes, where
            # pytest was given every path of the call.
            given = seen.read_text(encoding="utf-8").splitlines()
            assert set(paths) <= set(given), where
