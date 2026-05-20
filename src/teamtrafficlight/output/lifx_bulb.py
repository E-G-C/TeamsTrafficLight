"""LIFX bulb discovery, selection, and color command.

Implements the *Discovery + selection*, *Color command*, and
*Unreachable behavior* sub-sections of
``specs/001-teams-traffic-light/plan.md`` section 6. The
*Transition throttling* and *Original-state restore* responsibilities
remain out of scope for this module; they belong to T012
(orchestrator).

T010 (Beads ``teamTrafficLight-jrd``) contributed
:class:`BulbUnavailableError`, :func:`discover_bulbs`,
:func:`select_bulb`, and :func:`select_configured_bulb`.

T011 (Beads ``teamTrafficLight-emy``) adds :func:`apply_color` plus
the log-and-continue posture for LAN errors raised by
``set_power``/``set_color``. The named-color preset map and the
RGB→HSBK converter live in :mod:`teamtrafficlight.colors` (pure;
no I/O).

Public surface
==============

* :class:`BulbUnavailableError` -- single exception raised when no
  bulb can be discovered or when discovery itself fails on the
  network boundary. The orchestrator (T012) catches this at
  startup to emit a clear "no LIFX bulb found" error.
* :func:`discover_bulbs` -- thin wrapper around
  ``LifxLAN().get_lights()`` that turns library-level discovery
  failures into :class:`BulbUnavailableError`.
* :func:`select_bulb` -- pure 3-branch selector (label match wins,
  then MAC match, then first device). Logs the selection at INFO.
* :func:`select_configured_bulb` -- convenience that combines
  :func:`discover_bulbs` and :func:`select_bulb` for the
  orchestrator startup path.
* :func:`apply_color` -- 3-branch color command: ``"off"`` powers
  the bulb off, a named color string is looked up against
  :data:`teamtrafficlight.colors.NAMED_COLOR_PRESETS`, and an
  ``(r, g, b)`` triple is converted via
  :func:`teamtrafficlight.colors.rgb_to_hsbk`. Every ``set_power``
  / ``set_color`` call is individually wrapped in a try/except for
  :class:`lifxlan.errors.WorkflowException`; LAN failures log a
  WARNING with the bulb label and the failed operation, and do not
  raise. ``ValueError`` from input validation always propagates;
  ``KeyboardInterrupt`` / ``SystemExit`` always propagate.

Design notes
============

* ``lifxlan.LifxLAN`` is captured at module import as
  :data:`_LifxLAN` so tests can monkeypatch the attribute and never
  touch the LAN. This mirrors the pattern T008 used for ``winreg``
  in :mod:`teamtrafficlight.detectors.camera_consent`.
* At the discovery boundary we catch :class:`Exception` broadly
  and re-raise as :class:`BulbUnavailableError` with the original
  preserved as ``__cause__``. The ``lifxlan`` library exposes
  :class:`lifxlan.errors.WorkflowException` for protocol-level
  problems, but socket-level issues surface as :class:`OSError`,
  and some sites have reported plain :class:`RuntimeError` or
  :class:`AttributeError` from third-party network paths. Rather
  than enumerate a moving target, the boundary funnels everything
  into a single domain error and preserves the cause for
  operators. Any ``KeyboardInterrupt`` / ``SystemExit`` propagates
  unchanged because those derive from :class:`BaseException`, not
  :class:`Exception`.
* The :func:`apply_color` LAN-error wrapper catches only
  :class:`lifxlan.errors.WorkflowException`. That is what the
  installed ``lifxlan`` (1.2.9) actually raises on socket timeouts
  and protocol failures: see ``lifxlan/device.py`` lines 553-664,
  where socket errors are normalized into ``WorkflowException``
  before being surfaced. ``lifxlan.errors.InvalidParameterException``
  exists but is for caller misuse (out-of-range hue, etc.), not LAN
  failure, and is intentionally not swallowed -- a programming bug
  in our HSBK conversion should surface as a test failure, not a
  silent warning at runtime.
* :func:`select_bulb` is pure: no network I/O, no construction of
  ``LifxLAN`` instances. It only logs the chosen bulb. Tests pass
  synthetic lists of :class:`unittest.mock.Mock` objects with
  ``.get_label()`` and ``.get_mac_addr()`` configured.
* :func:`_normalize_mac` lowercases the MAC and strips both ``:``
  and ``-`` separators so the configured MAC can be written in any
  common shape without forcing the user to match the exact wire
  format that ``lifxlan`` returns.
"""

from __future__ import annotations

import logging
from typing import Any, Final

from lifxlan import LifxLAN as _LifxLAN
from lifxlan.errors import WorkflowException

from ..colors import HSBK, NAMED_COLOR_PRESETS, rgb_to_hsbk

__all__ = [
    "BulbUnavailableError",
    "apply_color",
    "discover_bulbs",
    "select_bulb",
    "select_configured_bulb",
]

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)


class BulbUnavailableError(RuntimeError):
    """Raised when no LIFX bulb can be selected.

    Covers two distinct startup failure modes:

    * Discovery raised at the network boundary (any exception from
      ``LifxLAN().get_lights()`` is wrapped here with the original
      preserved as ``__cause__``).
    * Discovery succeeded but returned an empty device list.

    The orchestrator (T012) catches this at startup to emit a
    clear "no LIFX bulb found" error and decide whether to exit or
    retry. For T010 we only expose the type.
    """


def _normalize_mac(mac: str | None) -> str | None:
    """Lowercase ``mac`` and strip ``:`` / ``-`` separators.

    Returns ``None`` unchanged. Returns the empty string for an
    input that contains only separators -- callers should treat an
    empty normalized value the same way they would treat ``None``
    (do not attempt a MAC match). Whitespace is *not* stripped;
    config validation upstream is responsible for trimming.
    """
    if mac is None:
        return None
    return mac.replace(":", "").replace("-", "").lower()


def discover_bulbs() -> list[Any]:
    """Discover LIFX bulbs on the LAN.

    Thin wrapper around ``LifxLAN().get_lights()``. Returns the
    raw list of ``Light``-like objects exposed by ``lifxlan``; this
    function intentionally does *not* introspect them. Selection
    happens in :func:`select_bulb`.

    Any exception raised during construction or discovery is
    wrapped in :class:`BulbUnavailableError`. The original
    exception is preserved as ``__cause__`` so operators can see
    what actually went wrong. ``KeyboardInterrupt`` and
    ``SystemExit`` propagate unchanged.
    """
    try:
        lan = _LifxLAN()
        return list(lan.get_lights())
    except Exception as exc:  # noqa: BLE001 -- documented boundary
        raise BulbUnavailableError(
            f"LIFX bulb discovery failed: {exc}"
        ) from exc


def select_bulb(
    bulbs: list[Any],
    *,
    label: str | None = None,
    mac: str | None = None,
) -> Any:
    """Pick one bulb from ``bulbs`` per the plan §6 rules.

    Branches, in priority order:

    1. **Label match.** First bulb whose ``get_label()`` equals
       ``label`` (exact string match). ``label=None`` skips this
       branch.
    2. **MAC match.** First bulb whose normalized
       ``get_mac_addr()`` equals the normalized ``mac``. The
       normalization (case-insensitive, ignore ``:`` and ``-``)
       lets the configured MAC be written in any common shape.
       ``mac=None`` or an empty normalized value skips this
       branch.
    3. **First device.** ``bulbs[0]``.

    Raises :class:`BulbUnavailableError` when ``bulbs`` is empty.

    Logs the choice at INFO on the
    ``teamtrafficlight.output.lifx_bulb`` logger, including the
    chosen bulb's label and which branch fired.
    """
    if not bulbs:
        raise BulbUnavailableError("No LIFX bulbs found on LAN")

    # Branch 1: label match wins outright.
    if label is not None:
        for bulb in bulbs:
            if bulb.get_label() == label:
                _LOGGER.info(
                    "Selected LIFX bulb %r by label match", label
                )
                return bulb

    # Branch 2: MAC match (with separator/case normalization).
    wanted_mac = _normalize_mac(mac)
    if wanted_mac:
        for bulb in bulbs:
            if _normalize_mac(bulb.get_mac_addr()) == wanted_mac:
                _LOGGER.info(
                    "Selected LIFX bulb %r by MAC match (%s)",
                    bulb.get_label(),
                    mac,
                )
                return bulb

    # Branch 3: first device (with a clear log so operators know
    # neither preference matched).
    chosen = bulbs[0]
    if label is not None or mac is not None:
        _LOGGER.info(
            "No LIFX bulb matched label=%r mac=%r; "
            "falling back to first discovered (%r)",
            label,
            mac,
            chosen.get_label(),
        )
    else:
        _LOGGER.info(
            "Selected first discovered LIFX bulb %r "
            "(no label/mac configured)",
            chosen.get_label(),
        )
    return chosen


def select_configured_bulb(
    *,
    label: str | None = None,
    mac: str | None = None,
) -> Any:
    """Discover bulbs and apply :func:`select_bulb` rules.

    Convenience for the orchestrator (T012) startup path. Has
    side effects: network discovery via ``LifxLAN().get_lights()``
    and an INFO log line for the selection. Raises
    :class:`BulbUnavailableError` when discovery fails or returns
    no devices.
    """
    bulbs = discover_bulbs()
    return select_bulb(bulbs, label=label, mac=mac)


# ---------------------------------------------------------------------------
# Color command (T011)
# ---------------------------------------------------------------------------


def apply_color(bulb: Any, color: object) -> None:
    """Apply ``color`` to ``bulb`` per plan §6 *Color command*.

    Three branches, matching :data:`teamtrafficlight.state.ResolvedColor.color`:

    1. ``color == "off"`` (case-insensitive) -- power the bulb off
       via ``bulb.set_power("off")``. ``set_color`` is not called.
    2. **Named color string** -- looked up in
       :data:`teamtrafficlight.colors.NAMED_COLOR_PRESETS` (lowercase,
       case-insensitive match). Calls ``bulb.set_power("on")`` and
       then ``bulb.set_color(<preset HSBK>)``. An unknown name
       raises :class:`ValueError` (a programming error, not a
       transient LAN issue).
    3. ``[r, g, b]`` / ``(r, g, b)`` triple -- converted to HSBK
       via :func:`teamtrafficlight.colors.rgb_to_hsbk`, then power-
       on, then ``set_color``. Malformed input raises
       :class:`ValueError`.

    Unreachable-bulb / LAN-error posture (plan §6
    *Unreachable behavior*): each ``set_power`` / ``set_color`` call
    is wrapped individually in a try/except for
    :class:`lifxlan.errors.WorkflowException`. On a caught LAN
    failure the function logs a ``WARNING`` (logger
    ``teamtrafficlight.output.lifx_bulb``) containing the bulb's
    label (best-effort) and the failed operation, and continues
    without raising. The next successful command recovers the
    visible state.

    A failure of the initial ``set_power("on")`` aborts the operation
    -- ``set_color`` is **not** attempted, since the bulb is presumed
    unreachable. A failure of ``set_color`` after a successful
    ``set_power("on")`` is left as-is; the prior power command is
    not "undone".

    ``ValueError`` raised by this function's own validation always
    propagates -- only LAN-layer exceptions from the bulb are
    swallowed. ``KeyboardInterrupt`` and ``SystemExit`` also always
    propagate (they derive from :class:`BaseException`, not
    :class:`Exception`).
    """
    target_hsbk: HSBK

    if isinstance(color, str):
        normalized = color.lower()
        if normalized == "off":
            _safe_bulb_call(bulb, "set_power", "off")
            return
        try:
            target_hsbk = NAMED_COLOR_PRESETS[normalized]
        except KeyError:
            allowed = sorted(NAMED_COLOR_PRESETS)
            raise ValueError(
                f"Unknown named color {color!r}; expected one of "
                f"{allowed} or 'off'"
            ) from None
    elif isinstance(color, (list, tuple)):
        # rgb_to_hsbk raises ValueError on malformed input. We let
        # that propagate before touching the bulb at all.
        target_hsbk = rgb_to_hsbk(color)
    else:
        raise ValueError(
            "color must be a str (named color or 'off') or an RGB "
            f"triple, got {type(color).__name__}"
        )

    # Power-on first, then color. Abort on the first LAN failure so a
    # set_power-failed bulb is not also spammed with a set_color that
    # has no chance of landing.
    if _safe_bulb_call(bulb, "set_power", "on"):
        _safe_bulb_call(bulb, "set_color", target_hsbk)


def _safe_bulb_call(bulb: Any, method_name: str, argument: Any) -> bool:
    """Invoke ``bulb.<method_name>(argument)``, wrapping LAN errors.

    Returns ``True`` if the call returned (success path), ``False``
    if a :class:`lifxlan.errors.WorkflowException` was caught (in
    which case a WARNING was logged at the
    ``teamtrafficlight.output.lifx_bulb`` logger naming the bulb
    label, the failed method, and the argument).

    Only ``WorkflowException`` is caught. ``KeyboardInterrupt``,
    ``SystemExit``, and any other ``BaseException`` propagate
    unchanged, as does any non-LAN exception type the bulb might
    raise (including :class:`ValueError` -- a programming bug must
    not be silently swallowed by the LAN wrapper).
    """
    method = getattr(bulb, method_name)
    try:
        method(argument)
    except WorkflowException as exc:
        label = _safe_get_label(bulb)
        _LOGGER.warning(
            "LIFX bulb %r %s(%r) failed (bulb unreachable): %s",
            label,
            method_name,
            argument,
            exc,
        )
        return False
    return True


def _safe_get_label(bulb: Any) -> str:
    """Return ``bulb.get_label()`` defensively, or ``"<unknown>"``.

    ``get_label()`` itself can raise a ``WorkflowException`` (it
    polls the bulb over the LAN). When we are *already* in the
    error-logging path for a different LAN failure, refusing to log
    anything just because the label lookup also failed would lose
    operator-visible information. So this helper catches any
    :class:`Exception` and falls back to a placeholder, but never
    catches ``BaseException`` (``KeyboardInterrupt`` / ``SystemExit``
    must still propagate even from inside an error handler).
    """
    try:
        label = bulb.get_label()
    except Exception:  # noqa: BLE001 -- defensive log path, see docstring
        return "<unknown>"
    if label is None:
        return "<unknown>"
    return str(label)
