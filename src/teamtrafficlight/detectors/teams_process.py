"""psutil-based "is Teams running?" presence probe.

Implements section 4.2 of ``specs/001-teams-traffic-light/plan.md``: a
cheap boolean check that the state engine can call every poll cycle.
When this returns ``False``, the state engine forces presence to
``Offline`` before resolving conditions (handled in a later task).

Public surface
==============

* :data:`TEAMS_PROCESS_NAMES` -- frozenset of the three executable
  names we consider "Teams": ``teams.exe``, ``ms-teams.exe``, and
  ``msteams.exe``. Stored lowercase; callers must lowercase before
  membership-testing.
* :func:`is_teams_running` -- iterate ``psutil.process_iter(['name'])``
  and return ``True`` on the first match. Individual per-process
  ``psutil.Error`` instances (e.g. ``NoSuchProcess`` for a process
  that exited mid-iteration) are swallowed and the scan continues.
  A top-level failure from ``process_iter`` itself is logged at
  WARNING and the function returns ``False`` defensively.

Design notes
============

* The ``['name']`` ``attrs`` argument is the documented psutil fast
  path; it avoids touching expensive per-process attributes.
* Casing of the Teams executable varies between Windows builds
  (``Teams.exe`` on classic, ``ms-teams.exe`` / ``msteams.exe`` on
  new-Teams; sometimes uppercased by tooling). A lowercase compare
  against :data:`TEAMS_PROCESS_NAMES` is the portable answer.
* :class:`psutil.Error` is the documented base class for
  :class:`psutil.NoSuchProcess`, :class:`psutil.AccessDenied`, and
  :class:`psutil.ZombieProcess`. Catching the base keeps per-process
  recovery uniform without enumerating subclasses.
"""

from __future__ import annotations

import logging
from typing import Final

import psutil

__all__ = ["TEAMS_PROCESS_NAMES", "is_teams_running"]

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)

TEAMS_PROCESS_NAMES: Final[frozenset[str]] = frozenset(
    {"teams.exe", "ms-teams.exe", "msteams.exe"}
)


def is_teams_running() -> bool:
    """Return ``True`` if any Teams process is currently running.

    Short-circuits on the first match. Per-process ``psutil.Error``
    raised while reading an individual ``proc.info`` entry is
    swallowed (the process likely exited between enumeration and
    attribute access) and iteration continues. A top-level failure
    from :func:`psutil.process_iter` itself is logged at WARNING and
    the function returns ``False`` so the state engine treats Teams
    as offline rather than crashing the poll loop.
    """
    try:
        for proc in psutil.process_iter(["name"]):
            try:
                name = proc.info.get("name")
            except psutil.Error:
                # Process disappeared / access denied mid-iteration --
                # skip and keep scanning.
                continue
            if name and name.lower() in TEAMS_PROCESS_NAMES:
                return True
        return False
    except Exception as exc:  # noqa: BLE001 -- defensive top-level guard
        _LOGGER.warning(
            "psutil.process_iter failed; treating Teams as not running: %s",
            exc,
        )
        return False
