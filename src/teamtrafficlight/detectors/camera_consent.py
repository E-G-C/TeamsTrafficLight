"""Windows ``CapabilityAccessManager`` ConsentStore reader for Teams.

Implements section 4.3 of ``specs/001-teams-traffic-light/plan.md``:
read the per-user webcam ConsentStore entry that Windows maintains
for ``Teams.exe`` and decide whether Teams currently holds the
camera. The state engine calls this only when the Teams log
detector says we are in a call (with a short grace window) so the
registry traffic stays minimal; that gating logic lives in a later
task (T009/T012), not here.

Public surface
==============

* :data:`CONSENT_STORE_ROOT_SUBKEY` -- the fixed ``NonPackaged``
  subkey root under ``HKEY_CURRENT_USER``.
* :data:`PACKAGED_CONSENT_ROOT_SUBKEY` -- the packaged-app webcam
  ConsentStore root used by New Teams package identities.
* :data:`TEAMS_EXE_PATH_TEMPLATE` -- the classic-Teams executable
  path template, formatted with the resolved username and then
  ``\\`` -> ``#`` encoded to form the ConsentStore leaf.
* :func:`get_teams_username` -- ``os.getlogin()`` with a defensive
  ``%USERNAME%`` env-var fallback. Never raises; returns the
  literal ``"unknown"`` if both sources fail.
* :func:`build_consent_subkey` -- pure helper that produces the
  encoded ConsentStore subkey for a given username. Exposed so
  tests can assert the exact path string.
* :func:`is_camera_in_use_by_teams` -- the boolean probe. Returns
  ``True`` iff ``LastUsedTimeStop == 0`` on a classic Teams or known
  New Teams packaged ConsentStore entry; ``False`` in every other case
  (missing key, missing value, non-zero timestamp, registry error).

Design notes
============

* ``winreg`` is a Windows-only stdlib module. To keep the test
  suite cross-platform, the import is guarded and the module-level
  reference becomes ``None`` on non-Windows. Tests monkeypatch the
  module attribute with a stand-in. Real non-Windows runtime calls
  raise :class:`RuntimeError` with a clear message; production
  deployment is Windows-only per plan section 1, so this guard
  exists for dev/test convenience.
* The "subkey absent" path returns ``False`` and logs a one-shot
  DEBUG message. A module-level flag suppresses repeat logs for
  the process lifetime, which matches the plan's "log once" intent
  for missing detector preconditions. The flag is intentionally
  process-scoped; no reset hook is provided.
* Any other ``OSError`` from ``winreg`` (e.g. ``PermissionError``)
  is logged at WARNING and the function returns ``False`` so the
  state engine never crashes on a registry hiccup. "Camera off" is
  the safe default per plan section 9.
* ``LastUsedTimeStop`` is a ``REG_QWORD``/FILETIME. The value
  semantics come from Windows' Capability Access Manager: ``0``
  means the capability is currently held; any non-zero value is
  the FILETIME at which the capability was released.
"""

from __future__ import annotations

import logging
import os
from typing import Final

try:  # Windows-only stdlib module; tests monkeypatch this attribute.
    import winreg  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - exercised on non-Windows CI
    winreg = None  # type: ignore[assignment]

__all__ = [
    "CONSENT_STORE_ROOT_SUBKEY",
    "PACKAGED_CONSENT_ROOT_SUBKEY",
    "TEAMS_EXE_PATH_TEMPLATE",
    "NEW_TEAMS_PACKAGE_FAMILY_NAMES",
    "build_consent_subkey",
    "get_teams_username",
    "is_camera_in_use_by_teams",
]

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)

#: Root of the per-user Capability Access Manager ConsentStore for
#: non-packaged (classic Win32) webcam consumers. Joined with the
#: encoded Teams executable path via a single backslash.
CONSENT_STORE_ROOT_SUBKEY: Final[str] = (
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager"
    r"\ConsentStore\webcam\NonPackaged"
)

#: Root of the per-user Capability Access Manager ConsentStore for
#: packaged (MSIX/UWP) webcam consumers. New Teams records camera use
#: under a package-family-name leaf here rather than the classic
#: ``NonPackaged\...Teams.exe`` path.
PACKAGED_CONSENT_ROOT_SUBKEY: Final[str] = (
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager"
    r"\ConsentStore\webcam"
)

#: Narrow package-family names used by New Teams. This deliberately does
#: not match arbitrary packaged apps under ConsentStore.
NEW_TEAMS_PACKAGE_FAMILY_NAMES: Final[tuple[str, ...]] = (
    "MSTeams_8wekyb3d8bbwe",
    "MicrosoftTeams_8wekyb3d8bbwe",
)

#: Classic-Teams executable path template. Format with ``username=`` then
#: replace ``\`` with ``#`` to form the ConsentStore leaf.
TEAMS_EXE_PATH_TEMPLATE: Final[str] = (
    r"C:\Users\{username}\AppData\Local\Microsoft\Teams\current\Teams.exe"
)

#: Name of the ``REG_QWORD`` value the Capability Access Manager
#: writes when a consumer releases the webcam. ``0`` means the
#: consumer currently holds the capability; any non-zero value is
#: the FILETIME at which it was released.
_LAST_USED_TIME_STOP_VALUE: Final[str] = "LastUsedTimeStop"

#: One-shot DEBUG log guard for the "subkey absent" case. Process
#: lifetime is fine; no reset hook is provided.
_missing_subkey_logged: bool = False


def get_teams_username() -> str:
    """Return the username used to build the ConsentStore subkey.

    Prefers :func:`os.getlogin` (matches the active interactive
    session on Windows). Falls back to the ``USERNAME`` environment
    variable if ``os.getlogin`` raises :class:`OSError` -- this
    happens in detached sessions and some test runners where stdin
    is not a tty.

    If both sources fail, returns the literal ``"unknown"`` so the
    caller still gets a well-formed (but obviously bogus) subkey
    rather than an exception. The downstream ConsentStore lookup
    will then miss and the detector will return ``False``, which is
    the safe default.

    This helper never raises.
    """
    try:
        name = os.getlogin()
    except OSError:
        name = ""
    if name:
        return name
    env_name = os.environ.get("USERNAME") or ""
    if env_name:
        return env_name
    return "unknown"


def build_consent_subkey(username: str) -> str:
    """Build the encoded ConsentStore subkey for ``username``'s Teams.exe.

    Pure: just formats :data:`TEAMS_EXE_PATH_TEMPLATE` with the
    given ``username`` and replaces every ``\\`` with ``#``. The
    result is the leaf segment that lives under
    :data:`CONSENT_STORE_ROOT_SUBKEY`.

    No escaping is applied to the username -- it appears verbatim
    in the encoded path. This matches the on-disk fact about how
    Windows stores ConsentStore subkeys (the encoded form is a
    direct character-substitution of the original NT path).
    """
    teams_path = TEAMS_EXE_PATH_TEMPLATE.format(username=username)
    return teams_path.replace("\\", "#")


def _full_consent_subkey(username: str) -> str:
    """Join the classic ConsentStore root and the encoded Teams leaf.

    Single backslash separator; this is the classic Teams string the code
    hands to :func:`winreg.OpenKey`. Tests can capture the argument
    to assert the exact path.
    """
    return CONSENT_STORE_ROOT_SUBKEY + "\\" + build_consent_subkey(username)


def _packaged_consent_subkeys() -> tuple[str, ...]:
    """Return the known New Teams packaged ConsentStore subkeys."""
    return tuple(
        PACKAGED_CONSENT_ROOT_SUBKEY + "\\" + package_family_name
        for package_family_name in NEW_TEAMS_PACKAGE_FAMILY_NAMES
    )


def _query_camera_entry(full_subkey: str) -> tuple[bool, bool]:
    """Return ``(entry_seen, camera_in_use)`` for one ConsentStore entry."""
    assert winreg is not None

    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, full_subkey)
    except FileNotFoundError:
        return False, False
    except OSError as exc:
        # PermissionError and any other registry hiccup. Camera "off"
        # is the safe default; surface the exception for operators.
        _LOGGER.warning(
            "ConsentStore OpenKey failed (%s); treating camera as off: %s",
            full_subkey,
            exc,
        )
        return True, False

    try:
        try:
            value, _value_type = winreg.QueryValueEx(
                key, _LAST_USED_TIME_STOP_VALUE
            )
        except FileNotFoundError:
            # Subkey exists but the value name is missing -- the
            # Capability Access Manager has not written a stop
            # timestamp yet. Treat as "not currently held": we have
            # no positive signal that Teams owns the camera.
            _LOGGER.warning(
                "ConsentStore subkey present but %s value missing; "
                "treating camera as off",
                _LAST_USED_TIME_STOP_VALUE,
            )
            return True, False
        except OSError as exc:
            _LOGGER.warning(
                "ConsentStore QueryValueEx failed; treating camera as off: %s",
                exc,
            )
            return True, False
    finally:
        try:
            winreg.CloseKey(key)
        except (OSError, AttributeError):
            # CloseKey is best-effort; some test doubles omit it.
            pass

    return True, value == 0


def is_camera_in_use_by_teams() -> bool:
    """Return ``True`` iff Teams currently holds the webcam.

    Reads ``HKEY_CURRENT_USER\\...\\NonPackaged\\<encoded Teams
    path>\\LastUsedTimeStop``. ``0`` means the capability is held
    (camera in use); any non-zero value is the FILETIME at which
    the capability was released (camera off).

    Returns ``False`` -- the safe default per plan section 9 -- in
    every error case:

    * Subkey does not exist (Teams has never used the webcam on
      this profile). DEBUG-logged once per process lifetime.
    * The ``LastUsedTimeStop`` value name does not exist on an
      otherwise-present subkey. WARNING-logged.
    * Any other ``OSError`` from ``winreg`` (e.g. permission
      denied). WARNING-logged with the exception.

    Raises :class:`RuntimeError` only if ``winreg`` is unavailable
    at module load time (non-Windows) and has not been monkeypatched
    by tests. Production deployment is Windows-only per plan
    section 1, so this guard exists for dev/test convenience.
    """
    global _missing_subkey_logged

    if winreg is None:
        raise RuntimeError("winreg unavailable on this platform")

    username = get_teams_username()
    candidate_subkeys = (
        _full_consent_subkey(username),
        *_packaged_consent_subkeys(),
    )

    saw_entry = False
    for full_subkey in candidate_subkeys:
        entry_seen, camera_in_use = _query_camera_entry(full_subkey)
        saw_entry = saw_entry or entry_seen
        if camera_in_use:
            return True

    if not saw_entry and not _missing_subkey_logged:
        _LOGGER.debug("no ConsentStore record for Teams.exe yet")
        _missing_subkey_logged = True
    return False
