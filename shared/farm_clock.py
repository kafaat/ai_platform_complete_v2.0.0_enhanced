"""The clock of a farm: the time zone recorded for the farm itself, by its IANA name.

What a person writes for a farm (a rule's hours, its days) is read on this clock. What happened, and
how long it lasted, stays in UTC. The clock of the phone, of the server or of a setting of the
service never stands in for a farm's: without a usable name there is no clock.
"""

from __future__ import annotations

from datetime import tzinfo
from zoneinfo import ZoneInfo


def farm_zone(name: object) -> tzinfo | None:
    """The zone ``name`` stands for, or ``None``.

    Only a place (``Asia/Aden``). ``UTC``, ``localtime`` (the server's own) and ``Etc/GMT-3`` (which
    is three hours AHEAD of UTC) are files of the same folder, not the clock of any farm.
    """
    if not isinstance(name, str) or "/" not in name:
        return None
    if name.split("/")[0] in {"Etc", "posix", "right", "SystemV"}:
        return None
    try:
        return ZoneInfo(name)
    except (ValueError, OSError, LookupError):  # not a zone's name, or not a zone's file
        return None
