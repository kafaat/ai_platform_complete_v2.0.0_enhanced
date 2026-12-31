"""Strict operator HTTP session. Credentials are environment-only and origin-bound."""

from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

import httpx


class Refused(Exception):
    """Only local, non-sensitive messages may reach the terminal."""


def _require(condition, message="Unverified platform response"):
    if not condition:
        raise Refused(message)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value)


def _read(response):
    if response.status_code != 200:
        raise Refused(f"Platform HTTP {response.status_code}")
    body = response.json()
    _require(isinstance(body, dict))
    return body


def _origin():
    origin = os.environ.get("SAHOOL_PLATFORM_URL", "")
    url = urlsplit(origin)
    _require(
        url.scheme == "https"
        and url.hostname
        and url.username is None
        and url.path in ("", "/")
        and not url.query
        and not url.fragment
        and not any(c.isspace() or c == "\\" for c in origin),
        "Set SAHOOL_PLATFORM_URL to the trusted HTTPS platform origin",
    )
    return origin.rstrip("/")


def _client(transport=None):
    token = os.getenv("SAHOOL_OPERATOR_TOKEN", "")
    _require(_text(token), "Set SAHOOL_OPERATOR_TOKEN")
    return httpx.AsyncClient(
        base_url=_origin(),
        transport=transport,
        timeout=25,
        headers={"Authorization": f"Bearer {token}", "Cache-Control": "no-store"},
        follow_redirects=False,
        trust_env=False,
    )
