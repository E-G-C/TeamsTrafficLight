"""Named color presets and RGB→HSBK conversion for LIFX bulbs.

Implements the pure, side-effect-free color layer described in
``specs/001-teams-traffic-light/plan.md`` section 6 *Color command*
and ``specs/001-teams-traffic-light/spec.md`` section 6 *Inputs and
Configuration*. Beads task: ``teamTrafficLight-emy`` (T011).

Public surface
==============

* :data:`NAMED_COLOR_PRESETS` -- mapping from each lowercase named
  color in the spec's allowed set (``red``, ``orange``, ``yellow``,
  ``green``, ``cyan``, ``blue``, ``purple``, ``pink``) to its
  ``lifxlan`` HSBK preset (4-tuple of ints ``(hue, saturation,
  brightness, kelvin)``). The values are taken verbatim from the
  ``lifxlan`` package constants ``lifxlan.RED``,
  ``lifxlan.ORANGE`` ... so they always track the upstream library.
* :data:`DEFAULT_KELVIN` -- the color-temperature value used when
  converting an RGB triple to HSBK. 3500K matches the kelvin baked
  into the named presets above (all 8 use 3500).
* :data:`HSBK` -- type alias for the 4-tuple ``lifxlan`` accepts.
* :func:`rgb_to_hsbk` -- convert an ``(r, g, b)`` triple in
  ``[0, 255]^3`` to an :data:`HSBK` 4-tuple. Raises
  :class:`ValueError` for malformed input (wrong length,
  out-of-range component, non-numeric, non-sequence).

Design notes
============

* ``"off"`` is intentionally **not** in :data:`NAMED_COLOR_PRESETS`.
  It is a power-down command, not a color preset; routing ``"off"``
  to ``set_power("off")`` is the responsibility of
  :func:`teamtrafficlight.output.lifx_bulb.apply_color`. Keeping it
  out of the map preserves the invariant *"every value in
  ``NAMED_COLOR_PRESETS`` is a real HSBK tuple you can hand to
  ``bulb.set_color()`` directly"*.
* The module is pure: no logging, no I/O, no LIFX traffic. It can
  be imported safely from anywhere (including config validation)
  without side effects, and is trivially unit-testable.
* :class:`bool` is rejected as an RGB component even though
  ``bool`` is a subclass of :class:`int` in Python. Silently
  accepting ``True``/``False`` as 1/0 would mask malformed configs.
* The HSV→HSBK math uses standard textbook HSV (hue in degrees
  ``[0, 360)``, saturation/value in ``[0, 1]``) and then scales to
  ``lifxlan``'s uint16 wire ranges. Hue is circular -- 0 and 65535
  both represent red. Pure red ``(255, 0, 0)`` therefore yields
  ``hue == 0`` from this function even though ``lifxlan.RED`` uses
  ``hue == 65535``; both are correct.
"""

from __future__ import annotations

from typing import Final

import lifxlan

__all__ = [
    "DEFAULT_KELVIN",
    "HSBK",
    "NAMED_COLOR_PRESETS",
    "rgb_to_hsbk",
]


#: Type alias for the 4-tuple ``lifxlan`` accepts in ``Light.set_color``:
#: ``(hue, saturation, brightness, kelvin)`` with hue/sat/bri uint16-ranged.
type HSBK = tuple[int, int, int, int]


#: Default color temperature for RGB→HSBK conversion (Kelvin).
#:
#: 3500 K is the kelvin baked into the ``lifxlan`` named presets
#: (``RED``, ``ORANGE``, ``YELLOW``, ``GREEN``, ``CYAN``, ``BLUE``,
#: ``PURPLE``, ``PINK`` all ship with kelvin=3500), so RGB triples
#: render at the same color temperature the named colors do.
DEFAULT_KELVIN: Final[int] = 3500


def _coerce_preset(raw: object, name: str) -> HSBK:
    """Convert a ``lifxlan.<NAME>`` list constant into an :data:`HSBK` tuple.

    ``lifxlan`` ships its color constants as plain mutable lists like
    ``[65535, 65535, 65535, 3500]``. Converting once at import time to
    a 4-tuple of ``int`` gives us an immutable, fully-typed value to
    store in :data:`NAMED_COLOR_PRESETS`. The ``name`` argument is
    only used for the error message if the upstream library ever
    changes shape -- failing loudly at import is preferable to
    silently sending malformed HSBK to a bulb at runtime.
    """
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        raise RuntimeError(
            f"lifxlan.{name} has unexpected shape {raw!r}; "
            "expected a 4-element list/tuple of ints"
        )
    h, s, b, k = raw
    return (int(h), int(s), int(b), int(k))


#: Mapping from named color (lowercase) to its ``lifxlan`` preset HSBK 4-tuple.
#:
#: Coverage is exactly the 8 named colors documented in
#: ``spec.md`` section 6 and ``plan.md`` section 6. Each value mirrors
#: the corresponding ``lifxlan.<NAME>`` constant verbatim (converted
#: from the library's mutable ``list`` to an immutable tuple of
#: ``int`` at import time).
#:
#: ``"off"`` is **not** in this map on purpose -- it is a power-down
#: command, not a color. See :mod:`teamtrafficlight.output.lifx_bulb`
#: for the ``"off"`` routing rule.
NAMED_COLOR_PRESETS: Final[dict[str, HSBK]] = {
    "red": _coerce_preset(lifxlan.RED, "RED"),
    "orange": _coerce_preset(lifxlan.ORANGE, "ORANGE"),
    "yellow": _coerce_preset(lifxlan.YELLOW, "YELLOW"),
    "green": _coerce_preset(lifxlan.GREEN, "GREEN"),
    "cyan": _coerce_preset(lifxlan.CYAN, "CYAN"),
    "blue": _coerce_preset(lifxlan.BLUE, "BLUE"),
    "purple": _coerce_preset(lifxlan.PURPLE, "PURPLE"),
    "pink": _coerce_preset(lifxlan.PINK, "PINK"),
}


def rgb_to_hsbk(rgb: object, *, kelvin: int = DEFAULT_KELVIN) -> HSBK:
    """Convert an ``(r, g, b)`` triple in ``[0, 255]^3`` to :data:`HSBK`.

    Parameters
    ----------
    rgb:
        A :class:`list` or :class:`tuple` of exactly three integers
        in ``[0, 255]``. ``bool`` is rejected as non-numeric.
    kelvin:
        Color temperature for the resulting HSBK 4-tuple. Defaults
        to :data:`DEFAULT_KELVIN` (3500 K), matching the named
        presets in :data:`NAMED_COLOR_PRESETS`.

    Returns
    -------
    HSBK:
        A 4-tuple ``(hue, saturation, brightness, kelvin)`` with
        ``hue``, ``saturation``, ``brightness`` each in
        ``[0, 65535]`` (``lifxlan``'s uint16 wire range).

    Raises
    ------
    ValueError:
        ``rgb`` is not a ``list``/``tuple``; its length is not 3; a
        component is not an ``int`` (or is a ``bool``); a component
        is outside ``[0, 255]``. The error message always names the
        offending value so config validation upstream has a stable
        seam to test against.

    Notes
    -----
    Hue is circular: ``0`` and ``65535`` both represent red. Pure
    red ``(255, 0, 0)`` therefore yields ``hue == 0`` from this
    function even though ``lifxlan.RED`` uses ``hue == 65535``. Both
    are correct; the difference is purely the wrap-around choice and
    visually identical on the bulb.
    """
    if not isinstance(rgb, (list, tuple)):
        raise ValueError(
            "RGB triple must be a list or tuple of 3 ints, got "
            f"{type(rgb).__name__}"
        )
    if len(rgb) != 3:
        raise ValueError(
            f"RGB triple must have exactly 3 components, got {len(rgb)}"
        )

    for index, component in enumerate(rgb):
        # bool is a subclass of int -- treat True/False as malformed
        # input rather than silently coercing them to 1/0.
        if isinstance(component, bool) or not isinstance(component, int):
            raise ValueError(
                f"RGB component {index} must be an int in [0, 255], "
                f"got {component!r} of type {type(component).__name__}"
            )
        if not 0 <= component <= 255:
            raise ValueError(
                f"RGB component {index} must be in [0, 255], got {component}"
            )

    r, g, b = rgb
    # Standard HSV conversion: V = max(channels), S = delta / V (0 when V == 0),
    # H derived from the dominant channel. Output is then scaled from the
    # conventional [0, 1] / [0, 360°) ranges to lifxlan's uint16 wire range.
    r_f = r / 255.0
    g_f = g / 255.0
    b_f = b / 255.0
    cmax = max(r_f, g_f, b_f)
    cmin = min(r_f, g_f, b_f)
    delta = cmax - cmin

    if delta == 0:
        hue_deg = 0.0
    elif cmax == r_f:
        hue_deg = 60.0 * (((g_f - b_f) / delta) % 6)
    elif cmax == g_f:
        hue_deg = 60.0 * (((b_f - r_f) / delta) + 2)
    else:  # cmax == b_f
        hue_deg = 60.0 * (((r_f - g_f) / delta) + 4)

    saturation = 0.0 if cmax == 0 else delta / cmax
    brightness = cmax

    hue_u16 = int(round((hue_deg / 360.0) * 65535)) % 65536
    sat_u16 = max(0, min(65535, int(round(saturation * 65535))))
    bri_u16 = max(0, min(65535, int(round(brightness * 65535))))

    return (hue_u16, sat_u16, bri_u16, kelvin)
