"""Tests for :mod:`teamtrafficlight.config`.

Covers (per Beads task ``teamTrafficLight-bgl``):

* Happy path -- minimal valid TOML + the shipped ``config.toml.example``
    round-trip with 11 conditions and the documented defaults.
* Each rejection rule from ``plan.md`` section 3.3.
* Discovery-order precedence (plan.md section 3.1) using ``tmp_path`` and
  ``monkeypatch.setenv("APPDATA", ...)`` so tests run on any OS without
  touching the real ``%APPDATA%``.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from teamtrafficlight.config import (
    ConfigError,
    ConfigResult,
    Condition,
    discover_config_path,
    load_config,
)


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_PATH = REPO_ROOT / "config.toml.example"


MINIMAL_TOML = """\
poll_interval_seconds = 5

[[conditions]]
name     = "available"
presence = "Available"
in_call  = "no"
camera   = "any"
color    = "green"
"""


def write_config(directory: Path, body: str, name: str = "config.toml") -> Path:
    """Write *body* to ``directory/name`` and return the resulting path."""
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _isolate_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests off the real %APPDATA% and out of the real CWD.

    Every test gets a fresh empty CWD and a fresh empty ``APPDATA`` pointing
    at the tmp path so discovery cannot accidentally pick up the developer's
    real config. Tests that need different layouts override these locally.
    """
    cwd = tmp_path / "cwd"
    appdata = tmp_path / "appdata"
    cwd.mkdir()
    appdata.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("APPDATA", str(appdata))


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_minimal_valid_config_loads(tmp_path: Path) -> None:
    """A minimal valid TOML loads into a ConfigResult with the expected shape."""
    path = write_config(tmp_path, MINIMAL_TOML, name="custom.toml")
    result = load_config(path)

    assert isinstance(result, ConfigResult)
    assert result.path == path
    assert result.poll_interval_seconds == 5
    assert result.bulb_label is None
    assert result.bulb_mac is None
    assert len(result.conditions) == 1

    condition = result.conditions[0]
    assert isinstance(condition, Condition)
    assert condition.name == "available"
    assert condition.presence == "Available"
    assert condition.in_call == "no"
    assert condition.camera == "any"
    assert condition.color == "green"


def test_default_poll_interval_when_omitted(tmp_path: Path) -> None:
    """``poll_interval_seconds`` defaults to 5 when absent."""
    body = """\
[[conditions]]
name     = "available"
presence = "Available"
in_call  = "no"
camera   = "any"
color    = "green"
"""
    path = write_config(tmp_path, body, name="x.toml")
    result = load_config(path)
    assert result.poll_interval_seconds == 5


def test_bulb_table_round_trip(tmp_path: Path) -> None:
    """When [bulb] is set, both fields are returned verbatim."""
    body = """\
[bulb]
label = "Office"
mac   = "d0:73:d5:11:22:33"

[[conditions]]
name     = "available"
presence = "Available"
in_call  = "no"
camera   = "any"
color    = "green"
"""
    path = write_config(tmp_path, body, name="x.toml")
    result = load_config(path)
    assert result.bulb_label == "Office"
    assert result.bulb_mac == "d0:73:d5:11:22:33"


def test_rgb_triple_and_case_insensitive_named_colors(tmp_path: Path) -> None:
    """Named colors normalize to lowercase; RGB triples become int tuples."""
    body = """\
[[conditions]]
name     = "named_upper"
presence = "Available"
in_call  = "any"
camera   = "any"
color    = "RED"

[[conditions]]
name     = "rgb"
presence = "Busy"
in_call  = "any"
camera   = "any"
color    = [10, 20, 255]
"""
    path = write_config(tmp_path, body, name="x.toml")
    result = load_config(path)
    assert result.conditions[0].color == "red"
    assert result.conditions[1].color == (10, 20, 255)


def test_example_file_round_trip(tmp_path: Path) -> None:
    """The shipped config.toml.example loads with the documented defaults.

    This is the v1 packaged-default round trip from the task acceptance
    criteria: 11 conditions, poll_interval == 5, first condition name is
    'presenting'.
    """
    # Copy the example out of the repo into tmp_path so we don't depend on
    # the location of the source tree under test.
    copied = tmp_path / "config.toml.example"
    shutil.copyfile(EXAMPLE_PATH, copied)

    result = load_config(copied)

    assert result.path == copied
    assert result.poll_interval_seconds == 5
    assert result.bulb_label is None
    assert result.bulb_mac is None
    assert len(result.conditions) == 11
    assert result.conditions[0].name == "presenting"
    assert result.conditions[0].presence == "Presenting"
    assert result.conditions[0].color == "red"

    camera_call = result.conditions[1]
    assert camera_call.name == "in_call_camera_on"
    assert camera_call.presence == "*"
    assert camera_call.in_call == "yes"
    assert camera_call.camera == "on"
    assert camera_call.color == "red"

    mic_only_call = result.conditions[2]
    assert mic_only_call.name == "in_call_mic_only"
    assert mic_only_call.presence == "*"
    assert mic_only_call.in_call == "yes"
    assert mic_only_call.camera == "off"
    assert mic_only_call.color == "yellow"

    # Last entry is the catch-all 'unknown' row with wildcard presence.
    assert result.conditions[-1].name == "unknown"
    assert result.conditions[-1].presence == "*"
    assert result.conditions[-1].color == "blue"


# ---------------------------------------------------------------------------
# Rejection rules (plan.md sec. 3.3)
# ---------------------------------------------------------------------------


def _condition_block(**overrides: object) -> str:
    """Build one valid [[conditions]] block with selected fields overridden.

    Overrides may be either strings (inserted verbatim, so the caller is
    responsible for quoting) or sentinel ``None`` to omit the field entirely.
    """
    defaults: dict[str, str | None] = {
        "name": '"available"',
        "presence": '"Available"',
        "in_call": '"no"',
        "camera": '"any"',
        "color": '"green"',
    }
    for key, value in overrides.items():
        defaults[key] = value  # type: ignore[assignment]
    lines = ["[[conditions]]"]
    for key, value in defaults.items():
        if value is None:
            continue
        lines.append(f"{key} = {value}")
    return "\n".join(lines) + "\n"


def _write_and_expect_error(
    tmp_path: Path, body: str, *, must_mention: str
) -> ConfigError:
    """Write *body* and assert ``load_config`` raises with *must_mention* in msg."""
    path = write_config(tmp_path, body, name="bad.toml")
    with pytest.raises(ConfigError) as exc_info:
        load_config(path)
    assert must_mention in str(exc_info.value), (
        f"Expected error to mention {must_mention!r}, got: {exc_info.value}"
    )
    return exc_info.value


def test_unknown_presence_token_rejected(tmp_path: Path) -> None:
    body = _condition_block(presence='"NotARealPresence"')
    _write_and_expect_error(tmp_path, body, must_mention="presence")


def test_unknown_in_call_value_rejected(tmp_path: Path) -> None:
    body = _condition_block(in_call='"maybe"')
    _write_and_expect_error(tmp_path, body, must_mention="in_call")


def test_unknown_camera_value_rejected(tmp_path: Path) -> None:
    body = _condition_block(camera='"sometimes"')
    _write_and_expect_error(tmp_path, body, must_mention="camera")


def test_unknown_named_color_rejected(tmp_path: Path) -> None:
    body = _condition_block(color='"chartreuse"')
    err = _write_and_expect_error(tmp_path, body, must_mention="color")
    assert "chartreuse" in str(err)


def test_rgb_triple_wrong_length_rejected(tmp_path: Path) -> None:
    body = _condition_block(color="[10, 20]")
    err = _write_and_expect_error(tmp_path, body, must_mention="color")
    assert "3 elements" in str(err) or "3" in str(err)


def test_rgb_triple_non_int_rejected(tmp_path: Path) -> None:
    body = _condition_block(color='[10, "20", 30]')
    _write_and_expect_error(tmp_path, body, must_mention="color")


def test_rgb_triple_out_of_range_rejected(tmp_path: Path) -> None:
    body = _condition_block(color="[10, 999, 30]")
    err = _write_and_expect_error(tmp_path, body, must_mention="color")
    assert "999" in str(err) or "255" in str(err)


def test_rgb_triple_negative_rejected(tmp_path: Path) -> None:
    body = _condition_block(color="[-1, 20, 30]")
    _write_and_expect_error(tmp_path, body, must_mention="color")


def test_poll_interval_below_one_rejected(tmp_path: Path) -> None:
    body = "poll_interval_seconds = 0\n\n" + _condition_block()
    err = _write_and_expect_error(
        tmp_path, body, must_mention="poll_interval_seconds"
    )
    assert ">= 1" in str(err)


def test_poll_interval_non_int_rejected(tmp_path: Path) -> None:
    body = "poll_interval_seconds = 1.5\n\n" + _condition_block()
    _write_and_expect_error(tmp_path, body, must_mention="poll_interval_seconds")


def test_zero_conditions_rejected_when_table_absent(tmp_path: Path) -> None:
    body = "poll_interval_seconds = 5\n"
    err = _write_and_expect_error(tmp_path, body, must_mention="conditions")
    assert "at least one" in str(err).lower()


def test_zero_conditions_rejected_when_array_empty(tmp_path: Path) -> None:
    # TOML cannot directly express an empty [[conditions]] array of tables, so
    # spell it as an empty inline array.
    body = "poll_interval_seconds = 5\nconditions = []\n"
    err = _write_and_expect_error(tmp_path, body, must_mention="conditions")
    assert "at least one" in str(err).lower() or "empty" in str(err).lower()


def test_missing_condition_name_rejected(tmp_path: Path) -> None:
    body = _condition_block(name=None)
    err = _write_and_expect_error(tmp_path, body, must_mention="name")
    assert "missing" in str(err).lower() or "required" in str(err).lower()


def test_missing_condition_presence_rejected(tmp_path: Path) -> None:
    body = _condition_block(presence=None)
    err = _write_and_expect_error(tmp_path, body, must_mention="presence")
    assert "missing" in str(err).lower() or "required" in str(err).lower()


def test_missing_condition_in_call_rejected(tmp_path: Path) -> None:
    body = _condition_block(in_call=None)
    _write_and_expect_error(tmp_path, body, must_mention="in_call")


def test_missing_condition_camera_rejected(tmp_path: Path) -> None:
    body = _condition_block(camera=None)
    _write_and_expect_error(tmp_path, body, must_mention="camera")


def test_missing_condition_color_rejected(tmp_path: Path) -> None:
    body = _condition_block(color=None)
    _write_and_expect_error(tmp_path, body, must_mention="color")


def test_bulb_label_wrong_type_rejected(tmp_path: Path) -> None:
    body = "[bulb]\nlabel = 42\n\n" + _condition_block()
    _write_and_expect_error(tmp_path, body, must_mention="bulb.label")


# ---------------------------------------------------------------------------
# Discovery order (plan.md sec. 3.1)
# ---------------------------------------------------------------------------


def test_discovery_explicit_beats_cwd(tmp_path: Path) -> None:
    """An explicit path wins over ./config.toml even when both exist."""
    cwd = Path.cwd()
    write_config(cwd, MINIMAL_TOML, name="config.toml")

    explicit = tmp_path / "elsewhere" / "explicit.toml"
    explicit.parent.mkdir()
    explicit.write_text(MINIMAL_TOML, encoding="utf-8")

    resolved = discover_config_path(explicit)
    assert resolved == explicit


def test_discovery_cwd_beats_appdata(tmp_path: Path) -> None:
    """./config.toml wins over %APPDATA%/teamTrafficLight/config.toml."""
    cwd_config = write_config(Path.cwd(), MINIMAL_TOML, name="config.toml")

    appdata = Path(os.environ["APPDATA"])
    write_config(appdata / "teamTrafficLight", MINIMAL_TOML, name="config.toml")

    resolved = discover_config_path()
    assert resolved == cwd_config


def test_discovery_appdata_beats_packaged_default(tmp_path: Path) -> None:
    """%APPDATA%/teamTrafficLight/config.toml wins over the packaged default."""
    appdata = Path(os.environ["APPDATA"])
    appdata_config = write_config(
        appdata / "teamTrafficLight", MINIMAL_TOML, name="config.toml"
    )

    # No ./config.toml in the fresh CWD (autouse fixture guarantees this).
    resolved = discover_config_path()
    assert resolved == appdata_config


def test_discovery_falls_through_to_packaged_default(tmp_path: Path) -> None:
    """With no other candidate, discovery returns the packaged example file."""
    # Autouse fixture cleared ./config.toml and pointed APPDATA at an empty
    # tmp directory, so the only remaining candidate is the packaged default.
    resolved = discover_config_path()
    assert resolved == EXAMPLE_PATH
    assert resolved.name == "config.toml.example"


def test_discovery_explicit_missing_path_raises(tmp_path: Path) -> None:
    """An explicit but non-existent path is a user error, not a fall-through."""
    missing = tmp_path / "does_not_exist.toml"
    with pytest.raises(ConfigError) as exc_info:
        discover_config_path(missing)
    assert "--config" in str(exc_info.value)
    assert str(missing) in str(exc_info.value)


def test_load_config_uses_discovery_when_no_explicit_path(tmp_path: Path) -> None:
    """load_config() with no argument honours the discovery order."""
    cwd_config = write_config(Path.cwd(), MINIMAL_TOML, name="config.toml")
    result = load_config()
    assert result.path == cwd_config
    assert result.poll_interval_seconds == 5


# ---------------------------------------------------------------------------
# Misc parser-level errors
# ---------------------------------------------------------------------------


def test_malformed_toml_rejected(tmp_path: Path) -> None:
    path = write_config(tmp_path, "this is not = valid = toml\n", name="x.toml")
    with pytest.raises(ConfigError) as exc_info:
        load_config(path)
    assert "TOML" in str(exc_info.value) or "parse" in str(exc_info.value).lower()
