"""Tests for :mod:`teamtrafficlight.detectors.teams_log` pattern matchers.

Covers (per Beads task ``teamTrafficLight-2fa`` / T006):

* The three presence regexes -- ``Setting the taskbar overlay icon - ``,
  ``StatusIndicatorStateService: Added ``, and the ``Added NewActivity``
  variant -- correctly capture each of the 10 canonical tokens.
* Non-canonical tokens, bare-token noise lines, and the structural
  ambiguity between ``Added <Status>`` and
  ``Added NewActivity (current state: <Status> ...)`` are all rejected
  or routed to the correct regex.
* Each of the 3 in-call substrings, each of the 3 not-in-call
  substrings, and the incoming-ring substring is classified correctly
  by :func:`scan_lines`.
* Incoming-ring events increment :attr:`LogScanResult.incoming_ring_count`
  but leave :attr:`LogScanResult.latest_in_call` untouched.
* The "most recent match wins" rule from plan.md section 4.1 holds
  independently for presence and in-call state.

All tests are pure: no temp files, no fake clocks. ``scan_lines`` is a
pure function over an iterable of strings.
"""

from __future__ import annotations

import pytest

from teamtrafficlight.detectors.teams_log import (
    CANONICAL_PRESENCE_TOKENS,
    LogScanResult,
    scan_lines,
)


# ---------------------------------------------------------------------------
# Helpers / sample-line builders
# ---------------------------------------------------------------------------


def _overlay_line(token: str) -> str:
    """Return a sample classic-Teams overlay-icon log line for ``token``."""
    return (
        f"Mon Jan  1 00:00:00 2024 INFO -- Setting the taskbar overlay "
        f"icon - {token} (foo)"
    )


def _added_line(token: str) -> str:
    """Return a sample ``Added <Status>`` log line for ``token``."""
    return (
        f"Mon Jan  1 00:00:00 2024 INFO StatusIndicatorStateService: "
        f"Added {token}, new state etc"
    )


def _newactivity_line(token: str) -> str:
    """Return a sample ``Added NewActivity`` log line for ``token``."""
    return (
        f"Mon Jan  1 00:00:00 2024 INFO StatusIndicatorStateService: "
        f"Added NewActivity (current state: {token} -> NewActivity, "
        f"new state: NewActivity)"
    )


# Activity-line builders. They emit lines that wrap the canonical
# substrings in a realistic-looking log prefix so substring matching is
# exercised end-to-end (rather than against a bare needle).
def _in_call_line(needle: str) -> str:
    return f"Mon Jan  1 00:00:00 2024 INFO call.module -- {needle}"


def _not_in_call_line(needle: str) -> str:
    return f"Mon Jan  1 00:00:00 2024 INFO call.module -- {needle}"


_RING_LINE = (
    "Mon Jan  1 00:00:00 2024 INFO notification -- "
    "Attempting to play audio for notification type 1"
)


# ---------------------------------------------------------------------------
# Sanity: the exported constant matches the spec
# ---------------------------------------------------------------------------


class TestCanonicalTokens:
    def test_ten_tokens_exposed(self) -> None:
        assert len(CANONICAL_PRESENCE_TOKENS) == 10

    def test_exact_spec_set(self) -> None:
        # FR-2 / spec.md section 6 token list. Order is not asserted;
        # set equality is what callers depend on.
        assert set(CANONICAL_PRESENCE_TOKENS) == {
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


# ---------------------------------------------------------------------------
# Presence regexes -- every token round-trips through every shape
# ---------------------------------------------------------------------------


class TestPresenceRegexAcceptance:
    @pytest.mark.parametrize("token", CANONICAL_PRESENCE_TOKENS)
    def test_overlay_line_matches_every_token(self, token: str) -> None:
        result = scan_lines([_overlay_line(token)])
        assert result.latest_presence == token
        assert result.latest_in_call is None
        assert result.incoming_ring_count == 0

    @pytest.mark.parametrize("token", CANONICAL_PRESENCE_TOKENS)
    def test_added_line_matches_every_token(self, token: str) -> None:
        result = scan_lines([_added_line(token)])
        assert result.latest_presence == token

    @pytest.mark.parametrize("token", CANONICAL_PRESENCE_TOKENS)
    def test_newactivity_line_matches_every_token(self, token: str) -> None:
        result = scan_lines([_newactivity_line(token)])
        # Critical: we capture the *previous* status, not the literal
        # 'NewActivity'.
        assert result.latest_presence == token
        assert result.latest_presence != "NewActivity"


# ---------------------------------------------------------------------------
# Presence regexes -- noise / negative cases
# ---------------------------------------------------------------------------


class TestPresenceRegexRejection:
    @pytest.mark.parametrize(
        "bad_token",
        ["Hibernating", "Online", "Reachable", "NewActivity", "Available2", "available"],
    )
    def test_overlay_line_rejects_non_canonical_token(
        self, bad_token: str
    ) -> None:
        # Same shape as the overlay regex but with a non-canonical word
        # in the token slot. Must NOT produce a presence event.
        line = (
            f"Mon Jan  1 00:00:00 2024 INFO -- Setting the taskbar "
            f"overlay icon - {bad_token} (foo)"
        )
        assert scan_lines([line]).latest_presence is None

    @pytest.mark.parametrize(
        "bad_token", ["Hibernating", "Online", "Available2", "available"]
    )
    def test_added_line_rejects_non_canonical_token(self, bad_token: str) -> None:
        line = (
            f"Mon Jan  1 00:00:00 2024 INFO "
            f"StatusIndicatorStateService: Added {bad_token}, new state"
        )
        assert scan_lines([line]).latest_presence is None

    def test_bare_token_in_unrelated_text_is_not_a_presence_event(self) -> None:
        noise = [
            "User clicked Busy button",
            "Last status was Available before reset",
            "Set DoNotDisturb mode from the menu",
            "OnThePhone notification dismissed",
            "Available: yes",
        ]
        result = scan_lines(noise)
        assert result.latest_presence is None
        assert result.latest_in_call is None
        assert result.incoming_ring_count == 0


# ---------------------------------------------------------------------------
# Disambiguation: 'Added <Status>' vs 'Added NewActivity (current state: ...)'
# ---------------------------------------------------------------------------


class TestAddedVsNewActivityDisambiguation:
    def test_added_regex_does_not_steal_newactivity_line(self) -> None:
        # The NewActivity line *contains* a canonical token (the
        # previous state). The plain 'Added <Status>' regex must NOT
        # match it on that incidental occurrence; only the NewActivity
        # regex should fire, and it should report the previous status.
        line = _newactivity_line("Available")
        result = scan_lines([line])
        assert result.latest_presence == "Available"

    def test_newactivity_line_alone_reports_previous_status(self) -> None:
        # Spelled-out from the task description: the captured token on
        # an Added NewActivity line is 'Focusing' (the previous
        # status), not the literal 'NewActivity'.
        line = _newactivity_line("Focusing")
        assert scan_lines([line]).latest_presence == "Focusing"

    def test_added_line_for_token_still_matches_when_not_newactivity(
        self,
    ) -> None:
        # Sanity: the bare Added regex is still useful for actual
        # 'Added <Status>' lines.
        assert scan_lines([_added_line("Presenting")]).latest_presence == "Presenting"



# ---------------------------------------------------------------------------
# New Teams presence shapes (regression for teamTrafficLight-awi)
# ---------------------------------------------------------------------------


def _new_teams_userdata_line(token: str) -> str:
    return (
        "2026-05-18T19:03:01.000Z INFO UserDataGlobalState "
        f"state update {{ availability: {token}, activity: InAMeeting }}"
    )


def _new_teams_taskbar_module_line(token: str) -> str:
    return (
        "2026-05-18T19:03:02.000Z INFO TaskbarModule "
        f"overlay: updating shell overlay with status {token}"
    )


def _new_teams_badge_legacy_line(token: str) -> str:
    return (
        "2026-05-18T19:03:03.000Z INFO TaskbarBadgeServiceLegacy "
        f"set badge overlay status {token}"
    )


def _new_teams_set_overlay_line(token: str) -> str:
    return (
        "2026-05-18T19:03:04.000Z INFO SetTaskbarIconOverlay "
        f"called with status {token}"
    )


def _new_teams_user_presence_action_line(token: str) -> str:
    return (
        "2026-05-18T19:03:05.000Z INFO UserPresenceAction: "
        "{cloud_context: msa-teams, previousAvailability: Available, "
        f"availability: {token}}}"
    )


class TestNewTeamsPresenceShapes:
    @pytest.mark.parametrize(
        "line",
        [
            _new_teams_userdata_line("Busy"),
            _new_teams_taskbar_module_line("Busy"),
            _new_teams_badge_legacy_line("Busy"),
            _new_teams_set_overlay_line("Busy"),
            _new_teams_user_presence_action_line("Busy"),
        ],
    )
    def test_new_teams_busy_shapes_are_presence_events(self, line: str) -> None:
        result = scan_lines([line])

        assert result.latest_presence == "Busy"
        assert result.latest_in_call is None
        assert result.incoming_ring_count == 0

    def test_new_teams_recency_across_state_and_taskbar_shapes(self) -> None:
        batch = [
            _new_teams_userdata_line("Available"),
            _new_teams_taskbar_module_line("Busy"),
        ]

        assert scan_lines(batch).latest_presence == "Busy"

    @pytest.mark.parametrize(
        "noise",
        [
            "2026-05-18 INFO RandomModule payload { availability: Busy }",
            "2026-05-18 INFO RandomModule payload status Busy",
            "2026-05-18 INFO UserPresenceAction: {availability: Busy}",
        ],
    )
    def test_generic_availability_or_status_noise_is_ignored(self, noise: str) -> None:
        assert scan_lines([noise]).latest_presence is None

# ---------------------------------------------------------------------------
# Activity matchers -- each in-call / not-in-call substring is recognized
# ---------------------------------------------------------------------------


_IN_CALL_SAMPLES: list[str] = [
    "Pausing daemon App updates",
    "SfB:TeamsActiveCall",
    "name: desktop_call_state_change_send, isOngoing: true",
]

_NOT_IN_CALL_SAMPLES: list[str] = [
    "Resuming daemon App updates",
    "SfB:TeamsNoCall",
    "name: desktop_call_state_change_send, isOngoing: false",
]


_NEW_TEAMS_IN_CALL_LINES: list[str] = [
    (
        "2026-05-18T19:03:06.000Z INFO CallingService "
        "NotifyCallActive callId=<redacted>"
    ),
    (
        "2026-05-18T19:03:07.000Z INFO TeamsCallTracker "
        "state update { isInCall: true, isVideoOn: false }"
    ),
    (
        "2026-05-18T19:03:08.000Z INFO CallInfo "
        "changed { callId: <redacted>, isOngoing: true }"
    ),
]

_NEW_TEAMS_NOT_IN_CALL_LINES: list[str] = [
    (
        "2026-05-18T19:14:06.000Z INFO CallingService "
        "NotifyCallEnded callId=<redacted>"
    ),
    (
        "2026-05-18T19:14:07.000Z INFO calling_call_disconnected "
        "reason=local_hangup"
    ),
    (
        "2026-05-18T19:14:08.000Z INFO TeamsCallTracker "
        "state update { isInCall: false, isVideoOn: false }"
    ),
    (
        "2026-05-18T19:14:09.000Z INFO CallInfo "
        "changed { callId: <redacted>, isOngoing: false }"
    ),
]


class TestActivityMatchers:
    @pytest.mark.parametrize("needle", _IN_CALL_SAMPLES)
    def test_each_in_call_substring_yields_true(self, needle: str) -> None:
        result = scan_lines([_in_call_line(needle)])
        assert result.latest_in_call is True
        assert result.latest_presence is None
        assert result.incoming_ring_count == 0

    @pytest.mark.parametrize("needle", _NOT_IN_CALL_SAMPLES)
    def test_each_not_in_call_substring_yields_false(self, needle: str) -> None:
        result = scan_lines([_not_in_call_line(needle)])
        assert result.latest_in_call is False
        assert result.latest_presence is None
        assert result.incoming_ring_count == 0

    @pytest.mark.parametrize("line", _NEW_TEAMS_IN_CALL_LINES)
    def test_new_teams_call_lifecycle_start_yields_true(self, line: str) -> None:
        result = scan_lines([line])
        assert result.latest_in_call is True
        assert result.latest_presence is None
        assert result.incoming_ring_count == 0

    @pytest.mark.parametrize("line", _NEW_TEAMS_NOT_IN_CALL_LINES)
    def test_new_teams_call_lifecycle_end_yields_false(self, line: str) -> None:
        result = scan_lines([line])
        assert result.latest_in_call is False
        assert result.latest_presence is None
        assert result.incoming_ring_count == 0

    def test_new_teams_call_lifecycle_recency_wins(self) -> None:
        batch = [
            _NEW_TEAMS_IN_CALL_LINES[0],
            _NEW_TEAMS_NOT_IN_CALL_LINES[0],
            _NEW_TEAMS_IN_CALL_LINES[1],
        ]

        assert scan_lines(batch).latest_in_call is True

    @pytest.mark.parametrize(
        "noise",
        [
            "2026-05-18 INFO RandomModule NotifyCallActiveButNotTheEvent",
            "2026-05-18 INFO RandomModule CallInfo cache warmup only",
            "2026-05-18 INFO TeamsCallTracker state update { isVideoOn: true }",
            "2026-05-18 INFO RandomModule calling_call_disconnectedness metric",
        ],
    )
    def test_new_teams_call_noise_is_ignored(self, noise: str) -> None:
        assert scan_lines([noise]).latest_in_call is None

    def test_isOngoing_true_is_in_call_isOngoing_false_is_not_in_call(self) -> None:
        # Guards against an accidental ``true``/``false`` substring
        # collision (since 'true' is a substring of '...isOngoing: true').
        true_line = _in_call_line(
            "name: desktop_call_state_change_send, isOngoing: true"
        )
        false_line = _not_in_call_line(
            "name: desktop_call_state_change_send, isOngoing: false"
        )
        assert scan_lines([true_line]).latest_in_call is True
        assert scan_lines([false_line]).latest_in_call is False

    def test_unrecognized_activity_line_is_ignored(self) -> None:
        result = scan_lines(["Random log line about nothing in particular"])
        assert result == LogScanResult(
            latest_presence=None,
            latest_in_call=None,
            incoming_ring_count=0,
        )


# ---------------------------------------------------------------------------
# Incoming-ring handling
# ---------------------------------------------------------------------------


class TestIncomingRing:
    def test_single_ring_line_increments_count_only(self) -> None:
        result = scan_lines([_RING_LINE])
        assert result.incoming_ring_count == 1
        assert result.latest_in_call is None
        assert result.latest_presence is None

    def test_multiple_ring_lines_accumulate(self) -> None:
        result = scan_lines([_RING_LINE, _RING_LINE, _RING_LINE])
        assert result.incoming_ring_count == 3
        assert result.latest_in_call is None

    def test_ring_does_not_clear_a_prior_in_call_state(self) -> None:
        # ring after an in-call event leaves in_call=True intact.
        batch = [_in_call_line("SfB:TeamsActiveCall"), _RING_LINE]
        result = scan_lines(batch)
        assert result.latest_in_call is True
        assert result.incoming_ring_count == 1

    def test_mixed_ring_in_call_not_in_call_recency_and_count(self) -> None:
        # Spelled-out scenario from the task description:
        # ring, in-call, not-in-call, ring, in-call
        # -> latest_in_call = True (last in-call event wins),
        #    incoming_ring_count = 2.
        batch = [
            _RING_LINE,
            _in_call_line("Pausing daemon App updates"),
            _not_in_call_line("Resuming daemon App updates"),
            _RING_LINE,
            _in_call_line("SfB:TeamsActiveCall"),
        ]
        result = scan_lines(batch)
        assert result.latest_in_call is True
        assert result.incoming_ring_count == 2


# ---------------------------------------------------------------------------
# Recency rule
# ---------------------------------------------------------------------------


class TestRecencyRule:
    def test_latest_presence_wins_over_earlier_presence(self) -> None:
        batch = [_overlay_line("Available"), _overlay_line("Busy")]
        assert scan_lines(batch).latest_presence == "Busy"

    def test_latest_presence_across_regex_shapes(self) -> None:
        # Same recency rule even when the events come through different
        # regex shapes.
        batch = [
            _overlay_line("Available"),
            _added_line("Focusing"),
            _newactivity_line("DoNotDisturb"),
        ]
        assert scan_lines(batch).latest_presence == "DoNotDisturb"

    def test_latest_in_call_wins_over_earlier_in_call(self) -> None:
        batch = [
            _in_call_line("SfB:TeamsActiveCall"),
            _not_in_call_line("SfB:TeamsNoCall"),
        ]
        assert scan_lines(batch).latest_in_call is False

    def test_in_call_after_not_in_call_wins(self) -> None:
        batch = [
            _not_in_call_line("Resuming daemon App updates"),
            _in_call_line("Pausing daemon App updates"),
        ]
        assert scan_lines(batch).latest_in_call is True

    def test_intervening_noise_does_not_reset_presence(self) -> None:
        # Presence event, then a non-presence non-activity line, then
        # another presence event -> the second presence wins.
        batch = [
            _overlay_line("Available"),
            "this line means nothing to us",
            _overlay_line("Presenting"),
        ]
        assert scan_lines(batch).latest_presence == "Presenting"

    def test_presence_and_activity_are_independent(self) -> None:
        # Batch mixing presence + activity + noise: both
        # latest_presence and latest_in_call get the *most recent*
        # value from their respective streams, and noise is ignored.
        batch = [
            _overlay_line("Available"),
            _in_call_line("Pausing daemon App updates"),
            "noise",
            _added_line("Busy"),
            _not_in_call_line("Resuming daemon App updates"),
            "more noise",
        ]
        result = scan_lines(batch)
        assert result.latest_presence == "Busy"
        assert result.latest_in_call is False
        assert result.incoming_ring_count == 0


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_empty_batch_returns_all_none(self) -> None:
        assert scan_lines([]) == LogScanResult(
            latest_presence=None,
            latest_in_call=None,
            incoming_ring_count=0,
        )

    def test_only_ring_lines_leaves_presence_and_in_call_none(self) -> None:
        result = scan_lines([_RING_LINE, _RING_LINE])
        assert result.latest_presence is None
        assert result.latest_in_call is None
        assert result.incoming_ring_count == 2

    def test_only_noise_returns_all_none(self) -> None:
        result = scan_lines(["foo", "bar", "baz"])
        assert result == LogScanResult(
            latest_presence=None,
            latest_in_call=None,
            incoming_ring_count=0,
        )

    def test_in_call_event_alone_leaves_presence_none(self) -> None:
        # Confirms 'no presence event' surfaces as None so the state
        # engine can retain its previous presence value.
        result = scan_lines([_in_call_line("SfB:TeamsActiveCall")])
        assert result.latest_presence is None
        assert result.latest_in_call is True

    def test_presence_event_alone_leaves_in_call_none(self) -> None:
        # And the symmetric case: a presence event does not invent an
        # in-call value.
        result = scan_lines([_overlay_line("Available")])
        assert result.latest_presence == "Available"
        assert result.latest_in_call is None

    def test_result_is_frozen(self) -> None:
        # LogScanResult is a frozen dataclass -- mutation must raise.
        result = scan_lines([])
        with pytest.raises(Exception):
            result.latest_presence = "Busy"  # type: ignore[misc]

    def test_scan_lines_accepts_a_generator(self) -> None:
        # The API takes an Iterable, not just a list. Generators are
        # consumed exactly once and must work fine.
        def gen():
            yield _overlay_line("Available")
            yield _overlay_line("Busy")

        assert scan_lines(gen()).latest_presence == "Busy"
