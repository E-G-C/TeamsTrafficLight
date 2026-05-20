"""Tests for :mod:`teamtrafficlight.state`.

Covers (per Beads task ``teamTrafficLight-27o``):

* The full default-mapping table from ``specs/001-teams-traffic-light/spec.md``
    section 7 (11 rows), driven via ``pytest.mark.parametrize``. Each row gets
  a synthetic :class:`TeamsState` that should match exactly that row and no
  earlier one.
* The "teams_running=False forces presence to Offline" override.
* The built-in blue fallback for configs that omit the ``unknown`` catch-all.
* Match-rule unit tests for every axis (presence wildcard / exact, in_call
  yes/no/any, camera on/off/any).
* RGB / "off" color round-trip through the resolver (no conversion).
* First-match-wins ordering.
* :class:`TeamsState` invariants (frozen, equality).

The tests build the section-7 condition list programmatically with inline
data; they intentionally do NOT load ``config.toml.example`` so this file
remains a focused resolver test independent of the loader.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from teamtrafficlight.config import Condition
from teamtrafficlight.state import (
    BUILTIN_UNKNOWN_COLOR,
    ConditionResolver,
    ResolvedColor,
    TeamsState,
)


# ---------------------------------------------------------------------------
# Section-7 fixture: the 11 default conditions, in file/match order.
# ---------------------------------------------------------------------------


def _spec_section7_conditions() -> list[Condition]:
    """Return the 11 default conditions from spec.md section 7, in order.

    Mirrors ``config.toml.example`` line-for-line but built inline so the
    test does not depend on the loader.
    """
    return [
        Condition(name="presenting", presence="Presenting", in_call="any",
                  camera="any", color="red"),
        Condition(name="in_call_camera_on", presence="*",
                  in_call="yes", camera="on", color="red"),
        Condition(name="in_call_mic_only", presence="*",
                  in_call="yes", camera="off", color="yellow"),
        Condition(name="do_not_disturb", presence="DoNotDisturb",
                  in_call="any", camera="any", color="red"),
        Condition(name="focusing", presence="Focusing", in_call="any",
                  camera="any", color="purple"),
        Condition(name="busy", presence="Busy", in_call="no", camera="any",
                  color="orange"),
        Condition(name="away", presence="Away", in_call="any", camera="any",
                  color="yellow"),
        Condition(name="be_right_back", presence="BeRightBack",
                  in_call="any", camera="any", color="yellow"),
        Condition(name="available", presence="Available", in_call="no",
                  camera="any", color="green"),
        Condition(name="offline", presence="Offline", in_call="any",
                  camera="any", color="off"),
        Condition(name="unknown", presence="*", in_call="any", camera="any",
                  color="blue"),
    ]


@pytest.fixture
def section7_conditions() -> list[Condition]:
    """Provide the spec section-7 condition list as a fresh list each test."""
    return _spec_section7_conditions()


@pytest.fixture
def resolver() -> ConditionResolver:
    """Provide a fresh :class:`ConditionResolver` per test."""
    return ConditionResolver()


# ---------------------------------------------------------------------------
# A. Default-mapping table -- every row from spec section 7.
#
# Each parametrize entry gives a (state, expected_color, expected_name)
# triple, where ``state`` is engineered to land on exactly that row and no
# earlier one. The ``id`` is the row's condition name for readable output.
# ---------------------------------------------------------------------------


SECTION7_CASES = [
    # 1. presenting -- Presenting wins over later rules regardless of call/camera.
    pytest.param(
        TeamsState(presence="Presenting", in_call=True, camera_on=True,
                   teams_running=True),
        "red", "presenting", id="row01-presenting",
    ),
    # 2. in_call_camera_on -- any non-presenting presence + in_call + camera on.
    pytest.param(
        TeamsState(presence="Busy", in_call=True, camera_on=True,
                   teams_running=True),
        "red", "in_call_camera_on", id="row02-in_call_camera_on",
    ),
    # 3. in_call_mic_only -- any non-presenting presence + in_call + camera off.
    pytest.param(
        TeamsState(presence="Busy", in_call=True, camera_on=False,
                   teams_running=True),
        "yellow", "in_call_mic_only", id="row03-in_call_mic_only",
    ),
    # 4. do_not_disturb -- DnD beats later presence-only rules.
    pytest.param(
        TeamsState(presence="DoNotDisturb", in_call=False, camera_on=False,
                   teams_running=True),
        "red", "do_not_disturb", id="row04-do_not_disturb",
    ),
    # 5. focusing.
    pytest.param(
        TeamsState(presence="Focusing", in_call=False, camera_on=False,
                   teams_running=True),
        "purple", "focusing", id="row05-focusing",
    ),
    # 6. busy -- Busy AND not in_call.
    pytest.param(
        TeamsState(presence="Busy", in_call=False, camera_on=False,
                   teams_running=True),
        "orange", "busy", id="row06-busy",
    ),
    # 7. away.
    pytest.param(
        TeamsState(presence="Away", in_call=False, camera_on=False,
                   teams_running=True),
        "yellow", "away", id="row07-away",
    ),
    # 8. be_right_back.
    pytest.param(
        TeamsState(presence="BeRightBack", in_call=False, camera_on=False,
                   teams_running=True),
        "yellow", "be_right_back", id="row08-be_right_back",
    ),
    # 9. available -- Available AND not in_call.
    pytest.param(
        TeamsState(presence="Available", in_call=False, camera_on=False,
                   teams_running=True),
        "green", "available", id="row09-available",
    ),
    # 10. offline -- explicit Offline presence (Teams running, but signed out).
    pytest.param(
        TeamsState(presence="Offline", in_call=False, camera_on=False,
                   teams_running=True),
        "off", "offline", id="row10-offline",
    ),
    # 11. unknown -- the catch-all wildcard fires when nothing else matches.
    #     Use the literal "Unknown" presence the log tailer reports when it
    #     can't determine state.
    pytest.param(
        TeamsState(presence="Unknown", in_call=False, camera_on=False,
                   teams_running=True),
        "blue", "unknown", id="row11-unknown",
    ),
]


@pytest.mark.parametrize("state, expected_color, expected_name", SECTION7_CASES)
def test_section7_default_mapping(
    resolver: ConditionResolver,
    section7_conditions: list[Condition],
    state: TeamsState,
    expected_color: str,
    expected_name: str,
) -> None:
    """Every row of spec section 7 resolves to its documented color."""
    result = resolver.resolve(state, section7_conditions)
    assert result.color == expected_color
    assert result.matched_condition == expected_name
    assert result.is_fallback is False


@pytest.mark.parametrize(
    "camera_on, expected_color, expected_name",
    [
        (True, "red", "in_call_camera_on"),
        (False, "yellow", "in_call_mic_only"),
    ],
)
def test_busy_active_call_matches_presence_independent_call_rows(
    resolver: ConditionResolver,
    section7_conditions: list[Condition],
    camera_on: bool,
    expected_color: str,
    expected_name: str,
) -> None:
    """Busy + active call should not fall through to unknown blue."""
    state = TeamsState(
        presence="Busy",
        in_call=True,
        camera_on=camera_on,
        teams_running=True,
    )
    result = resolver.resolve(state, section7_conditions)
    assert result.color == expected_color
    assert result.matched_condition == expected_name
    assert result.is_fallback is False


# ---------------------------------------------------------------------------
# B. Override rule: teams_running=False forces presence to "Offline".
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "original_presence",
    ["Available", "Busy", "Unknown", "Presenting", "DoNotDisturb"],
)
def test_teams_not_running_forces_offline(
    resolver: ConditionResolver,
    section7_conditions: list[Condition],
    original_presence: str,
) -> None:
    """When ``teams_running`` is False, any input presence routes to ``offline``."""
    state = TeamsState(
        presence=original_presence,
        in_call=False,
        camera_on=False,
        teams_running=False,
    )
    result = resolver.resolve(state, section7_conditions)
    assert result.matched_condition == "offline"
    assert result.color == "off"
    assert result.is_fallback is False


def test_teams_not_running_does_not_mutate_input(
    resolver: ConditionResolver,
    section7_conditions: list[Condition],
) -> None:
    """The resolver must not mutate the input ``TeamsState`` (it's frozen anyway)."""
    state = TeamsState(presence="Available", in_call=False, camera_on=False,
                       teams_running=False)
    resolver.resolve(state, section7_conditions)
    # Original presence is preserved on the input object.
    assert state.presence == "Available"
    assert state.teams_running is False


def test_teams_running_true_does_not_override_presence(
    resolver: ConditionResolver,
    section7_conditions: list[Condition],
) -> None:
    """``teams_running=True`` leaves the presence untouched (sanity check)."""
    state = TeamsState(presence="Available", in_call=False, camera_on=False,
                       teams_running=True)
    result = resolver.resolve(state, section7_conditions)
    # Available + not in_call -> green, not "offline".
    assert result.matched_condition == "available"
    assert result.color == "green"


# ---------------------------------------------------------------------------
# C. Built-in blue fallback.
# ---------------------------------------------------------------------------


def test_fallback_when_no_condition_matches(resolver: ConditionResolver) -> None:
    """No matching condition -> built-in blue, ``is_fallback=True``."""
    conditions = [
        Condition(name="presenting", presence="Presenting", in_call="any",
                  camera="any", color="red"),
    ]
    state = TeamsState(presence="Busy", in_call=False, camera_on=False,
                       teams_running=True)
    result = resolver.resolve(state, conditions)
    assert result == ResolvedColor(color="blue", matched_condition=None,
                                   is_fallback=True)
    assert result.color == BUILTIN_UNKNOWN_COLOR


def test_fallback_with_empty_conditions_list(resolver: ConditionResolver) -> None:
    """Empty conditions list -> built-in fallback."""
    state = TeamsState(presence="Available", in_call=False, camera_on=False,
                       teams_running=True)
    result = resolver.resolve(state, [])
    assert result.color == BUILTIN_UNKNOWN_COLOR
    assert result.matched_condition is None
    assert result.is_fallback is True


def test_fallback_when_unknown_presence_has_no_wildcard(
    resolver: ConditionResolver,
) -> None:
    """``Unknown`` presence against conditions without ``*`` -> fallback.

    Demonstrates the safety net: section 7 row 11 (`presence = "*"`) is the
    user-supplied catch-all; if the user omits it, the resolver still emits
    a deterministic blue.
    """
    conditions = [
        Condition(name="available", presence="Available", in_call="no",
                  camera="any", color="green"),
        Condition(name="busy", presence="Busy", in_call="no", camera="any",
                  color="orange"),
    ]
    state = TeamsState(presence="Unknown", in_call=False, camera_on=False,
                       teams_running=True)
    result = resolver.resolve(state, conditions)
    assert result.is_fallback is True
    assert result.color == BUILTIN_UNKNOWN_COLOR
    assert result.matched_condition is None


def test_builtin_unknown_color_constant_is_blue() -> None:
    """The exported constant is the literal ``"blue"`` named color."""
    assert BUILTIN_UNKNOWN_COLOR == "blue"


# ---------------------------------------------------------------------------
# D. Match-rule unit tests.
# ---------------------------------------------------------------------------


CANONICAL_PRESENCES_PLUS_UNKNOWN_OFFLINE = [
    "Available", "Busy", "Away", "BeRightBack", "DoNotDisturb",
    "Offline", "Focusing", "Presenting", "InAMeeting", "OnThePhone",
    "Unknown",
]


@pytest.mark.parametrize("presence", CANONICAL_PRESENCES_PLUS_UNKNOWN_OFFLINE)
def test_presence_wildcard_matches_every_token(
    resolver: ConditionResolver, presence: str,
) -> None:
    """A condition with ``presence="*"`` matches every presence token."""
    conditions = [
        Condition(name="any_presence", presence="*", in_call="any",
                  camera="any", color="cyan"),
    ]
    state = TeamsState(presence=presence, in_call=False, camera_on=False,
                       teams_running=True)
    result = resolver.resolve(state, conditions)
    assert result.matched_condition == "any_presence"
    assert result.color == "cyan"


def test_presence_exact_match_rejects_other_tokens(
    resolver: ConditionResolver,
) -> None:
    """``cond.presence="Presenting"`` matches Presenting but not InAMeeting."""
    conditions = [
        Condition(name="only_presenting", presence="Presenting", in_call="any",
                  camera="any", color="red"),
    ]
    matches = TeamsState(presence="Presenting", in_call=False, camera_on=False,
                         teams_running=True)
    rejects = TeamsState(presence="InAMeeting", in_call=False, camera_on=False,
                         teams_running=True)
    assert resolver.resolve(matches, conditions).matched_condition == "only_presenting"
    assert resolver.resolve(rejects, conditions).is_fallback is True


@pytest.mark.parametrize("in_call_value", [True, False])
def test_in_call_any_matches_both(
    resolver: ConditionResolver, in_call_value: bool,
) -> None:
    """``cond.in_call="any"`` matches both True and False states."""
    conditions = [
        Condition(name="any_call", presence="Available", in_call="any",
                  camera="any", color="green"),
    ]
    state = TeamsState(presence="Available", in_call=in_call_value,
                       camera_on=False, teams_running=True)
    assert resolver.resolve(state, conditions).matched_condition == "any_call"


def test_in_call_yes_matches_true_rejects_false(
    resolver: ConditionResolver,
) -> None:
    """``in_call="yes"`` matches ``state.in_call=True`` only."""
    conditions = [
        Condition(name="yes_call", presence="Available", in_call="yes",
                  camera="any", color="green"),
    ]
    yes_state = TeamsState(presence="Available", in_call=True, camera_on=False,
                           teams_running=True)
    no_state = TeamsState(presence="Available", in_call=False, camera_on=False,
                          teams_running=True)
    assert resolver.resolve(yes_state, conditions).matched_condition == "yes_call"
    assert resolver.resolve(no_state, conditions).is_fallback is True


def test_in_call_no_matches_false_rejects_true(
    resolver: ConditionResolver,
) -> None:
    """``in_call="no"`` matches ``state.in_call=False`` only."""
    conditions = [
        Condition(name="no_call", presence="Available", in_call="no",
                  camera="any", color="green"),
    ]
    yes_state = TeamsState(presence="Available", in_call=True, camera_on=False,
                           teams_running=True)
    no_state = TeamsState(presence="Available", in_call=False, camera_on=False,
                          teams_running=True)
    assert resolver.resolve(no_state, conditions).matched_condition == "no_call"
    assert resolver.resolve(yes_state, conditions).is_fallback is True


@pytest.mark.parametrize("camera_on", [True, False])
def test_camera_any_matches_both(
    resolver: ConditionResolver, camera_on: bool,
) -> None:
    """``cond.camera="any"`` matches both True and False states."""
    conditions = [
        Condition(name="any_cam", presence="Available", in_call="any",
                  camera="any", color="green"),
    ]
    state = TeamsState(presence="Available", in_call=False, camera_on=camera_on,
                       teams_running=True)
    assert resolver.resolve(state, conditions).matched_condition == "any_cam"


def test_camera_on_matches_true_rejects_false(resolver: ConditionResolver) -> None:
    """``camera="on"`` matches ``state.camera_on=True`` only."""
    conditions = [
        Condition(name="cam_on", presence="Available", in_call="any",
                  camera="on", color="green"),
    ]
    on_state = TeamsState(presence="Available", in_call=False, camera_on=True,
                          teams_running=True)
    off_state = TeamsState(presence="Available", in_call=False, camera_on=False,
                           teams_running=True)
    assert resolver.resolve(on_state, conditions).matched_condition == "cam_on"
    assert resolver.resolve(off_state, conditions).is_fallback is True


def test_camera_off_matches_false_rejects_true(resolver: ConditionResolver) -> None:
    """``camera="off"`` matches ``state.camera_on=False`` only."""
    conditions = [
        Condition(name="cam_off", presence="Available", in_call="any",
                  camera="off", color="green"),
    ]
    on_state = TeamsState(presence="Available", in_call=False, camera_on=True,
                          teams_running=True)
    off_state = TeamsState(presence="Available", in_call=False, camera_on=False,
                           teams_running=True)
    assert resolver.resolve(off_state, conditions).matched_condition == "cam_off"
    assert resolver.resolve(on_state, conditions).is_fallback is True


# ---------------------------------------------------------------------------
# E. RGB / "off" color round-trip -- the resolver does not convert.
# ---------------------------------------------------------------------------


def test_rgb_tuple_color_round_trips(resolver: ConditionResolver) -> None:
    """RGB triple condition colors are returned verbatim as tuples."""
    conditions = [
        Condition(name="rgb_red", presence="Presenting", in_call="any",
                  camera="any", color=(255, 0, 0)),
    ]
    state = TeamsState(presence="Presenting", in_call=False, camera_on=False,
                       teams_running=True)
    result = resolver.resolve(state, conditions)
    assert result.color == (255, 0, 0)
    assert isinstance(result.color, tuple)
    assert result.matched_condition == "rgb_red"


def test_off_color_round_trips(resolver: ConditionResolver) -> None:
    """``color="off"`` is passed through to the output layer verbatim."""
    conditions = [
        Condition(name="lights_out", presence="Offline", in_call="any",
                  camera="any", color="off"),
    ]
    state = TeamsState(presence="Offline", in_call=False, camera_on=False,
                       teams_running=True)
    result = resolver.resolve(state, conditions)
    assert result.color == "off"
    assert result.matched_condition == "lights_out"
    assert result.is_fallback is False


# ---------------------------------------------------------------------------
# F. First-match-wins ordering.
# ---------------------------------------------------------------------------


def test_first_matching_condition_wins(resolver: ConditionResolver) -> None:
    """When two conditions match, only the first one is returned."""
    conditions = [
        Condition(name="first", presence="*", in_call="any", camera="any",
                  color="red"),
        Condition(name="second", presence="*", in_call="any", camera="any",
                  color="green"),
    ]
    state = TeamsState(presence="Available", in_call=False, camera_on=False,
                       teams_running=True)
    result = resolver.resolve(state, conditions)
    assert result.matched_condition == "first"
    assert result.color == "red"


def test_reversing_order_flips_the_winner(resolver: ConditionResolver) -> None:
    """Reversing the conditions list flips which row wins (order matters)."""
    a = Condition(name="alpha", presence="*", in_call="any", camera="any",
                  color="red")
    b = Condition(name="beta", presence="*", in_call="any", camera="any",
                  color="green")
    state = TeamsState(presence="Available", in_call=False, camera_on=False,
                       teams_running=True)
    assert resolver.resolve(state, [a, b]).matched_condition == "alpha"
    assert resolver.resolve(state, [b, a]).matched_condition == "beta"


def test_specific_before_wildcard_takes_specific(
    resolver: ConditionResolver,
) -> None:
    """Specific row before wildcard wins; the wildcard never fires."""
    conditions = [
        Condition(name="specific_busy", presence="Busy", in_call="any",
                  camera="any", color="orange"),
        Condition(name="catch_all", presence="*", in_call="any", camera="any",
                  color="blue"),
    ]
    state = TeamsState(presence="Busy", in_call=True, camera_on=False,
                       teams_running=True)
    result = resolver.resolve(state, conditions)
    assert result.matched_condition == "specific_busy"
    assert result.color == "orange"


# ---------------------------------------------------------------------------
# G. TeamsState invariants.
# ---------------------------------------------------------------------------


def test_teams_state_construction() -> None:
    """Constructing a TeamsState with the documented field types works."""
    state = TeamsState(presence="Presenting", in_call=True, camera_on=True,
                       teams_running=True)
    assert state.presence == "Presenting"
    assert state.in_call is True
    assert state.camera_on is True
    assert state.teams_running is True


def test_teams_state_is_frozen() -> None:
    """TeamsState is a frozen dataclass; attribute assignment raises."""
    state = TeamsState(presence="Presenting", in_call=True, camera_on=True,
                       teams_running=True)
    with pytest.raises(FrozenInstanceError):
        state.presence = "Other"  # type: ignore[misc]


def test_teams_state_equality() -> None:
    """Two TeamsState values with identical fields compare equal."""
    a = TeamsState(presence="Available", in_call=False, camera_on=False,
                   teams_running=True)
    b = TeamsState(presence="Available", in_call=False, camera_on=False,
                   teams_running=True)
    c = TeamsState(presence="Busy", in_call=False, camera_on=False,
                   teams_running=True)
    assert a == b
    assert a != c
    assert hash(a) == hash(b)


def test_resolved_color_is_frozen() -> None:
    """ResolvedColor is also a frozen dataclass."""
    rc = ResolvedColor(color="red", matched_condition="presenting",
                       is_fallback=False)
    with pytest.raises(FrozenInstanceError):
        rc.color = "green"  # type: ignore[misc]


def test_resolved_color_equality() -> None:
    """Two ResolvedColor values with identical fields compare equal."""
    a = ResolvedColor(color="red", matched_condition="presenting",
                      is_fallback=False)
    b = ResolvedColor(color="red", matched_condition="presenting",
                      is_fallback=False)
    c = ResolvedColor(color="blue", matched_condition=None, is_fallback=True)
    assert a == b
    assert a != c
