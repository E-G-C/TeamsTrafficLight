"""Tests for :mod:`teamtrafficlight.output.lifx_bulb`.

Covers (per Beads task ``teamTrafficLight-jrd`` / T010):

* :func:`select_bulb` -- all three documented branches from
  ``specs/001-teams-traffic-light/plan.md`` section 6:

  1. Label match wins, including over a later bulb whose MAC would
     also match.
  2. MAC match (with case + ``:`` / ``-`` separator normalization)
     when no label match -- either because ``label`` was ``None`` or
     because no bulb's label equalled it.
  3. First-device fallback when neither preference matches *and*
     when neither preference was configured at all.

* MAC normalization corner cases: configured MAC written with
  ``:``, with ``-``, in upper case, in mixed case, with no
  separators -- all match a wire-format ``"d0:73:d5:12:34:56"``
  coming back from ``get_mac_addr()``. An "empty after normalize"
  MAC (e.g. ``":-"`` or ``""``) behaves the same as ``None`` and
  skips the MAC branch entirely.

* :class:`BulbUnavailableError` raised on an empty device list.

* INFO logging on every selection branch, with the chosen bulb's
  label and a substring that identifies which branch fired so the
  startup log is greppable.

* :func:`discover_bulbs` returns ``list(LifxLAN().get_lights())``
  on the happy path, wraps any :class:`Exception` raised by either
  the ``LifxLAN`` constructor or by ``.get_lights()`` into a
  :class:`BulbUnavailableError` (preserving the original as
  ``__cause__``), and lets :class:`KeyboardInterrupt` /
  :class:`SystemExit` propagate unchanged.

* :func:`select_configured_bulb` end-to-end: returns the selected
  bulb on success and raises :class:`BulbUnavailableError` when
  discovery comes back empty.

All tests stub the module's ``_LifxLAN`` reference via
``monkeypatch.setattr`` so no real LAN traffic ever happens; the
synthetic bulbs are :class:`unittest.mock.MagicMock` instances
with ``get_label()`` and ``get_mac_addr()`` configured to fixed
returns. Tests run on any OS in milliseconds.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from teamtrafficlight.output import lifx_bulb
from teamtrafficlight.output.lifx_bulb import (
    BulbUnavailableError,
    discover_bulbs,
    select_bulb,
    select_configured_bulb,
)


_LOGGER_NAME = "teamtrafficlight.output.lifx_bulb"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_bulb(label: str, mac: str) -> MagicMock:
    """Build a stand-in for a ``lifxlan`` ``Light``.

    Only the two methods :func:`select_bulb` calls are stubbed:
    ``get_label()`` and ``get_mac_addr()``. Any other attribute
    access on the returned ``MagicMock`` would still succeed but is
    intentionally unused so test failures point at real selection
    logic, not at incidental coupling.
    """
    bulb = MagicMock(name=f"LIFX[{label}]")
    bulb.get_label.return_value = label
    bulb.get_mac_addr.return_value = mac
    return bulb


def _install_lan(
    monkeypatch: pytest.MonkeyPatch,
    bulbs: list[Any],
) -> None:
    """Monkeypatch ``_LifxLAN`` so ``LifxLAN().get_lights()`` returns ``bulbs``.

    The seam is the module-level :data:`lifx_bulb._LifxLAN` attribute
    documented as the test stub point. No real ``lifxlan`` constructor
    is called.
    """

    def fake_constructor() -> SimpleNamespace:
        return SimpleNamespace(get_lights=lambda: bulbs)

    monkeypatch.setattr(lifx_bulb, "_LifxLAN", fake_constructor)


def _install_lan_constructor_raises(
    monkeypatch: pytest.MonkeyPatch,
    exc: BaseException,
) -> None:
    """Monkeypatch ``_LifxLAN`` so the *constructor itself* raises ``exc``."""

    def boom() -> SimpleNamespace:
        raise exc

    monkeypatch.setattr(lifx_bulb, "_LifxLAN", boom)


def _install_lan_get_lights_raises(
    monkeypatch: pytest.MonkeyPatch,
    exc: BaseException,
) -> None:
    """Monkeypatch ``_LifxLAN`` so ``.get_lights()`` raises ``exc``."""

    def boom_get_lights() -> list[Any]:
        raise exc

    def fake_constructor() -> SimpleNamespace:
        return SimpleNamespace(get_lights=boom_get_lights)

    monkeypatch.setattr(lifx_bulb, "_LifxLAN", fake_constructor)


# ---------------------------------------------------------------------------
# Public surface sanity
# ---------------------------------------------------------------------------


class TestModuleSurface:
    def test_public_exports(self) -> None:
        # The documented public surface (per the module docstring)
        # must be exactly these names. T010 contributed the four
        # discovery/selection names; T011 added ``apply_color``.
        # Adding tests against any other symbol would be coupling
        # to internals.
        assert set(lifx_bulb.__all__) == {
            "BulbUnavailableError",
            "apply_color",
            "discover_bulbs",
            "select_bulb",
            "select_configured_bulb",
        }

    def test_bulb_unavailable_error_is_runtimeerror(self) -> None:
        # Documented base class -- the orchestrator's catch site
        # depends on this being a RuntimeError subclass.
        assert issubclass(BulbUnavailableError, RuntimeError)

    def test_lifxlan_seam_is_attached_to_module(self) -> None:
        # The whole monkeypatch strategy presumes a module-level
        # ``_LifxLAN`` attribute exists and is replaceable.
        assert hasattr(lifx_bulb, "_LifxLAN")
        assert callable(lifx_bulb._LifxLAN)


# ---------------------------------------------------------------------------
# select_bulb -- empty list
# ---------------------------------------------------------------------------


class TestSelectBulbEmpty:
    def test_empty_list_raises_bulb_unavailable(self) -> None:
        with pytest.raises(BulbUnavailableError, match="No LIFX bulbs"):
            select_bulb([])

    def test_empty_list_raises_even_with_preferences_set(self) -> None:
        # Preferences must not change the "no bulbs at all" outcome:
        # there is nothing to match against.
        with pytest.raises(BulbUnavailableError):
            select_bulb([], label="desk", mac="d0:73:d5:12:34:56")


# ---------------------------------------------------------------------------
# select_bulb -- branch 1 (label match)
# ---------------------------------------------------------------------------


class TestSelectBulbLabelMatch:
    def test_label_match_returns_the_matching_bulb(self) -> None:
        a = _make_bulb("kitchen", "aa:aa:aa:aa:aa:aa")
        b = _make_bulb("desk", "bb:bb:bb:bb:bb:bb")
        c = _make_bulb("bedroom", "cc:cc:cc:cc:cc:cc")

        chosen = select_bulb([a, b, c], label="desk")
        assert chosen is b

    def test_label_match_wins_over_later_mac_match(self) -> None:
        """Branch order: label wins outright, even when the MAC the
        operator configured happens to match a *different* bulb later
        in the discovery list. Per plan §6, label is rule 3 and MAC
        is rule 4 -- label is checked first."""
        labelled = _make_bulb("desk", "aa:aa:aa:aa:aa:aa")
        mac_only = _make_bulb("other", "d0:73:d5:12:34:56")

        chosen = select_bulb(
            [labelled, mac_only],
            label="desk",
            mac="d0:73:d5:12:34:56",
        )
        assert chosen is labelled

    def test_first_matching_label_wins_when_duplicates(self) -> None:
        # If two bulbs happen to share a label, the first one in
        # discovery order is picked (consistent with branch 3 of the
        # MAC rule which also picks the first match).
        first = _make_bulb("desk", "aa:aa:aa:aa:aa:aa")
        dupe = _make_bulb("desk", "bb:bb:bb:bb:bb:bb")
        chosen = select_bulb([first, dupe], label="desk")
        assert chosen is first

    def test_label_none_skips_branch_1(self) -> None:
        # With label=None, even a bulb whose label is the empty
        # string (or anything else) must not be picked by branch 1.
        # Branch 3 (first device) should win.
        only = _make_bulb("anything", "aa:aa:aa:aa:aa:aa")
        chosen = select_bulb([only], label=None)
        assert chosen is only

    def test_label_none_is_not_compared_against_bulbs_with_none_label(
        self,
    ) -> None:
        # Defensive: a bulb that returns label=None must not silently
        # "match" label=None and short-circuit branch 1.
        weird = _make_bulb("real", "aa:aa:aa:aa:aa:aa")
        weird.get_label.return_value = None
        other = _make_bulb("other", "bb:bb:bb:bb:bb:bb")
        chosen = select_bulb([weird, other], label=None)
        assert chosen is weird  # branch 3 first-device fallback


# ---------------------------------------------------------------------------
# select_bulb -- branch 2 (MAC match, with normalization)
# ---------------------------------------------------------------------------


class TestSelectBulbMacMatch:
    def test_mac_match_when_label_is_none(self) -> None:
        a = _make_bulb("kitchen", "aa:aa:aa:aa:aa:aa")
        b = _make_bulb("desk", "d0:73:d5:12:34:56")
        chosen = select_bulb([a, b], mac="d0:73:d5:12:34:56")
        assert chosen is b

    def test_mac_match_when_label_set_but_no_label_matches(self) -> None:
        # label is configured but no bulb's label equals it -> fall
        # through to MAC matching, not straight to the first device.
        a = _make_bulb("kitchen", "aa:aa:aa:aa:aa:aa")
        b = _make_bulb("bedroom", "d0:73:d5:12:34:56")
        chosen = select_bulb(
            [a, b],
            label="nonexistent",
            mac="d0:73:d5:12:34:56",
        )
        assert chosen is b

    @pytest.mark.parametrize(
        "configured_mac",
        [
            "d0:73:d5:12:34:56",  # lower + colons (canonical)
            "D0:73:D5:12:34:56",  # upper + colons
            "d0-73-d5-12-34-56",  # lower + dashes
            "D0-73-D5-12-34-56",  # upper + dashes
            "d073d5123456",        # no separators
            "D073D5123456",        # no separators, upper
            "D0:73-D5:12-34:56",  # mixed colons/dashes/case
            "d0:73-D5:12-34:56",  # everything mixed at once
        ],
    )
    def test_mac_normalization_matches_wire_format(
        self,
        configured_mac: str,
    ) -> None:
        """All of the documented MAC shapes must match a bulb whose
        ``get_mac_addr()`` returns the canonical lowercase-with-
        colons wire format that ``lifxlan`` ships."""
        target = _make_bulb("desk", "d0:73:d5:12:34:56")
        decoy = _make_bulb("other", "ff:ff:ff:ff:ff:ff")
        chosen = select_bulb([decoy, target], mac=configured_mac)
        assert chosen is target

    def test_mac_normalization_also_normalizes_bulb_side(self) -> None:
        """The normalizer runs on both sides, so a bulb that for some
        reason reports its MAC in upper case with dashes still matches
        a config in canonical wire format."""
        weird = _make_bulb("desk", "D0-73-D5-12-34-56")
        chosen = select_bulb([weird], mac="d0:73:d5:12:34:56")
        assert chosen is weird

    def test_empty_string_mac_behaves_like_none(self) -> None:
        # Empty string normalizes to empty string -> falsy -> branch
        # 2 is skipped, branch 3 (first device) takes over.
        a = _make_bulb("kitchen", "aa:aa:aa:aa:aa:aa")
        b = _make_bulb("desk", "bb:bb:bb:bb:bb:bb")
        chosen = select_bulb([a, b], mac="")
        assert chosen is a  # first device, not by-MAC

    def test_separator_only_mac_behaves_like_none(self) -> None:
        # ``":-:-:-"`` normalizes to "" -> falsy -> branch 2 skipped.
        # Without this, an accidentally-blank-but-punctuation config
        # entry could silently fall through to false positives.
        a = _make_bulb("kitchen", "aa:aa:aa:aa:aa:aa")
        b = _make_bulb("desk", "bb:bb:bb:bb:bb:bb")
        chosen = select_bulb([a, b], mac=":-:-:-")
        assert chosen is a

    def test_first_mac_match_wins_when_duplicates(self) -> None:
        # If two bulbs report the same MAC (pathological but
        # defensible), the first in discovery order wins.
        first = _make_bulb("a", "d0:73:d5:12:34:56")
        dupe = _make_bulb("b", "d0:73:d5:12:34:56")
        chosen = select_bulb([first, dupe], mac="d0:73:d5:12:34:56")
        assert chosen is first


# ---------------------------------------------------------------------------
# select_bulb -- branch 3 (first-device fallback)
# ---------------------------------------------------------------------------


class TestSelectBulbFallback:
    def test_returns_first_device_when_no_preferences(self) -> None:
        a = _make_bulb("kitchen", "aa:aa:aa:aa:aa:aa")
        b = _make_bulb("desk", "bb:bb:bb:bb:bb:bb")
        chosen = select_bulb([a, b])
        assert chosen is a

    def test_returns_first_device_when_label_misses_and_no_mac(self) -> None:
        a = _make_bulb("kitchen", "aa:aa:aa:aa:aa:aa")
        b = _make_bulb("desk", "bb:bb:bb:bb:bb:bb")
        chosen = select_bulb([a, b], label="nonexistent")
        assert chosen is a

    def test_returns_first_device_when_mac_misses_and_no_label(self) -> None:
        a = _make_bulb("kitchen", "aa:aa:aa:aa:aa:aa")
        b = _make_bulb("desk", "bb:bb:bb:bb:bb:bb")
        chosen = select_bulb([a, b], mac="ff:ff:ff:ff:ff:ff")
        assert chosen is a

    def test_returns_first_device_when_both_preferences_miss(self) -> None:
        a = _make_bulb("kitchen", "aa:aa:aa:aa:aa:aa")
        b = _make_bulb("desk", "bb:bb:bb:bb:bb:bb")
        chosen = select_bulb(
            [a, b],
            label="nonexistent",
            mac="ff:ff:ff:ff:ff:ff",
        )
        assert chosen is a


# ---------------------------------------------------------------------------
# select_bulb -- INFO logging on each branch
# ---------------------------------------------------------------------------


class TestSelectBulbLogging:
    def _info_records(
        self, caplog: pytest.LogCaptureFixture
    ) -> list[logging.LogRecord]:
        return [
            r
            for r in caplog.records
            if r.name == _LOGGER_NAME and r.levelno == logging.INFO
        ]

    def test_label_branch_logs_label_and_branch_marker(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        b = _make_bulb("desk", "aa:aa:aa:aa:aa:aa")
        caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
        select_bulb([b], label="desk")

        records = self._info_records(caplog)
        assert len(records) == 1, records
        msg = records[0].getMessage()
        assert "desk" in msg, msg
        # Branch marker so operators can grep which branch fired.
        assert "label match" in msg, msg

    def test_mac_branch_logs_label_and_branch_marker(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        b = _make_bulb("desk", "d0:73:d5:12:34:56")
        caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
        select_bulb([b], mac="D0-73-D5-12-34-56")

        records = self._info_records(caplog)
        assert len(records) == 1, records
        msg = records[0].getMessage()
        assert "desk" in msg, msg
        assert "MAC match" in msg, msg

    def test_fallback_with_preferences_logs_no_match(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        a = _make_bulb("kitchen", "aa:aa:aa:aa:aa:aa")
        caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
        select_bulb([a], label="missing", mac="ff:ff:ff:ff:ff:ff")

        records = self._info_records(caplog)
        assert len(records) == 1, records
        msg = records[0].getMessage()
        # Chosen bulb's label is in the message.
        assert "kitchen" in msg, msg
        # Branch marker distinguishes this from the no-preferences case.
        assert "falling back" in msg, msg

    def test_fallback_without_preferences_logs_first_discovered(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        a = _make_bulb("kitchen", "aa:aa:aa:aa:aa:aa")
        caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
        select_bulb([a])

        records = self._info_records(caplog)
        assert len(records) == 1, records
        msg = records[0].getMessage()
        assert "kitchen" in msg, msg
        # Distinct phrasing so the two branch-3 variants are
        # individually greppable in the startup log.
        assert "no label/mac configured" in msg, msg

    def test_no_log_emitted_on_empty_list_error(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # The error is the signal; we should not also emit an INFO
        # "selected" line for a selection that did not happen.
        caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
        with pytest.raises(BulbUnavailableError):
            select_bulb([])
        assert self._info_records(caplog) == []


# ---------------------------------------------------------------------------
# discover_bulbs
# ---------------------------------------------------------------------------


class TestDiscoverBulbsHappyPath:
    def test_returns_list_from_get_lights(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        bulbs = [
            _make_bulb("desk", "aa:aa:aa:aa:aa:aa"),
            _make_bulb("kitchen", "bb:bb:bb:bb:bb:bb"),
        ]
        _install_lan(monkeypatch, bulbs)

        result = discover_bulbs()
        assert result == bulbs
        assert isinstance(result, list)

    def test_returns_empty_list_when_get_lights_empty(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # discover_bulbs must NOT raise here -- emptiness is handled
        # downstream by select_bulb. This keeps the discovery contract
        # honest (network call succeeded, just no answers came back).
        _install_lan(monkeypatch, [])
        assert discover_bulbs() == []

    def test_returns_list_even_when_get_lights_returns_non_list(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # ``lifxlan`` historically returns a list-like sequence; the
        # impl wraps with ``list(...)`` so callers always get a real
        # list they can iterate twice. Prove that with a tuple.
        target = _make_bulb("desk", "aa:aa:aa:aa:aa:aa")
        monkeypatch.setattr(
            lifx_bulb,
            "_LifxLAN",
            lambda: SimpleNamespace(get_lights=lambda: (target,)),
        )

        result = discover_bulbs()
        assert isinstance(result, list)
        assert result == [target]


class TestDiscoverBulbsErrorWrapping:
    def test_constructor_oserror_is_wrapped_with_cause(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        original = OSError("network unreachable")
        _install_lan_constructor_raises(monkeypatch, original)

        with pytest.raises(BulbUnavailableError) as exc_info:
            discover_bulbs()

        assert exc_info.value.__cause__ is original
        assert "network unreachable" in str(exc_info.value)

    def test_constructor_runtimeerror_is_wrapped_with_cause(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Per the module docstring, third-party LAN paths have been
        # known to surface plain RuntimeError from ``lifxlan``. The
        # boundary must funnel that into the domain exception too.
        original = RuntimeError("lifxlan internal blew up")
        _install_lan_constructor_raises(monkeypatch, original)

        with pytest.raises(BulbUnavailableError) as exc_info:
            discover_bulbs()
        assert exc_info.value.__cause__ is original

    def test_get_lights_exception_is_wrapped_with_cause(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        original = OSError("socket timeout during get_lights")
        _install_lan_get_lights_raises(monkeypatch, original)

        with pytest.raises(BulbUnavailableError) as exc_info:
            discover_bulbs()

        assert exc_info.value.__cause__ is original
        assert "socket timeout" in str(exc_info.value)

    def test_get_lights_attribute_error_is_wrapped_with_cause(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Per the docstring: "some sites have reported plain
        # ``AttributeError`` from third-party network paths." Make
        # sure that's covered too.
        original = AttributeError("'NoneType' object has no attribute 'foo'")
        _install_lan_get_lights_raises(monkeypatch, original)

        with pytest.raises(BulbUnavailableError) as exc_info:
            discover_bulbs()
        assert exc_info.value.__cause__ is original


class TestDiscoverBulbsBaseExceptionPassthrough:
    def test_keyboard_interrupt_propagates_unchanged(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # ``KeyboardInterrupt`` is a ``BaseException``, not an
        # ``Exception`` -- the discovery boundary must let Ctrl-C
        # through unmolested so the operator can actually quit.
        _install_lan_get_lights_raises(monkeypatch, KeyboardInterrupt())

        with pytest.raises(KeyboardInterrupt):
            discover_bulbs()

    def test_system_exit_propagates_unchanged(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_lan_get_lights_raises(monkeypatch, SystemExit(2))

        with pytest.raises(SystemExit) as exc_info:
            discover_bulbs()
        assert exc_info.value.code == 2


# ---------------------------------------------------------------------------
# select_configured_bulb -- discovery + selection in one call
# ---------------------------------------------------------------------------


class TestSelectConfiguredBulb:
    def test_returns_selected_bulb_on_success(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        a = _make_bulb("kitchen", "aa:aa:aa:aa:aa:aa")
        b = _make_bulb("desk", "bb:bb:bb:bb:bb:bb")
        _install_lan(monkeypatch, [a, b])

        chosen = select_configured_bulb(label="desk")
        assert chosen is b

    def test_returns_first_device_when_no_preferences(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        a = _make_bulb("kitchen", "aa:aa:aa:aa:aa:aa")
        b = _make_bulb("desk", "bb:bb:bb:bb:bb:bb")
        _install_lan(monkeypatch, [a, b])

        chosen = select_configured_bulb()
        assert chosen is a

    def test_raises_bulb_unavailable_when_lan_returns_empty(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_lan(monkeypatch, [])
        with pytest.raises(BulbUnavailableError, match="No LIFX bulbs"):
            select_configured_bulb()

    def test_raises_bulb_unavailable_when_discovery_explodes(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Discovery failures must surface as BulbUnavailableError so
        # the orchestrator only has one error type to catch at
        # startup.
        original = OSError("no LAN here")
        _install_lan_constructor_raises(monkeypatch, original)

        with pytest.raises(BulbUnavailableError) as exc_info:
            select_configured_bulb(label="desk")
        assert exc_info.value.__cause__ is original

    def test_logs_info_on_successful_selection(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # End-to-end: the startup-path entry point logs the chosen
        # bulb's label exactly once at INFO. This is the line
        # operators look at to confirm "yes, the right bulb was
        # picked".
        a = _make_bulb("kitchen", "aa:aa:aa:aa:aa:aa")
        b = _make_bulb("desk", "bb:bb:bb:bb:bb:bb")
        _install_lan(monkeypatch, [a, b])

        caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
        chosen = select_configured_bulb(label="desk")
        assert chosen is b

        info = [
            r
            for r in caplog.records
            if r.name == _LOGGER_NAME and r.levelno == logging.INFO
        ]
        assert len(info) == 1
        assert "desk" in info[0].getMessage()


# ===========================================================================
# T011 -- apply_color, named-color map, RGB→HSBK, unreachable retry posture
# (Beads task teamTrafficLight-emy)
# ===========================================================================


from lifxlan.errors import WorkflowException  # noqa: E402 -- T011 surface

from teamtrafficlight import colors  # noqa: E402 -- T011 surface
from teamtrafficlight.colors import (  # noqa: E402 -- T011 surface
    DEFAULT_KELVIN,
    NAMED_COLOR_PRESETS,
    rgb_to_hsbk,
)
from teamtrafficlight.output.lifx_bulb import apply_color  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers (T011)
# ---------------------------------------------------------------------------


def _make_apply_bulb(label: str = "desk") -> MagicMock:
    """A ``MagicMock`` standing in for a ``lifxlan.Light`` for apply_color.

    Stubs the three methods :func:`apply_color` may call:
    ``set_power``, ``set_color``, ``get_label``. ``set_power`` and
    ``set_color`` return ``None`` by default (success path). Tests
    that want a LAN failure set ``.side_effect`` directly.
    """
    bulb = MagicMock(name=f"LIFX[{label}]")
    bulb.get_label.return_value = label
    bulb.set_power.return_value = None
    bulb.set_color.return_value = None
    return bulb


# ---------------------------------------------------------------------------
# colors.py -- module surface and named-color map
# ---------------------------------------------------------------------------


class TestColorsModuleSurface:
    def test_public_exports(self) -> None:
        assert set(colors.__all__) == {
            "DEFAULT_KELVIN",
            "HSBK",
            "NAMED_COLOR_PRESETS",
            "rgb_to_hsbk",
        }

    def test_default_kelvin_is_3500(self) -> None:
        # 3500K matches the kelvin baked into every lifxlan named
        # preset so RGB triples render at the same temperature as
        # the named colors. Pinning it prevents accidental drift.
        assert DEFAULT_KELVIN == 3500

    def test_named_color_map_covers_exactly_the_eight_spec_colors(self) -> None:
        # spec.md §6 / plan.md §6: the named-color whitelist is
        # exactly these 8. "off" is intentionally NOT here because
        # it is a power-down command, not a color.
        assert set(NAMED_COLOR_PRESETS) == {
            "red",
            "orange",
            "yellow",
            "green",
            "cyan",
            "blue",
            "purple",
            "pink",
        }

    def test_named_color_map_excludes_off(self) -> None:
        # Defensive: regression guard against someone "helpfully"
        # adding "off" to the map. apply_color routes "off" via
        # set_power, not set_color.
        assert "off" not in NAMED_COLOR_PRESETS

    @pytest.mark.parametrize("name", sorted(NAMED_COLOR_PRESETS))
    def test_each_preset_is_a_4_tuple_of_ints(self, name: str) -> None:
        preset = NAMED_COLOR_PRESETS[name]
        assert isinstance(preset, tuple), name
        assert len(preset) == 4, name
        for component in preset:
            assert isinstance(component, int), (name, component)

    @pytest.mark.parametrize("name", sorted(NAMED_COLOR_PRESETS))
    def test_each_preset_components_are_in_lifxlan_range(self, name: str) -> None:
        hue, sat, bri, kelvin = NAMED_COLOR_PRESETS[name]
        assert 0 <= hue <= 65535, (name, hue)
        assert 0 <= sat <= 65535, (name, sat)
        assert 0 <= bri <= 65535, (name, bri)
        # lifxlan kelvin range is roughly 2500-9000; all shipped
        # named presets sit comfortably inside it.
        assert 2500 <= kelvin <= 9000, (name, kelvin)

    @pytest.mark.parametrize(
        ("name", "library_attr"),
        [
            ("red", "RED"),
            ("orange", "ORANGE"),
            ("yellow", "YELLOW"),
            ("green", "GREEN"),
            ("cyan", "CYAN"),
            ("blue", "BLUE"),
            ("purple", "PURPLE"),
            ("pink", "PINK"),
        ],
    )
    def test_each_preset_mirrors_lifxlan_constant(
        self,
        name: str,
        library_attr: str,
    ) -> None:
        # The mapping value must equal the upstream lifxlan
        # constant (modulo list -> tuple). This is the contract that
        # lets us track upstream changes for free.
        import lifxlan

        upstream = getattr(lifxlan, library_attr)
        assert list(NAMED_COLOR_PRESETS[name]) == list(upstream), name


# ---------------------------------------------------------------------------
# colors.py -- rgb_to_hsbk
# ---------------------------------------------------------------------------


class TestRgbToHsbkValid:
    def test_pure_red_yields_zero_hue_full_saturation_full_brightness(
        self,
    ) -> None:
        hsbk = rgb_to_hsbk([255, 0, 0])
        # Pure red sits at hue 0 in HSV. (lifxlan.RED uses 65535,
        # the equivalent wrap-around; both are visually red.)
        assert hsbk == (0, 65535, 65535, DEFAULT_KELVIN)

    def test_pure_green_yields_120_degree_hue(self) -> None:
        hue, sat, bri, kelvin = rgb_to_hsbk([0, 255, 0])
        # 120° / 360° * 65535 ≈ 21845.
        assert hue == 21845
        assert sat == 65535
        assert bri == 65535
        assert kelvin == DEFAULT_KELVIN

    def test_pure_blue_yields_240_degree_hue(self) -> None:
        hue, sat, bri, kelvin = rgb_to_hsbk([0, 0, 255])
        # 240° / 360° * 65535 ≈ 43690.
        assert hue == 43690
        assert sat == 65535
        assert bri == 65535
        assert kelvin == DEFAULT_KELVIN

    def test_black_yields_zero_saturation_zero_brightness(self) -> None:
        # (0,0,0) is special: saturation is undefined when value is 0
        # (we define it as 0), and brightness is 0.
        assert rgb_to_hsbk([0, 0, 0]) == (0, 0, 0, DEFAULT_KELVIN)

    def test_white_yields_zero_saturation_full_brightness(self) -> None:
        # Pure white: no chroma, full value.
        assert rgb_to_hsbk([255, 255, 255]) == (0, 0, 65535, DEFAULT_KELVIN)

    def test_mid_gray_yields_zero_saturation_mid_brightness(self) -> None:
        # (128,128,128) -> sat 0, brightness 128/255 ~= 0.502
        # 0.502 * 65535 ~= 32896 (Python rounds to-even at .5 cases,
        # but 0.5019... * 65535 = 32896.4..., rounds down).
        hue, sat, bri, kelvin = rgb_to_hsbk([128, 128, 128])
        assert hue == 0
        assert sat == 0
        assert bri == 32896
        assert kelvin == DEFAULT_KELVIN

    def test_tuple_input_accepted_same_as_list(self) -> None:
        # ResolvedColor.color is documented as either a str or a
        # tuple; the loader normalizes to tuple. apply_color must
        # accept either, and the conversion result must match.
        assert rgb_to_hsbk((255, 0, 0)) == rgb_to_hsbk([255, 0, 0])

    def test_returns_4_tuple_of_ints(self) -> None:
        hsbk = rgb_to_hsbk([42, 17, 200])
        assert isinstance(hsbk, tuple)
        assert len(hsbk) == 4
        for component in hsbk:
            assert isinstance(component, int)

    def test_custom_kelvin_is_honoured(self) -> None:
        hsbk = rgb_to_hsbk([255, 0, 0], kelvin=6500)
        assert hsbk[3] == 6500


class TestRgbToHsbkInvalid:
    @pytest.mark.parametrize(
        "bad_length",
        [
            [],
            [255],
            [255, 0],
            [255, 0, 0, 0],
            [255, 0, 0, 0, 0],
        ],
    )
    def test_wrong_length_raises_value_error(self, bad_length: list[int]) -> None:
        with pytest.raises(ValueError, match="exactly 3 components"):
            rgb_to_hsbk(bad_length)

    @pytest.mark.parametrize("bad_value", [-1, 256, 1000, -255])
    def test_out_of_range_component_raises_value_error(
        self, bad_value: int
    ) -> None:
        with pytest.raises(ValueError, match=r"\[0, 255\]"):
            rgb_to_hsbk([bad_value, 0, 0])

    @pytest.mark.parametrize(
        "bad_value",
        ["100", 1.5, None, object()],
    )
    def test_non_int_component_raises_value_error(self, bad_value: object) -> None:
        with pytest.raises(ValueError, match="must be an int"):
            rgb_to_hsbk([bad_value, 0, 0])

    def test_bool_component_is_rejected_even_though_bool_is_int(self) -> None:
        # bool is a subclass of int in Python; silently accepting
        # True/False as 1/0 would mask malformed configs.
        with pytest.raises(ValueError, match="must be an int"):
            rgb_to_hsbk([True, 0, 0])
        with pytest.raises(ValueError, match="must be an int"):
            rgb_to_hsbk([0, False, 0])

    @pytest.mark.parametrize("bad_type", ["red", 42, None, {"r": 1}])
    def test_non_sequence_input_raises_value_error(self, bad_type: object) -> None:
        with pytest.raises(ValueError, match="list or tuple"):
            rgb_to_hsbk(bad_type)


# ---------------------------------------------------------------------------
# apply_color -- named colors
# ---------------------------------------------------------------------------


class TestApplyColorNamed:
    @pytest.mark.parametrize(
        "name",
        ["red", "orange", "yellow", "green", "cyan", "blue", "purple", "pink"],
    )
    def test_each_named_color_powers_on_then_sets_preset(self, name: str) -> None:
        bulb = _make_apply_bulb()
        apply_color(bulb, name)

        # Both calls must happen, and in the right order, and with
        # the exact preset HSBK tuple from the colors module.
        bulb.set_power.assert_called_once_with("on")
        bulb.set_color.assert_called_once_with(NAMED_COLOR_PRESETS[name])

        # set_power must precede set_color (operationally: you cannot
        # set color on a bulb that may have just been powered off).
        # ``method_calls`` entries are ``mock.call("method_name", ...)``
        # tuples; index [0] is the method name string.
        method_order = [
            call[0]
            for call in bulb.method_calls
            if call[0] in ("set_power", "set_color")
        ]
        assert method_order == ["set_power", "set_color"]

    @pytest.mark.parametrize("variant", ["red", "RED", "Red", "rEd"])
    def test_named_color_lookup_is_case_insensitive(self, variant: str) -> None:
        bulb = _make_apply_bulb()
        apply_color(bulb, variant)

        bulb.set_power.assert_called_once_with("on")
        bulb.set_color.assert_called_once_with(NAMED_COLOR_PRESETS["red"])


# ---------------------------------------------------------------------------
# apply_color -- "off"
# ---------------------------------------------------------------------------


class TestApplyColorOff:
    def test_off_powers_bulb_off_and_does_not_set_color(self) -> None:
        bulb = _make_apply_bulb()
        apply_color(bulb, "off")

        bulb.set_power.assert_called_once_with("off")
        bulb.set_color.assert_not_called()

    @pytest.mark.parametrize("variant", ["off", "OFF", "Off", "oFf"])
    def test_off_is_case_insensitive(self, variant: str) -> None:
        bulb = _make_apply_bulb()
        apply_color(bulb, variant)

        bulb.set_power.assert_called_once_with("off")
        bulb.set_color.assert_not_called()


# ---------------------------------------------------------------------------
# apply_color -- RGB triple
# ---------------------------------------------------------------------------


class TestApplyColorRgb:
    @pytest.mark.parametrize(
        "rgb",
        [
            [255, 0, 0],   # pure red
            [0, 255, 0],   # pure green
            [0, 0, 255],   # pure blue
            [0, 0, 0],     # black
            [255, 255, 255],  # white
            [128, 200, 50],   # mid-tone
        ],
    )
    def test_rgb_list_powers_on_then_sets_converted_hsbk(
        self, rgb: list[int]
    ) -> None:
        bulb = _make_apply_bulb()
        apply_color(bulb, rgb)

        expected_hsbk = rgb_to_hsbk(rgb)
        bulb.set_power.assert_called_once_with("on")
        bulb.set_color.assert_called_once_with(expected_hsbk)

    @pytest.mark.parametrize(
        "rgb",
        [
            (255, 0, 0),
            (0, 255, 0),
            (0, 0, 255),
            (0, 0, 0),
            (255, 255, 255),
            (128, 200, 50),
        ],
    )
    def test_rgb_tuple_powers_on_then_sets_converted_hsbk(
        self, rgb: tuple[int, int, int]
    ) -> None:
        bulb = _make_apply_bulb()
        apply_color(bulb, rgb)

        expected_hsbk = rgb_to_hsbk(rgb)
        bulb.set_power.assert_called_once_with("on")
        bulb.set_color.assert_called_once_with(expected_hsbk)

    def test_rgb_call_order_is_power_then_color(self) -> None:
        # Operationally important: never set color on a powered-off
        # bulb; that risks the bulb ignoring the color command.
        bulb = _make_apply_bulb()
        apply_color(bulb, [100, 150, 200])
        method_order = [
            call[0]
            for call in bulb.method_calls
            if call[0] in ("set_power", "set_color")
        ]
        assert method_order == ["set_power", "set_color"]

    def test_set_color_argument_is_a_4_tuple_in_lifxlan_ranges(self) -> None:
        # Smoke test that the HSBK we hand to set_color always looks
        # like a valid lifxlan HSBK tuple, regardless of input.
        bulb = _make_apply_bulb()
        apply_color(bulb, [42, 99, 200])
        sent = bulb.set_color.call_args.args[0]
        assert isinstance(sent, tuple)
        assert len(sent) == 4
        hue, sat, bri, kelvin = sent
        assert 0 <= hue <= 65535
        assert 0 <= sat <= 65535
        assert 0 <= bri <= 65535
        assert kelvin == DEFAULT_KELVIN


# ---------------------------------------------------------------------------
# apply_color -- invalid input (validation runs *before* any bulb call)
# ---------------------------------------------------------------------------


class TestApplyColorInvalid:
    def test_unknown_named_color_raises_value_error(self) -> None:
        bulb = _make_apply_bulb()
        with pytest.raises(ValueError, match="Unknown named color"):
            apply_color(bulb, "magenta")
        bulb.set_power.assert_not_called()
        bulb.set_color.assert_not_called()

    def test_unknown_named_color_message_lists_allowed_values(self) -> None:
        bulb = _make_apply_bulb()
        with pytest.raises(ValueError) as exc_info:
            apply_color(bulb, "puce")
        msg = str(exc_info.value)
        # The message must surface both the allowed named colors and
        # the special "off" so the operator can correct the config.
        assert "red" in msg
        assert "blue" in msg
        assert "off" in msg

    def test_empty_string_raises_value_error(self) -> None:
        bulb = _make_apply_bulb()
        with pytest.raises(ValueError, match="Unknown named color"):
            apply_color(bulb, "")
        bulb.set_power.assert_not_called()
        bulb.set_color.assert_not_called()

    @pytest.mark.parametrize(
        "rgb",
        [
            [],
            [255],
            [255, 0],
            [255, 0, 0, 0],
        ],
    )
    def test_rgb_wrong_length_raises_value_error(self, rgb: list[int]) -> None:
        bulb = _make_apply_bulb()
        with pytest.raises(ValueError, match="exactly 3 components"):
            apply_color(bulb, rgb)
        bulb.set_power.assert_not_called()
        bulb.set_color.assert_not_called()

    @pytest.mark.parametrize("bad_value", [-1, 256, 9999])
    def test_rgb_out_of_range_component_raises_value_error(
        self, bad_value: int
    ) -> None:
        bulb = _make_apply_bulb()
        with pytest.raises(ValueError, match=r"\[0, 255\]"):
            apply_color(bulb, [bad_value, 0, 0])
        bulb.set_power.assert_not_called()
        bulb.set_color.assert_not_called()

    @pytest.mark.parametrize("bad_value", ["100", 1.5, None])
    def test_rgb_non_int_component_raises_value_error(
        self, bad_value: object
    ) -> None:
        bulb = _make_apply_bulb()
        with pytest.raises(ValueError, match="must be an int"):
            apply_color(bulb, [bad_value, 0, 0])
        bulb.set_power.assert_not_called()
        bulb.set_color.assert_not_called()

    @pytest.mark.parametrize("bad_color", [42, 1.5, None, {"r": 255}, object()])
    def test_non_str_non_sequence_color_raises_value_error(
        self, bad_color: object
    ) -> None:
        bulb = _make_apply_bulb()
        with pytest.raises(ValueError, match="must be a str"):
            apply_color(bulb, bad_color)
        bulb.set_power.assert_not_called()
        bulb.set_color.assert_not_called()


# ---------------------------------------------------------------------------
# apply_color -- LAN errors (log-and-continue posture)
# ---------------------------------------------------------------------------


def _warning_records(
    caplog: pytest.LogCaptureFixture,
) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == _LOGGER_NAME and r.levelno == logging.WARNING
    ]


class TestApplyColorUnreachable:
    def test_set_power_lan_error_does_not_raise_and_skips_set_color(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        bulb = _make_apply_bulb(label="study")
        bulb.set_power.side_effect = WorkflowException("bulb offline")

        caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
        # Must not raise even though the bulb is unreachable.
        apply_color(bulb, "red")

        bulb.set_power.assert_called_once_with("on")
        # set_color must NOT run after set_power failed; there is
        # no point spamming a bulb that just ignored us.
        bulb.set_color.assert_not_called()

        warnings = _warning_records(caplog)
        assert len(warnings) == 1, warnings
        msg = warnings[0].getMessage()
        assert "study" in msg
        assert "set_power" in msg

    def test_set_color_lan_error_does_not_raise_and_does_not_undo_power(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        bulb = _make_apply_bulb(label="study")
        bulb.set_color.side_effect = WorkflowException("color rejected")

        caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
        apply_color(bulb, "blue")

        # The successful set_power("on") is NOT undone. The bulb is
        # left in the safest-recoverable state (on, prior color).
        bulb.set_power.assert_called_once_with("on")
        bulb.set_color.assert_called_once_with(NAMED_COLOR_PRESETS["blue"])

        warnings = _warning_records(caplog)
        assert len(warnings) == 1, warnings
        msg = warnings[0].getMessage()
        assert "study" in msg
        assert "set_color" in msg

    def test_set_power_off_lan_error_does_not_raise(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        bulb = _make_apply_bulb(label="study")
        bulb.set_power.side_effect = WorkflowException("bulb offline")

        caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
        apply_color(bulb, "off")

        bulb.set_power.assert_called_once_with("off")
        bulb.set_color.assert_not_called()

        warnings = _warning_records(caplog)
        assert len(warnings) == 1
        assert "study" in warnings[0].getMessage()

    def test_rgb_set_color_lan_error_does_not_raise(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The RGB branch must wrap LAN errors exactly the same way
        # the named-color branch does; otherwise raw-RGB configs
        # would crash the loop while named-color configs would not.
        bulb = _make_apply_bulb(label="study")
        bulb.set_color.side_effect = WorkflowException("color rejected")

        caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
        apply_color(bulb, [10, 20, 30])

        bulb.set_power.assert_called_once_with("on")
        bulb.set_color.assert_called_once()
        warnings = _warning_records(caplog)
        assert len(warnings) == 1
        assert "study" in warnings[0].getMessage()

    def test_lan_warning_is_at_warning_level_not_info(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Setting INFO level only must NOT capture the LAN warning;
        # this proves the log is emitted strictly at WARNING.
        bulb = _make_apply_bulb()
        bulb.set_power.side_effect = WorkflowException("offline")

        # Capture both levels so we can compare counts -- if the
        # warning had been demoted to INFO we would still see it.
        caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
        apply_color(bulb, "red")

        infos_only = [
            r
            for r in caplog.records
            if r.name == _LOGGER_NAME and r.levelno == logging.INFO
        ]
        warnings = _warning_records(caplog)
        assert infos_only == []
        assert len(warnings) == 1
        assert warnings[0].levelno == logging.WARNING

    def test_label_unknown_fallback_when_get_label_also_fails(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # If the bulb is so unreachable that even get_label() raises,
        # we still log a warning (with a sentinel label) rather than
        # losing the operator-visible signal entirely.
        bulb = _make_apply_bulb()
        bulb.set_power.side_effect = WorkflowException("offline")
        bulb.get_label.side_effect = WorkflowException("get_label timed out")

        caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
        apply_color(bulb, "red")

        warnings = _warning_records(caplog)
        assert len(warnings) == 1
        msg = warnings[0].getMessage()
        # The sentinel proves the function did not crash on the
        # secondary get_label() failure.
        assert "<unknown>" in msg
        assert "set_power" in msg


# ---------------------------------------------------------------------------
# apply_color -- validation runs first; LAN wrapper is not a catch-all
# ---------------------------------------------------------------------------


class TestApplyColorValidationPrecedesLanWrapper:
    def test_value_error_propagates_even_when_bulb_would_raise_workflow(
        self,
    ) -> None:
        # Pre-load the bulb with a LAN failure that *would* be
        # swallowed if it ran. Then pass invalid input. The
        # ValueError must propagate -- proving validation runs
        # before any bulb call and that the LAN wrapper is not a
        # catch-all for our own programming errors.
        bulb = _make_apply_bulb()
        bulb.set_power.side_effect = WorkflowException("would be swallowed")
        bulb.set_color.side_effect = WorkflowException("would be swallowed")

        with pytest.raises(ValueError):
            apply_color(bulb, "not-a-real-color")

        bulb.set_power.assert_not_called()
        bulb.set_color.assert_not_called()

    def test_value_error_from_rgb_conversion_propagates(self) -> None:
        bulb = _make_apply_bulb()
        bulb.set_power.side_effect = WorkflowException("would be swallowed")

        with pytest.raises(ValueError, match=r"\[0, 255\]"):
            apply_color(bulb, [999, 0, 0])

        bulb.set_power.assert_not_called()
        bulb.set_color.assert_not_called()


# ---------------------------------------------------------------------------
# apply_color -- BaseException pass-through
# ---------------------------------------------------------------------------


class TestApplyColorBaseExceptionPassthrough:
    def test_keyboard_interrupt_from_set_power_propagates_unwrapped(
        self,
    ) -> None:
        # KeyboardInterrupt is a BaseException, not Exception, so
        # our ``except WorkflowException`` wrapper must let it
        # through. Ctrl-C during the loop must always quit cleanly.
        bulb = _make_apply_bulb()
        bulb.set_power.side_effect = KeyboardInterrupt()

        with pytest.raises(KeyboardInterrupt):
            apply_color(bulb, "red")

    def test_system_exit_from_set_color_propagates_unwrapped(self) -> None:
        bulb = _make_apply_bulb()
        bulb.set_color.side_effect = SystemExit(3)

        with pytest.raises(SystemExit) as exc_info:
            apply_color(bulb, "red")
        assert exc_info.value.code == 3
