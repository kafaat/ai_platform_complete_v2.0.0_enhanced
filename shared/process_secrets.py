"""No process writes the secrets it was given: not in its log, not in a last traceback.

Importing ``shared`` installs it (``shared/__init__.py``), before a service can log anything: a
client library quotes a piece of a broken connection URL in its error, and the service logs that.

What does not pass here: ``print``, ``traceback.print_exc`` (also that of a worker process which
``multiprocessing`` started), a secret that came with a request unless one of the forms below names
it (``password: x`` in prose, a cookie, a name not listed), one on the command line, and one shorter
than 8 characters outside a URL. Only the standard library: some images copy this file alone.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
import traceback
from collections.abc import Mapping
from urllib.parse import unquote

REDACTED = "***"

# httpx يسجّل رابط كلّ طلب بمستوى INFO؛ سرّ في الاستعلام (ZLMediaKit ``secret=``…) كان
# يُكتَب في السجلّ عند كلّ فحص جاهزيّة. أيّ ``<param>=<قيمة>`` لمعامِل سرّيّ معروف يُقنَّع
# قبل الكتابة، أيّاً كان المُسجِّل (S9).
_SECRET_PARAMS = (
    "secret",
    "client_secret",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "api_key",
    "apikey",
    "password",
    "passwd",
    "current_password",
    "new_password",
    "push_token",
    "grant_token",
    "claim_token",
    "delivery_token",
    "enrollment_token",
    "jwt",
    "signature",
    "sig",
    # the signature of a store's address is good for whoever reads it, until it expires
    # (``X-Amz-Signature`` and its like are among the headers below)
    "x-amz-credential",
    "x-goog-credential",
)
_SECRET_HEADERS = r"x[_-][a-z_-]{1,40}[_-](?:token|secret|signature)|x[_-]api[_-]key"
_SECRET_NAMES = "|".join(_SECRET_PARAMS) + "|" + _SECRET_HEADERS
# القيمة كلّها حتّى ``&`` أو مسافة أو علامة اقتباس أو نهاية النصّ — لا تقف عند ترقيم داخليّ:
# صنفٌ سابق وقف عند ``,`` ``;`` ``)`` ``<`` ``>`` فكان ``password=prefix;CANARY`` يُكتَب
# ``password=***;CANARY`` (مراجعة PR #1324). الإفراط في التقنيع آمن؛ التفريط تسريب.
# Also ``password='…'`` (a printed object) and ``(token)=(…)`` (PostgreSQL's unique violation).
# A quoted value ends with its line: «"refused token=" + kind» in a traceback opens none.
# In every pattern here the group ``s`` is what must not be written.
_SECRET_PARAM_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(?:" + _SECRET_NAMES + r")\)?="
    r"(?P<s>[^&\s\"']+|'(?:\\.|[^'\\\n])+'?|\"(?:\\.|[^\"\\\n])+\"?)"
)

# A secret that came with a request is in no environment, so it is known by its place: the value of
# a quoted name (JSON or a printed dict, also one quoted inside another text), of a header, after
# ``Bearer``, in a Telegram address; and a JWT wherever it stands. ``authorization`` alone is not
# such a name: a watering order has an authorization too, and its number belongs in the log.
_SECRET_KEY_RE = re.compile(rf"(?i){_SECRET_NAMES}")
_QUOTED_SECRET_RE = re.compile(
    rf"(?is)(\\{{0,9}}[\"'])(?:{_SECRET_NAMES})\1\s{{0,9}}:\s{{0,9}}"
    r"b?(\\{0,9}[\"'])(?!\2)(?P<s>.*?)(?:(?<!\\)\2|$)"
)
_SECRET_PAIR_RE = re.compile(  # a header as httpx holds it: (b'x-agent-token', b'…')
    rf"(?is)\(b?(\\{{0,9}}[\"'])(?:{_SECRET_HEADERS})\1,\s{{0,9}}"
    r"b?(\\{0,9}[\"'])(?!\2)(?P<s>.*?)(?:(?<!\\)\2|$)"
)
_SECRET_HEADER_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9_-])(?:{_SECRET_HEADERS}|apikey):[ \t]{{0,9}}(?P<s>[^\s\"',]+)"
)
_BEARER_RE = re.compile(r"(?i)\b(?:bearer|basic)(?: {1,9}|%20)(?P<s>[A-Za-z0-9._~+/-]{16,}=*)")
_JWT_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?P<s>eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]*)?)"
)
_TELEGRAM_RE = re.compile(r"/bot(?P<s>\d{5,15}:[A-Za-z0-9_-]{20,})")

# The credentials of a connection URL, wherever it is written: a token alone (``://token@``), or
# ``user:password@`` up to the last ``@``, for a password may hold ``/`` or ``@``. ``host:8080/``
# is an address, and what follows the next ``://`` is another URL. Bounded, and it starts at
# ``://``: neither a long text without spaces nor one of ``://`` alone makes a log line slow.
_USER = r"[^\s\"'<>/?#@:]{0,200}"
_URL_CREDENTIALS_RE = re.compile(
    rf"://(?P<s>{_USER}(?=@)|(?!{_USER}:\d{{1,5}}[/?#])"
    rf"{_USER}:(?:(?!://)[^\s\"'<>]){{0,800}}(?=@))"
)
_PLACES = (
    _SECRET_PARAM_RE,
    _URL_CREDENTIALS_RE,
    _QUOTED_SECRET_RE,
    _SECRET_PAIR_RE,
    _SECRET_HEADER_RE,
    _BEARER_RE,
    _TELEGRAM_RE,
    _JWT_RE,
)

# A password holding ``/`` ``#`` or ``?`` breaks the URL, and the libraries then quote a piece of it
# alone (redis: "Port could not be cast to integer value as '<piece>'"; asyncpg: "invalid literal
# for int()"). No pattern knows such a piece, so the process masks the secrets it was given.
_SECRET_NAME_RE = re.compile(
    r"((?<!BY)PASS|PASSWORD|PASSWD|SECRET|TOKEN|(?<!PUBLIC)_KEYS?|CREDENTIALS_JSON)(_PREVIOUS)?$"
)
_URL_BREAKERS_RE = re.compile(r"[/#?@:\[\]]")
_known_secrets: re.Pattern[str] | None = None


def _secret_values(environ: Mapping[str, str]) -> set[str]:
    found: set[str] = set()
    for name, value in environ.items():
        if _SECRET_NAME_RE.search(name.upper()) and len(value) >= 8:
            found.add(value)
        for url in re.split(r",(?=[a-z+]{2,20}://)", value):
            if "://" not in url or "@" not in url:
                continue
            user, colon, password = url.split("://", 1)[1].rpartition("@")[0].partition(":")
            password = password if colon else user
            if len(password) >= 8:
                found.update((password, unquote(password)))
            pieces = _URL_BREAKERS_RE.split(password) if colon else []
            if len(pieces) > 1:
                found.update(piece for piece in pieces if len(piece) >= 4)
    return found


def redact_secrets(text: str) -> str:
    """يقنّع قيم المعامِلات السرّيّة المعروفة (``secret=…`` → ``secret=***``)، واعتمادَ روابط
    الاتّصال، وما يصل مع طلبٍ من رموز، وأسرارَ بيئة العمليّة نفسها حيثما وردت."""
    # Every place is looked for in the text as it came: a pattern that masked the front of a secret
    # would hide the rest of it from the next one.
    spans = [m.span("s") for place in _PLACES for m in place.finditer(text)]
    if _known_secrets:
        spans += [m.span() for m in _known_secrets.finditer(text)]
    if not spans:
        return text
    out, end = [], 0
    for start, stop in sorted(spans):
        if start >= end:
            out += (text[end:start], REDACTED)
        end = max(end, stop)
    return "".join(out) + text[end:]


def _redact_named(name, value):
    if value and isinstance(value, (str, bytes, list, tuple)) and isinstance(name, str):
        if _SECRET_KEY_RE.fullmatch(name.replace("_", "-")) or _SECRET_KEY_RE.fullmatch(name):
            return REDACTED
    return redact_values(value)


def redact_values(value):
    """The same value with its texts redacted, also inside lists and mappings."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, Mapping):
        return {key: _redact_named(key, inner) for key, inner in value.items()}
    return type(value)(map(redact_values, value)) if type(value) in (list, tuple) else value


class _SafeRecord(logging.LogRecord):
    """Every record is one of these, whichever logger made it and whichever handler prints it."""

    def __init__(self, name, level, pathname, lineno, msg, args, exc_info, func=None, sinfo=None):
        super().__init__(name, level, pathname, lineno, msg, args, exc_info, func, sinfo)
        if exc_info:
            # A standard formatter prints ``exc_text`` when it is already there.
            self.exc_text = redact_secrets(_PLAIN.formatException(exc_info))
        if sinfo:
            self.stack_info = redact_secrets(sinfo)
        if name == "uvicorn.access" and isinstance(args, tuple):
            # Its formatter builds the line from the arguments and never asks for the message.
            self.args = tuple(redact_secrets(a) if isinstance(a, str) else a for a in args)

    def getMessage(self) -> str:  # noqa: N802 - the name logging gives it
        return redact_secrets(super().getMessage())


_PLAIN = logging.Formatter()


def _last_words(kind, value, trace) -> None:
    text = "".join(traceback.format_exception(kind, value, trace))
    if sys.stderr is not None:
        sys.stderr.write(redact_secrets(text))
        sys.stderr.flush()


def _threads_last_words(args) -> None:
    if args.exc_type is not SystemExit:
        _last_words(args.exc_type, args.exc_value, args.exc_traceback)


def install_secret_redaction() -> None:
    """Mask this process's secrets in all it logs, and in the traceback it ends with (idempotent).

    Called again, it reads the environment again.
    """
    global _known_secrets
    values = sorted(_secret_values(os.environ), key=len, reverse=True)
    _known_secrets = re.compile("|".join(map(re.escape, values))) if values else None
    logging.setLogRecordFactory(_SafeRecord)
    # A hook that someone else set (pytest has its own) stays.
    if sys.excepthook is sys.__excepthook__:
        sys.excepthook = _last_words
    if threading.excepthook is threading.__excepthook__:
        threading.excepthook = _threads_last_words


install_secret_redaction()
