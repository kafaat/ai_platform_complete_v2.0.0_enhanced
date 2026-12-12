"""Open-Meteo request policy: one source for every caller in the tree.

Four callers reach Open-Meteo: ``services/weather-service/open_meteo.py``,
``services/sahool-platform/api/connectors/openmeteo.py``,
``services/mcp_servers/weather_server.py`` and ``shared/wofost/engine.py``. Each image
copies ``shared/`` to ``/app/shared/`` (their Dockerfiles), so all four import this
module instead of carrying a copy.

What it decides, and the faults it exists for (post-hoc review of #1689):

* **Where the paid key may go** (``OPEN-METEO-KEY-SENT-TO-ANY-HOST``). The key is
  attached only to an ``https`` URL whose host is a commercial Open-Meteo host:
  ``customer-api.open-meteo.com`` or another single ``customer-*`` label directly under
  ``open-meteo.com`` (an anchored full match, not a suffix test). Each copy used to
  attach it whenever ``OPEN_METEO_API_KEY`` was set, so a third-party URL, a self-hosted
  URL, or the free host with commercial mode off received the paid key.
* **What commercial mode refuses** (``OPEN-METEO-FREE-HOST-DENYLIST-DRIFT``). With
  ``OPEN_METEO_COMMERCIAL_MODE`` on, every ``open-meteo.com`` host that is not a
  commercial host is refused. The four copies each kept their own free-host denylist and
  they had drifted (weather-service lacked ``geocoding-api``); a denylist also lags every
  free host the provider adds (``ensemble-api``, ``marine-api`` ...). An allowlist of the
  commercial shape cannot lag. Hosts outside ``open-meteo.com`` are treated as
  self-hosted and allowed, without the key.
* **Log redaction where records originate.** httpx logs on the ``httpx`` logger, but
  httpcore logs on child loggers (``httpcore.http11`` ...). A logger's filters run only
  for records logged on that logger, never for records propagated from its children, so
  the filter that sat on ``httpcore`` alone redacted nothing.

The environment is read by the callers (they own their runtime contract); this module
takes the values as arguments and holds the decisions. It does not decide the commercial
terms themselves: docs/architecture/decisions_pending/OPEN-METEO-COMMERCIAL-TERMS-01.md.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

# The provider's free-tier hosts that callers default to. Commercial mode refuses
# these and every other non-commercial open-meteo.com host; the set names them in the
# refusal so the operator sees which default is still configured.
FREE_OPEN_METEO_HOSTS = frozenset(
    {"api.open-meteo.com", "archive-api.open-meteo.com", "geocoding-api.open-meteo.com"}
)

_COMMERCIAL_HOST_RE = re.compile(r"customer-[a-z0-9]+(?:-[a-z0-9]+)*\.open-meteo\.com")
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_APIKEY_RE = re.compile(r"(apikey=)[^&\s'\"]+", re.IGNORECASE)
_REDACTED = r"\1REDACTED"

# Where httpx and httpcore emit records. ``httpcore`` itself carries no records in
# httpcore 1.0.x; it stays listed so a version that logs on the parent is covered too.
# tests_v9/test_open_meteo_key_scope.py reads the installed httpcore's own logger names,
# so a release that adds one turns that test red instead of leaking quietly.
REDACTED_LOGGERS = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
)


def env_url(name: str, default: str) -> str:
    """An ``OPEN_METEO_*_URL`` variable as text, the same under every locale.

    ``os.getenv`` decodes the environment with the filesystem encoding. Under a C locale
    with UTF-8 mode off that encoding is ASCII, so a host written with a non-ASCII dot
    (U+3002, U+FF0E, U+FF61) arrived as escaped bytes: httpx refused the URL as an invalid
    IDNA name before this policy could classify it, and the operator saw an httpx error
    instead of the commercial-mode refusal. The variable is read as bytes and decoded as
    UTF-8, so the policy sees the host httpx would connect to under any locale. Bytes that
    are not UTF-8 stay escaped (``surrogateescape``) and are refused as before. Where the
    platform has no bytes environment (Windows) the text environment is already Unicode.
    """
    environb = getattr(os, "environb", None)
    if environb is None:
        return os.getenv(name, default)
    raw = environb.get(name.encode("ascii"))
    return default if raw is None else raw.decode("utf-8", "surrogateescape")


def commercial_mode_enabled(raw: str | None) -> bool:
    """``OPEN_METEO_COMMERCIAL_MODE`` as the callers have always parsed it."""
    return (raw or "").strip().lower() in _TRUE_VALUES


def _split(url: str, *, strip_root_dot: bool = True) -> tuple[str, str]:
    """``(scheme, host)`` as the HTTP client will connect, normalised for classification.

    The host is taken from ``httpx.URL`` (what every caller actually connects to), not from
    ``urlsplit().hostname``: urlsplit keeps an ideographic full stop (U+3002) that httpx
    IDNA-maps to ``.``, so ``api.open-meteo。com`` read as a foreign host while httpx
    reached the free one. A trailing root dot (``api.open-meteo.com.``) resolves to the
    same host, so it is stripped before classification. Both spellings otherwise passed
    commercial mode as "self-hosted" (hospital review of #1697). Key attachment does not
    rely on this normalisation: see :func:`api_key_may_be_sent`.
    """
    try:
        import httpx  # every caller already depends on httpx; imported lazily for tooling

        parsed = httpx.URL(url)
        scheme, host = parsed.scheme, parsed.host
    except Exception:  # noqa: BLE001 — malformed URL: no host we could trust or classify
        try:
            parts = urlsplit(url)
            scheme, host = parts.scheme, parts.hostname or ""
        except ValueError:
            return "", ""
    host = (host or "").lower()
    return (scheme or "").lower(), host.rstrip(".") if strip_root_dot else host


def is_open_meteo_host(host: str) -> bool:
    """``open-meteo.com`` or a subdomain of it (dot-anchored, so not ``my-open-meteo.com``)."""
    return host == "open-meteo.com" or host.endswith(".open-meteo.com")


def is_commercial_open_meteo_host(host: str) -> bool:
    """A single ``customer-*`` label directly under ``open-meteo.com``, matched in full."""
    return _COMMERCIAL_HOST_RE.fullmatch(host) is not None


def _written_host(url: str) -> str:
    """The host exactly as written in ``url`` (lower-cased by urlsplit), unnormalised."""
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def api_key_may_be_sent(url: str) -> bool:
    """True only for an https URL whose host is a commercial Open-Meteo host, as written.

    The key goes only to the canonical spelling: the host as written (case aside) must
    already be the host httpx connects to. A spelling that only normalises to a customer
    host (an ideographic full stop that httpx IDNA-maps to ``.``, a trailing root dot) is
    sent without the key. That is behaviour change (3) the owner signed off on #1697; the
    ideographic spelling used to get the key (Devin review of #1697).
    """
    scheme, host = _split(url, strip_root_dot=False)
    return scheme == "https" and host == _written_host(url) and is_commercial_open_meteo_host(host)


def enforce_commercial_policy(url: str, *, api_key: str, commercial_mode: bool) -> None:
    """Fail closed in commercial mode: refuse any URL that would not be served commercially."""
    if not commercial_mode:
        return
    scheme, host = _split(url)
    if host in FREE_OPEN_METEO_HOSTS:
        raise RuntimeError(
            f"OPEN_METEO_COMMERCIAL_MODE is enabled; free Open-Meteo host '{host}' is "
            "prohibited. Configure a commercial or self-hosted Open-Meteo URL."
        )
    if is_open_meteo_host(host) and not is_commercial_open_meteo_host(host):
        raise RuntimeError(
            f"OPEN_METEO_COMMERCIAL_MODE is enabled; '{host}' is not a commercial Open-Meteo "
            "host (customer-*.open-meteo.com). Configure a commercial or self-hosted "
            "Open-Meteo URL."
        )
    if is_commercial_open_meteo_host(host):
        if not api_key:
            raise RuntimeError(
                f"OPEN_METEO_COMMERCIAL_MODE requires OPEN_METEO_API_KEY for host '{host}'."
            )
        if scheme != "https":
            raise RuntimeError(
                f"OPEN_METEO_COMMERCIAL_MODE requires https for commercial host '{host}'; "
                "OPEN_METEO_API_KEY is never sent in clear text."
            )


def prepare_params(
    url: str, params: Mapping[str, Any], *, api_key: str, commercial_mode: bool
) -> dict[str, Any]:
    """Apply the commercial policy, then attach the key only where it may be sent."""
    enforce_commercial_policy(url, api_key=api_key, commercial_mode=commercial_mode)
    req_params = dict(params)
    if api_key and "apikey" not in req_params and api_key_may_be_sent(url):
        req_params["apikey"] = api_key
    return req_params


def redact(text: str) -> str:
    """Replace every ``apikey=<value>`` in ``text`` with ``apikey=REDACTED``."""
    return _APIKEY_RE.sub(_REDACTED, text)


def _redact_arg(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    # httpx passes ``httpx.URL`` objects as log args; render only those that carry a key.
    rendered = str(value)
    return redact(rendered) if "apikey=" in rendered.lower() else value


class ApiKeyLogFilter(logging.Filter):
    """Redact Open-Meteo ``apikey`` query values from a log record in place."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and "apikey=" in record.msg.lower():
            record.msg = redact(record.msg)
        if record.args:
            if isinstance(record.args, Mapping):
                record.args = {k: _redact_arg(v) for k, v in record.args.items()}
            elif isinstance(record.args, tuple):
                record.args = tuple(_redact_arg(a) for a in record.args)
        return True


def install_log_redaction() -> None:
    """Attach :class:`ApiKeyLogFilter` to every logger httpx/httpcore emit on (idempotent)."""
    for name in REDACTED_LOGGERS:
        lg = logging.getLogger(name)
        if not any(isinstance(f, ApiKeyLogFilter) for f in lg.filters):
            lg.addFilter(ApiKeyLogFilter())


def sanitize_httpx_error(exc: BaseException) -> None:
    """Redact the key from an httpx exception's args and request URL, in place."""
    if exc.args:
        exc.args = tuple(redact(a) if isinstance(a, str) else a for a in exc.args)
    try:
        # httpx raises RuntimeError (not AttributeError) from ``.request`` when unset.
        req = getattr(exc, "request", None)
        if req is not None and getattr(req, "url", None) is not None:
            if "apikey" in req.url.params:
                req.url = req.url.copy_set_param("apikey", "REDACTED")
    except Exception:  # noqa: BLE001 — redaction must never mask the original error
        pass
