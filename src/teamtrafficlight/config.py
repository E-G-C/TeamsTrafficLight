"""Configuration loader and validator for ``teamtrafficlight``.

This module implements the TOML loader, the four-step discovery order, and
the schema validation rules defined in
``specs/001-teams-traffic-light/plan.md`` sections 3.1 through 3.3.

Public surface:

* :class:`ConfigError` -- single exception raised for any validation or
  discovery failure. Message always names the offending key/value and the
  rule violated.
* :class:`Condition` -- one validated ``[[conditions]]`` entry.
* :class:`ConfigResult` -- the typed result returned by :func:`load_config`.
* :func:`discover_config_path` -- pure path resolution implementing the
  four-step discovery order from plan section 3.1.
* :func:`load_config` -- discover, read with :mod:`tomllib`, validate, and
  return a :class:`ConfigResult`.

The module is stdlib-only (parsing via :mod:`tomllib`). It performs no I/O
beyond reading the resolved config file and probing the candidate paths.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

__all__ = [
    "ConfigError",
    "Condition",
    "ConfigResult",
    "discover_config_path",
    "load_config",
]


# ---------------------------------------------------------------------------
# Vocabularies (plan.md sec. 3.2 / 3.3)
# ---------------------------------------------------------------------------

#: Canonical Teams presence tokens recognised by the desktop client (spec FR-1).
PRESENCE_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "Available",
        "Busy",
        "Away",
        "BeRightBack",
        "DoNotDisturb",
        "Offline",
        "Focusing",
        "Presenting",
        "InAMeeting",
        "OnThePhone",
    }
)

#: Allowed ``presence`` values: the 10 canonical tokens plus the wildcard.
_ALLOWED_PRESENCE: Final[frozenset[str]] = PRESENCE_TOKENS | {"*"}

#: Allowed ``in_call`` values.
_ALLOWED_IN_CALL: Final[frozenset[str]] = frozenset({"yes", "no", "any"})

#: Allowed ``camera`` values.
_ALLOWED_CAMERA: Final[frozenset[str]] = frozenset({"on", "off", "any"})

#: Allowed named colors. Lowercase canonical form.
NAMED_COLORS: Final[frozenset[str]] = frozenset(
    {"red", "orange", "yellow", "green", "cyan", "blue", "purple", "pink", "off"}
)

#: Default polling cadence when ``poll_interval_seconds`` is omitted.
DEFAULT_POLL_INTERVAL_SECONDS: Final[int] = 5

#: Name of the packaged-default example file at the repo root.
_EXAMPLE_FILENAME: Final[str] = "config.toml.example"

#: Subdirectory under ``%APPDATA%`` where a user-level config may live.
_APPDATA_SUBDIR: Final[str] = "teamTrafficLight"


# ---------------------------------------------------------------------------
# Error type
# ---------------------------------------------------------------------------


class ConfigError(Exception):
    """Raised when a configuration cannot be discovered, parsed, or validated.

    Messages are human-readable and always name the offending key, value, and
    the rule that was violated, so the user can fix the file without reading
    source.
    """


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------

#: A validated color value -- either a lowercased named color (including the
#: literal ``"off"``) or an RGB triple of ints in ``[0, 255]``.
Color = str | tuple[int, int, int]


@dataclass(frozen=True)
class Condition:
    """One validated ``[[conditions]]`` entry from the config file.

    Attributes mirror the schema in ``plan.md`` section 3.2. ``color`` is the
    discriminated union :data:`Color`: a lowercase string for named colors
    (including ``"off"``) or a ``(r, g, b)`` tuple for raw RGB.
    """

    name: str
    presence: str
    in_call: str
    camera: str
    color: Color


@dataclass(frozen=True)
class ConfigResult:
    """The fully validated configuration returned by :func:`load_config`.

    ``path`` is the resolved source file (so the CLI can log it). ``bulb_label``
    and ``bulb_mac`` are both optional; if both are set, label takes precedence
    at bulb-selection time (the selection logic itself lives in a later task).
    """

    path: Path
    poll_interval_seconds: int
    bulb_label: str | None
    bulb_mac: str | None
    conditions: list[Condition] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Discovery (plan.md sec. 3.1)
# ---------------------------------------------------------------------------


def _packaged_default_path() -> Path | None:
    """Locate the packaged default config (``config.toml.example``).

    For v1 the example file lives at the repo root and the package runs from
    an editable / source install, so we resolve relative to ``__file__``:
    ``src/teamtrafficlight/config.py`` -> ``src/teamtrafficlight`` ->
    ``src`` -> repo root. When packaging is sorted out (importlib.resources
    or similar), this is the function that needs updating; the rest of the
    discovery flow does not change.

    Returns ``None`` if the example file cannot be located. The caller is
    responsible for raising a :class:`ConfigError` in that case.
    """
    candidate = Path(__file__).resolve().parents[2] / _EXAMPLE_FILENAME
    if candidate.is_file():
        return candidate
    return None


def _appdata_config_path() -> Path | None:
    """Return ``%APPDATA%/teamTrafficLight/config.toml`` if ``%APPDATA%`` is set.

    Reads ``APPDATA`` from :data:`os.environ` so the function is testable on
    any OS via ``monkeypatch.setenv``. Returns ``None`` when the variable is
    not set, which is the normal case on non-Windows hosts.
    """
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    return Path(appdata) / _APPDATA_SUBDIR / "config.toml"


def discover_config_path(explicit: Path | None = None) -> Path:
    """Return the resolved config-file path, per plan.md section 3.1.

    Order:

    1. ``explicit`` -- the path passed via ``--config`` on the CLI. When set,
       it must exist; an explicit but missing path is a user error and raises
       :class:`ConfigError` rather than silently falling through.
    2. ``./config.toml`` in the current working directory.
    3. ``%APPDATA%/teamTrafficLight/config.toml``.
    4. The packaged default (``config.toml.example`` shipped with the source
       tree for v1).

    Raises :class:`ConfigError` if no candidate path resolves to an existing
    file. In practice the packaged default always exists, so this is a
    defensive fallback only.
    """
    if explicit is not None:
        explicit_path = Path(explicit)
        if not explicit_path.is_file():
            raise ConfigError(
                f"Config file specified via --config does not exist: {explicit_path}"
            )
        return explicit_path

    cwd_config = Path.cwd() / "config.toml"
    if cwd_config.is_file():
        return cwd_config

    appdata_config = _appdata_config_path()
    if appdata_config is not None and appdata_config.is_file():
        return appdata_config

    packaged = _packaged_default_path()
    if packaged is not None:
        return packaged

    raise ConfigError(
        "No config file found. Looked at: ./config.toml, "
        "%APPDATA%/teamTrafficLight/config.toml, and the packaged default "
        f"({_EXAMPLE_FILENAME}). Provide one or pass --config <path>."
    )


# ---------------------------------------------------------------------------
# Parsing + validation entry point
# ---------------------------------------------------------------------------


def load_config(explicit: Path | None = None) -> ConfigResult:
    """Discover, parse, and validate the config file.

    Parameters
    ----------
    explicit:
        Optional explicit path (from the ``--config`` CLI flag). When set,
        it overrides the discovery order and must exist.

    Returns
    -------
    ConfigResult
        The fully validated result, with the resolved source path in
        ``ConfigResult.path``.

    Raises
    ------
    ConfigError
        If discovery, TOML parsing, or schema validation fails. Messages name
        the offending key/value and the rule violated.
    """
    path = discover_config_path(explicit)

    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except OSError as exc:
        raise ConfigError(f"Could not read config file {path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Could not parse TOML in {path}: {exc}") from exc

    if not isinstance(data, dict):
        # tomllib always returns a dict at the top level, but be defensive.
        raise ConfigError(f"Top-level config in {path} must be a TOML table.")

    poll_interval = _validate_poll_interval(data.get("poll_interval_seconds"))
    bulb_label, bulb_mac = _validate_bulb(data.get("bulb"))
    conditions = _validate_conditions(data.get("conditions"))

    return ConfigResult(
        path=path,
        poll_interval_seconds=poll_interval,
        bulb_label=bulb_label,
        bulb_mac=bulb_mac,
        conditions=conditions,
    )


# ---------------------------------------------------------------------------
# Internal validators
# ---------------------------------------------------------------------------


def _validate_poll_interval(value: Any) -> int:
    """Validate ``poll_interval_seconds``.

    Rules (plan.md sec. 3.2): integer, ``>= 1``, default ``5`` when omitted.
    Booleans are rejected explicitly because Python treats ``bool`` as a
    subclass of ``int``, which would otherwise let ``poll_interval_seconds =
    true`` slip through as the integer ``1``.
    """
    if value is None:
        return DEFAULT_POLL_INTERVAL_SECONDS
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(
            "poll_interval_seconds must be an integer >= 1, "
            f"got {value!r} ({type(value).__name__})."
        )
    if value < 1:
        raise ConfigError(
            f"poll_interval_seconds must be >= 1, got {value}."
        )
    return value


def _validate_bulb(value: Any) -> tuple[str | None, str | None]:
    """Validate the optional ``[bulb]`` table.

    Both ``label`` and ``mac`` are optional strings. When both are set, label
    wins at selection time -- that decision is enforced in the bulb selector
    in a later task. The validator here just type-checks the fields.
    """
    if value is None:
        return None, None
    if not isinstance(value, dict):
        raise ConfigError(
            f"[bulb] must be a TOML table, got {type(value).__name__}."
        )

    label = value.get("label")
    if label is not None and not isinstance(label, str):
        raise ConfigError(
            f"bulb.label must be a string when set, got {label!r} "
            f"({type(label).__name__})."
        )

    mac = value.get("mac")
    if mac is not None and not isinstance(mac, str):
        raise ConfigError(
            f"bulb.mac must be a string when set, got {mac!r} "
            f"({type(mac).__name__})."
        )

    return label, mac


def _validate_conditions(value: Any) -> list[Condition]:
    """Validate the ``[[conditions]]`` array of tables.

    Rules (plan.md sec. 3.3): at least one entry; file order is match order
    (preserved by ``tomllib``); each entry must pass
    :func:`_validate_condition`.
    """
    if value is None:
        raise ConfigError(
            "At least one [[conditions]] entry is required; none were found."
        )
    if not isinstance(value, list):
        raise ConfigError(
            "[[conditions]] must be a TOML array of tables, got "
            f"{type(value).__name__}."
        )
    if len(value) == 0:
        raise ConfigError(
            "At least one [[conditions]] entry is required; the array is empty."
        )

    out: list[Condition] = []
    for index, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise ConfigError(
                f"conditions[{index}] must be a TOML table, got "
                f"{type(entry).__name__}."
            )
        out.append(_validate_condition(entry, index))
    return out


def _validate_condition(entry: dict[str, Any], index: int) -> Condition:
    """Validate a single ``[[conditions]]`` entry."""
    name = entry.get("name")
    if name is None:
        raise ConfigError(
            f"conditions[{index}] is missing required field 'name'."
        )
    if not isinstance(name, str) or not name.strip():
        raise ConfigError(
            f"conditions[{index}].name must be a non-empty string, got {name!r}."
        )

    label = f"conditions[{index}] ({name!r})"

    presence = entry.get("presence")
    if presence is None:
        raise ConfigError(f"{label} is missing required field 'presence'.")
    if not isinstance(presence, str) or presence not in _ALLOWED_PRESENCE:
        allowed = ", ".join(sorted(_ALLOWED_PRESENCE))
        raise ConfigError(
            f"{label}.presence must be one of [{allowed}], got {presence!r}."
        )

    in_call = entry.get("in_call")
    if in_call is None:
        raise ConfigError(f"{label} is missing required field 'in_call'.")
    if not isinstance(in_call, str) or in_call not in _ALLOWED_IN_CALL:
        allowed = ", ".join(sorted(_ALLOWED_IN_CALL))
        raise ConfigError(
            f"{label}.in_call must be one of [{allowed}], got {in_call!r}."
        )

    camera = entry.get("camera")
    if camera is None:
        raise ConfigError(f"{label} is missing required field 'camera'.")
    if not isinstance(camera, str) or camera not in _ALLOWED_CAMERA:
        allowed = ", ".join(sorted(_ALLOWED_CAMERA))
        raise ConfigError(
            f"{label}.camera must be one of [{allowed}], got {camera!r}."
        )

    raw_color = entry.get("color")
    if raw_color is None:
        raise ConfigError(f"{label} is missing required field 'color'.")
    color = _validate_color(raw_color, label)

    return Condition(
        name=name,
        presence=presence,
        in_call=in_call,
        camera=camera,
        color=color,
    )


def _validate_color(value: Any, label: str) -> Color:
    """Validate a ``color`` value -- named color or RGB triple.

    Named colors are case-insensitive; the returned value is always
    lowercase. RGB triples must be exactly three integers in ``[0, 255]``;
    booleans are rejected explicitly (see :func:`_validate_poll_interval`).
    """
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized not in NAMED_COLORS:
            allowed = ", ".join(sorted(NAMED_COLORS))
            raise ConfigError(
                f"{label}.color must be one of [{allowed}] or an [r,g,b] "
                f"array, got {value!r}."
            )
        return normalized

    if isinstance(value, list):
        if len(value) != 3:
            raise ConfigError(
                f"{label}.color RGB triple must have exactly 3 elements, "
                f"got {len(value)}: {value!r}."
            )
        rgb: list[int] = []
        for channel_index, channel in enumerate(value):
            channel_name = ("r", "g", "b")[channel_index]
            if isinstance(channel, bool) or not isinstance(channel, int):
                raise ConfigError(
                    f"{label}.color[{channel_index}] ({channel_name}) must be "
                    f"an integer in [0, 255], got {channel!r} "
                    f"({type(channel).__name__})."
                )
            if channel < 0 or channel > 255:
                raise ConfigError(
                    f"{label}.color[{channel_index}] ({channel_name}) must be "
                    f"in [0, 255], got {channel}."
                )
            rgb.append(channel)
        return (rgb[0], rgb[1], rgb[2])

    raise ConfigError(
        f"{label}.color must be a named color string or an [r,g,b] array, "
        f"got {value!r} ({type(value).__name__})."
    )
