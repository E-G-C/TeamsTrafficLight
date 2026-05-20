"""Tests for :mod:`teamtrafficlight.cli`.

Covers (per Beads task ``teamTrafficLight-cyn`` / T012):

* :class:`CameraGate` direct unit tests: in-call always opens, off-and-
  never-on closes, off-but-within-grace opens, off-but-grace-expired
  closes, transitions clear the marker, etc.
* :func:`run_loop` transition throttling: same color across cycles
  emits exactly one bulb command, color changes emit in order.
* :func:`run_loop` camera-gate integration: camera detector is called
  every cycle while in-call, never while idle, and across the 30 s
  grace window after a camera-off transition.
* :func:`run_loop` exception tolerance per plan §9: log / process /
  camera / resolver / apply_color exceptions are logged and swallowed;
  the loop continues to the next cycle.
* :func:`run_loop` ``teams_running=False`` propagation: the process
  detector's ``False`` flows through to :class:`TeamsState` and the
  resolver's Offline-override rule selects the Offline-mapped
  condition.
* :func:`run_loop` ``stop_event`` termination semantics.
* :func:`run_loop` sleep contract: the injected ``sleep`` is called
  with ``config.poll_interval_seconds`` exactly once per cycle.
* The INFO transition log shape (the literal ``color transition:``
  prefix plus the documented fields) emitted by :func:`_log_transition`.

All tests stub every detector and the bulb. No real LIFX traffic, no
real ``lifxlan`` construction, no real ``winreg``, no real ``psutil``,
no real ``time.sleep``. Tests run in milliseconds on any OS.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Callable

import pytest

from teamtrafficlight import cli
from teamtrafficlight.cli import (
    CAMERA_GRACE_SECONDS,
    DEFAULT_CAMERA_FAILURE_ON,
    DEFAULT_LOG_FAILURE_IN_CALL,
    DEFAULT_PROCESS_FAILURE_RUNNING,
    DEFAULT_UNKNOWN_PRESENCE,
    CameraGate,
    LogReading,
    run_loop,
)
from teamtrafficlight.config import Condition, ConfigResult
from teamtrafficlight.state import (
    BUILTIN_UNKNOWN_COLOR,
    ConditionResolver,
    ResolvedColor,
    TeamsState,
)


_LOGGER_NAME = "teamtrafficlight.cli"


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def _make_config(
    *,
    conditions: list[Condition] | None = None,
    poll_interval_seconds: int = 5,
) -> ConfigResult:
    """Build a :class:`ConfigResult` with sensible defaults for tests.

    The default ``conditions`` cover every presence value used by the
    transition tests so the resolver always finds a real match (rather
    than falling through to the built-in unknown color). Individual
    tests override this when they want fallback behavior.
    """
    if conditions is None:
        conditions = [
            Condition(
                name="available_idle",
                presence="Available",
                in_call="no",
                camera="any",
                color="green",
            ),
            Condition(
                name="busy_idle",
                presence="Busy",
                in_call="any",
                camera="any",
                color="red",
            ),
            Condition(
                name="away_idle",
                presence="Away",
                in_call="any",
                camera="any",
                color="yellow",
            ),
            Condition(
                name="offline_fallback",
                presence="Offline",
                in_call="any",
                camera="any",
                color="off",
            ),
            Condition(
                name="catch_all",
                presence="*",
                in_call="any",
                camera="any",
                color="purple",
            ),
        ]
    return ConfigResult(
        path=Path("test://config"),
        poll_interval_seconds=poll_interval_seconds,
        bulb_label=None,
        bulb_mac=None,
        conditions=conditions,
    )


class _FakeBulb:
    """Stand-in for a ``lifxlan`` ``Light``.

    The default :func:`apply_color` path calls ``set_power("on")`` then
    ``set_color(<hsbk>)``. Tests in this file mostly stub out
    :func:`cli.apply_color` itself, so the bulb's methods are rarely
    invoked -- but we still expose them as no-ops so a test that lets
    the real ``apply_color`` run does not blow up.
    """

    def __init__(self, label: str = "test-bulb") -> None:
        self._label = label
        self.calls: list[tuple[str, Any]] = []

    def get_label(self) -> str:  # pragma: no cover - belt-and-braces
        return self._label

    def set_power(self, value: Any) -> None:
        self.calls.append(("set_power", value))

    def set_color(self, value: Any) -> None:
        self.calls.append(("set_color", value))


class _ScriptedSequence:
    """Iterator-like callable that returns the next value on each call.

    Once the script is exhausted the last value repeats forever. Tests
    use this to drive the log / process / camera detectors through a
    scripted sequence of cycles.
    """

    def __init__(self, values: list[Any]) -> None:
        if not values:
            raise ValueError("scripted sequence requires at least one value")
        self._values = list(values)
        self._idx = 0
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        if self._idx < len(self._values):
            value = self._values[self._idx]
            self._idx += 1
        else:
            value = self._values[-1]
        return value


class _CycleStopper:
    """Sleep stub that sets ``stop_event`` after a fixed number of cycles.

    Records the argument passed to each :func:`sleep` call so tests can
    assert the loop sleeps with the configured ``poll_interval_seconds``.
    """

    def __init__(self, stop_event: threading.Event, max_cycles: int) -> None:
        self._stop_event = stop_event
        self._max_cycles = max_cycles
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        if len(self.calls) >= self._max_cycles:
            self._stop_event.set()


class _ScriptedClock:
    """Monotonic clock stub that returns a scripted sequence of values.

    Each call returns the next scripted value; once exhausted the last
    value repeats. Used to drive the :class:`CameraGate` across the
    30-second grace window without real sleeping.
    """

    def __init__(self, ticks: list[float]) -> None:
        if not ticks:
            raise ValueError("scripted clock requires at least one tick")
        self._ticks = list(ticks)
        self._idx = 0

    def __call__(self) -> float:
        if self._idx < len(self._ticks):
            value = self._ticks[self._idx]
            self._idx += 1
        else:
            value = self._ticks[-1]
        return value


def _constant_log(reading: LogReading) -> Callable[[], LogReading]:
    """Return a log-detector callable that always yields ``reading``."""

    def detector() -> LogReading:
        return reading

    return detector


def _constant_bool(value: bool) -> Callable[[], bool]:
    """Return a process- or camera-detector callable that always yields ``value``."""

    def detector() -> bool:
        return value

    return detector


# ---------------------------------------------------------------------------
# Public surface sanity
# ---------------------------------------------------------------------------


class TestModuleSurface:
    """Lock down the names T013 / tests are documented to import."""

    def test_public_exports(self) -> None:
        # T013 imports run_loop; tests import CameraGate and the default
        # constants. T013 extended the surface with the orchestrator
        # entry point, the SIGINT-handler / bulb-restore helpers, and
        # the StatefulLogDetector wrapper. Anything outside this set
        # should not be relied on.
        assert set(cli.__all__) == {
            # --- T012 surface (locked) ---
            "CAMERA_GRACE_SECONDS",
            "DEFAULT_UNKNOWN_PRESENCE",
            "DEFAULT_LOG_FAILURE_IN_CALL",
            "DEFAULT_PROCESS_FAILURE_RUNNING",
            "DEFAULT_CAMERA_FAILURE_ON",
            "CameraGate",
            "LogReading",
            "run_loop",
            # --- T013 additions (teamTrafficLight-4e0) ---
            "EXIT_OK",
            "EXIT_CONFIG_ERROR",
            "EXIT_BULB_UNAVAILABLE",
            "StatefulLogDetector",
            "RotatingLogDetector",
            "capture_bulb_state",
            "install_sigint_handler",
            "main",
            "make_log_detector",
            "parse_args",
            "resolve_config_path",
            "restore_bulb_state",
        }

    def test_camera_grace_seconds_is_thirty(self) -> None:
        # Spec / plan §4.3 fixes this at 30 s; lock the constant.
        assert CAMERA_GRACE_SECONDS == 30.0

    def test_default_constants_have_documented_values(self) -> None:
        # The three safe-default values the loop substitutes when a
        # detector raises. T013 documents them in operator-facing copy.
        assert DEFAULT_UNKNOWN_PRESENCE == "Unknown"
        assert DEFAULT_LOG_FAILURE_IN_CALL is False
        assert DEFAULT_PROCESS_FAILURE_RUNNING is True
        assert DEFAULT_CAMERA_FAILURE_ON is False

    def test_apply_color_is_module_attribute(self) -> None:
        # The monkeypatch test strategy presumes ``cli.apply_color`` is
        # a replaceable module-level binding. Lock that fact.
        assert hasattr(cli, "apply_color")
        assert callable(cli.apply_color)


# ---------------------------------------------------------------------------
# CameraGate direct unit tests (plan §4.3)
# ---------------------------------------------------------------------------


class TestCameraGate:
    """Pure unit tests for the :class:`CameraGate` decision function."""

    def test_in_call_always_opens_regardless_of_state(self) -> None:
        # Brand-new gate, never seen a transition: in-call must open.
        gate = CameraGate()
        assert gate.should_poll(in_call=True, now_monotonic=0.0) is True

    def test_in_call_opens_even_after_grace_expired(self) -> None:
        # Pre-seed an old off-transition far past the grace window.
        gate = CameraGate()
        gate.record_observation(camera_on=True, now_monotonic=0.0)
        gate.record_observation(camera_on=False, now_monotonic=1.0)
        # Now 9999 s later -- grace long gone, but in-call wins.
        assert gate.should_poll(in_call=True, now_monotonic=9999.0) is True

    def test_idle_with_no_prior_observation_stays_closed(self) -> None:
        # No camera-off has ever been observed: gate stays closed.
        gate = CameraGate()
        assert gate.should_poll(in_call=False, now_monotonic=0.0) is False

    def test_idle_within_grace_window_opens(self) -> None:
        # Camera went on at t=0, then off at t=10. We're now at t=20
        # -- 10 s after the off transition, well within 30 s grace.
        gate = CameraGate()
        gate.record_observation(camera_on=True, now_monotonic=0.0)
        gate.record_observation(camera_on=False, now_monotonic=10.0)
        assert gate.should_poll(in_call=False, now_monotonic=20.0) is True

    def test_idle_exactly_at_grace_boundary_opens(self) -> None:
        # Boundary check: elapsed == grace_seconds is still inside.
        gate = CameraGate()
        gate.record_observation(camera_on=True, now_monotonic=0.0)
        gate.record_observation(camera_on=False, now_monotonic=10.0)
        boundary = 10.0 + CAMERA_GRACE_SECONDS
        assert gate.should_poll(in_call=False, now_monotonic=boundary) is True

    def test_idle_just_past_grace_boundary_closes(self) -> None:
        gate = CameraGate()
        gate.record_observation(camera_on=True, now_monotonic=0.0)
        gate.record_observation(camera_on=False, now_monotonic=10.0)
        past = 10.0 + CAMERA_GRACE_SECONDS + 0.001
        assert gate.should_poll(in_call=False, now_monotonic=past) is False

    def test_camera_back_on_clears_the_grace_marker(self) -> None:
        # Off transition opens grace; subsequent on observation clears
        # it so a later idle cycle is closed (the camera is on, no
        # reason to keep polling once we know it's on -- and then it
        # might go off later, restarting the grace).
        gate = CameraGate()
        gate.record_observation(camera_on=True, now_monotonic=0.0)
        gate.record_observation(camera_on=False, now_monotonic=5.0)
        # Grace open at t=10.
        assert gate.should_poll(in_call=False, now_monotonic=10.0) is True
        # Camera comes back on at t=15.
        gate.record_observation(camera_on=True, now_monotonic=15.0)
        # Now idle at t=16: with no recent off, the gate is closed.
        assert gate.should_poll(in_call=False, now_monotonic=16.0) is False

    def test_steady_off_keeps_original_transition_timestamp(self) -> None:
        # Two consecutive False observations should NOT reset the
        # grace timer to the second one -- the grace window is fixed
        # to the original transition.
        gate = CameraGate()
        gate.record_observation(camera_on=True, now_monotonic=0.0)
        gate.record_observation(camera_on=False, now_monotonic=5.0)
        gate.record_observation(camera_on=False, now_monotonic=20.0)
        # 35 s after the original off-transition: just past grace.
        elapsed = 5.0 + CAMERA_GRACE_SECONDS + 0.1
        assert gate.should_poll(in_call=False, now_monotonic=elapsed) is False

    def test_no_prior_on_then_off_does_not_open_grace(self) -> None:
        # If the very first observation is False (gate never saw the
        # camera come on), there is no transition and no grace window.
        gate = CameraGate()
        gate.record_observation(camera_on=False, now_monotonic=5.0)
        assert gate.should_poll(in_call=False, now_monotonic=6.0) is False

    def test_default_grace_seconds_constant(self) -> None:
        # A bare-defaults gate must use the module-level constant.
        assert CameraGate().grace_seconds == CAMERA_GRACE_SECONDS

    def test_custom_grace_seconds_honored(self) -> None:
        # Constructor override applies to should_poll's boundary math.
        gate = CameraGate(grace_seconds=5.0)
        gate.record_observation(camera_on=True, now_monotonic=0.0)
        gate.record_observation(camera_on=False, now_monotonic=0.0)
        assert gate.should_poll(in_call=False, now_monotonic=4.0) is True
        assert gate.should_poll(in_call=False, now_monotonic=6.0) is False


# ---------------------------------------------------------------------------
# run_loop transition throttling (plan §6)
# ---------------------------------------------------------------------------


class TestRunLoopTransitions:
    """The transition-throttle rule: same color = no command."""

    def test_same_color_for_five_cycles_emits_one_command(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # ARRANGE: Available + idle -> green on every cycle.
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=5)

        apply_calls: list[Any] = []

        def fake_apply_color(_bulb: Any, color: Any) -> None:
            apply_calls.append(color)

        monkeypatch.setattr(cli, "apply_color", fake_apply_color)

        # ACT
        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=_constant_log(("Available", False)),
            process_detector=_constant_bool(True),
            camera_detector=_constant_bool(False),
            sleep=sleep_stub,
            clock=lambda: 0.0,
        )

        # ASSERT
        assert apply_calls == ["green"]
        assert len(sleep_stub.calls) == 5

    def test_color_sequence_emits_each_change_in_order(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # ARRANGE: scripted presence sequence drives the resolver
        # through green -> red -> red -> yellow over four cycles.
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=4)

        scripted_log: _ScriptedSequence = _ScriptedSequence(
            [
                ("Available", False),  # -> green
                ("Busy", False),       # -> red
                ("Busy", False),       # -> red (unchanged: throttled)
                ("Away", False),       # -> yellow
            ]
        )

        apply_calls: list[Any] = []

        def fake_apply_color(_bulb: Any, color: Any) -> None:
            apply_calls.append(color)

        monkeypatch.setattr(cli, "apply_color", fake_apply_color)

        # ACT
        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=scripted_log,
            process_detector=_constant_bool(True),
            camera_detector=_constant_bool(False),
            sleep=sleep_stub,
            clock=lambda: 0.0,
        )

        # ASSERT: three commands, in order.
        assert apply_calls == ["green", "red", "yellow"]

    def test_first_cycle_always_emits(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Even if the resolver returns the catch-all on cycle 1, the
        # cache starts as None so we must apply on the first cycle.
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=1)

        apply_calls: list[Any] = []
        monkeypatch.setattr(
            cli,
            "apply_color",
            lambda _b, c: apply_calls.append(c),
        )

        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=_constant_log(("Available", False)),
            process_detector=_constant_bool(True),
            camera_detector=_constant_bool(False),
            sleep=sleep_stub,
            clock=lambda: 0.0,
        )

        assert apply_calls == ["green"]

    def test_sleep_called_with_configured_interval_each_cycle(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Config carries poll_interval_seconds=7; every sleep call must
        # be invoked with that exact value.
        config = _make_config(poll_interval_seconds=7)
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=3)

        monkeypatch.setattr(cli, "apply_color", lambda _b, _c: None)

        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=_constant_log(("Available", False)),
            process_detector=_constant_bool(True),
            camera_detector=_constant_bool(False),
            sleep=sleep_stub,
            clock=lambda: 0.0,
        )

        assert sleep_stub.calls == [7, 7, 7]

    def test_stop_event_pre_set_runs_zero_cycles(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A stop_event already set at entry must short-circuit before
        # any detector / sleep / apply_color call.
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()
        stop_event.set()

        log_calls = _ScriptedSequence([("Available", False)])
        sleep_calls: list[float] = []

        def boom_apply(_b: Any, _c: Any) -> None:
            raise AssertionError("apply_color must not be called")

        monkeypatch.setattr(cli, "apply_color", boom_apply)

        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=log_calls,
            process_detector=_constant_bool(True),
            camera_detector=_constant_bool(False),
            sleep=lambda s: sleep_calls.append(s),
            clock=lambda: 0.0,
        )

        assert log_calls.calls == 0
        assert sleep_calls == []


# ---------------------------------------------------------------------------
# run_loop camera-gate integration (plan §4.3)
# ---------------------------------------------------------------------------


class TestRunLoopCameraGate:
    """The loop only calls the camera detector when the gate opens."""

    def test_in_call_calls_camera_every_cycle(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=5)
        camera = _ScriptedSequence([True, True, True, True, True])

        monkeypatch.setattr(cli, "apply_color", lambda _b, _c: None)

        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=_constant_log(("InAMeeting", True)),
            process_detector=_constant_bool(True),
            camera_detector=camera,
            sleep=sleep_stub,
            clock=lambda: 0.0,
        )

        # Camera detector must have been called once per cycle.
        assert camera.calls == 5

    def test_idle_with_no_prior_camera_history_skips_camera(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # in_call=False from the start, no recorded transitions: gate
        # stays closed every cycle; camera detector is never called.
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=5)
        camera = _ScriptedSequence([True])  # would scream if called

        monkeypatch.setattr(cli, "apply_color", lambda _b, _c: None)

        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=_constant_log(("Available", False)),
            process_detector=_constant_bool(True),
            camera_detector=camera,
            sleep=sleep_stub,
            clock=lambda: 0.0,
        )

        assert camera.calls == 0

    def test_grace_window_keeps_polling_after_camera_off(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Scenario per the task description:
        #   cycle 1: in_call=True,  camera=on  (sets observed=True)
        #   cycle 2: in_call=True,  camera=off (opens grace at t=1)
        #   cycle 3: in_call=False, t=2  -> within grace, polled
        #   cycle 4: in_call=False, t=20 -> still within grace, polled
        #   cycle 5: in_call=False, t=32 -> past grace at t=1+30=31, NOT polled
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=5)

        log_seq = _ScriptedSequence(
            [
                ("InAMeeting", True),
                ("InAMeeting", True),
                ("Available", False),
                ("Available", False),
                ("Available", False),
            ]
        )
        camera_seq = _ScriptedSequence([True, False, False, False, False])
        clock = _ScriptedClock([0.0, 1.0, 2.0, 20.0, 32.0])

        monkeypatch.setattr(cli, "apply_color", lambda _b, _c: None)

        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=log_seq,
            process_detector=_constant_bool(True),
            camera_detector=camera_seq,
            sleep=sleep_stub,
            clock=clock,
        )

        # Cycles 1-4 poll the camera; cycle 5 (past the 30 s grace
        # window) does not. So the camera detector is called 4 times.
        assert camera_seq.calls == 4

    def test_idle_outside_grace_treats_camera_as_off(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # When the gate is closed the loop must use camera_on=False
        # when building TeamsState, regardless of what the (unread)
        # camera detector would have returned.
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=1)

        captured_state: list[TeamsState] = []

        class _CapturingResolver:
            def resolve(
                self,
                state: TeamsState,
                conditions: Any,
            ) -> ResolvedColor:
                captured_state.append(state)
                return ResolvedColor(
                    color="green",
                    matched_condition="x",
                    is_fallback=False,
                )

        monkeypatch.setattr(cli, "apply_color", lambda _b, _c: None)

        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=_constant_log(("Available", False)),
            process_detector=_constant_bool(True),
            camera_detector=_constant_bool(True),  # would scream "on"
            sleep=sleep_stub,
            clock=lambda: 0.0,
            color_resolver=_CapturingResolver(),
        )

        assert len(captured_state) == 1
        assert captured_state[0].camera_on is False


# ---------------------------------------------------------------------------
# run_loop exception tolerance (plan §9)
# ---------------------------------------------------------------------------


class TestRunLoopExceptionTolerance:
    """Per-cycle exceptions are logged and the loop keeps running."""

    def test_log_detector_exception_uses_safe_defaults_and_continues(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Cycle 2 raises; cycles 1 and 3 succeed with normal data. The
        # loop must run all three.
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=3)

        captured_state: list[TeamsState] = []

        def boom_log() -> LogReading:
            raise RuntimeError("simulated log tailer failure")

        call_count = {"n": 0}

        def log_detector() -> LogReading:
            call_count["n"] += 1
            if call_count["n"] == 2:
                return boom_log()
            return ("Available", False)

        class _CapturingResolver:
            def resolve(
                self,
                state: TeamsState,
                conditions: Any,
            ) -> ResolvedColor:
                captured_state.append(state)
                return ResolvedColor(
                    color="green",
                    matched_condition="x",
                    is_fallback=False,
                )

        monkeypatch.setattr(cli, "apply_color", lambda _b, _c: None)

        caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=log_detector,
            process_detector=_constant_bool(True),
            camera_detector=_constant_bool(False),
            sleep=sleep_stub,
            clock=lambda: 0.0,
            color_resolver=_CapturingResolver(),
        )

        # All three cycles ran.
        assert len(captured_state) == 3
        # Cycle 2 used the safe defaults.
        assert captured_state[1].presence == DEFAULT_UNKNOWN_PRESENCE
        assert captured_state[1].in_call is DEFAULT_LOG_FAILURE_IN_CALL
        # WARNING was emitted with the underlying exception text.
        warnings = [
            r for r in caplog.records
            if r.name == _LOGGER_NAME and r.levelno == logging.WARNING
        ]
        assert warnings, "expected a WARNING log line for the log-detector failure"
        assert any("simulated log tailer failure" in r.getMessage() for r in warnings)

    def test_process_detector_exception_treated_as_running(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Judgment call (documented in the loop): a transient psutil
        # hiccup must NOT false-trip Offline. teams_running stays True.
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=1)

        captured_state: list[TeamsState] = []

        def boom_process() -> bool:
            raise OSError("simulated psutil failure")

        class _CapturingResolver:
            def resolve(
                self,
                state: TeamsState,
                conditions: Any,
            ) -> ResolvedColor:
                captured_state.append(state)
                return ResolvedColor(
                    color="green",
                    matched_condition="x",
                    is_fallback=False,
                )

        monkeypatch.setattr(cli, "apply_color", lambda _b, _c: None)

        caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=_constant_log(("Available", False)),
            process_detector=boom_process,
            camera_detector=_constant_bool(False),
            sleep=sleep_stub,
            clock=lambda: 0.0,
            color_resolver=_CapturingResolver(),
        )

        assert len(captured_state) == 1
        assert captured_state[0].teams_running is DEFAULT_PROCESS_FAILURE_RUNNING
        warnings = [
            r for r in caplog.records
            if r.name == _LOGGER_NAME and r.levelno == logging.WARNING
        ]
        assert any("simulated psutil failure" in r.getMessage() for r in warnings)

    def test_camera_detector_exception_treated_as_off(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Camera detector raises while the gate is open (we're in a
        # call). The loop substitutes camera_on=False and continues.
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=1)

        captured_state: list[TeamsState] = []

        def boom_camera() -> bool:
            raise OSError("simulated registry failure")

        class _CapturingResolver:
            def resolve(
                self,
                state: TeamsState,
                conditions: Any,
            ) -> ResolvedColor:
                captured_state.append(state)
                return ResolvedColor(
                    color="green",
                    matched_condition="x",
                    is_fallback=False,
                )

        monkeypatch.setattr(cli, "apply_color", lambda _b, _c: None)

        caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=_constant_log(("InAMeeting", True)),
            process_detector=_constant_bool(True),
            camera_detector=boom_camera,
            sleep=sleep_stub,
            clock=lambda: 0.0,
            color_resolver=_CapturingResolver(),
        )

        assert len(captured_state) == 1
        assert captured_state[0].camera_on is DEFAULT_CAMERA_FAILURE_ON
        warnings = [
            r for r in caplog.records
            if r.name == _LOGGER_NAME and r.levelno == logging.WARNING
        ]
        assert any("simulated registry failure" in r.getMessage() for r in warnings)

    def test_resolver_exception_falls_back_to_builtin_unknown(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # An exception inside ConditionResolver.resolve must NOT kill
        # the loop. The loop logs ERROR, substitutes the built-in
        # unknown color, and (since the cache started as None) issues
        # the bulb command with that color.
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=1)

        apply_calls: list[Any] = []

        class _BoomResolver:
            def resolve(
                self,
                state: TeamsState,
                conditions: Any,
            ) -> ResolvedColor:
                raise RuntimeError("simulated resolver failure")

        monkeypatch.setattr(
            cli,
            "apply_color",
            lambda _b, c: apply_calls.append(c),
        )

        caplog.set_level(logging.ERROR, logger=_LOGGER_NAME)
        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=_constant_log(("Available", False)),
            process_detector=_constant_bool(True),
            camera_detector=_constant_bool(False),
            sleep=sleep_stub,
            clock=lambda: 0.0,
            color_resolver=_BoomResolver(),
        )

        assert apply_calls == [BUILTIN_UNKNOWN_COLOR]
        errors = [
            r for r in caplog.records
            if r.name == _LOGGER_NAME and r.levelno == logging.ERROR
        ]
        assert any("simulated resolver failure" in r.getMessage() for r in errors)

    def test_apply_color_exception_does_not_update_cache_and_retries(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # ARRANGE: apply_color always raises a programming error. The
        # loop must log ERROR, NOT update last_resolved, and therefore
        # re-attempt the same transition on the next cycle.
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=3)

        apply_calls: list[Any] = []

        def boom_apply(_b: Any, color: Any) -> None:
            apply_calls.append(color)
            raise ValueError("simulated programming error in apply_color")

        monkeypatch.setattr(cli, "apply_color", boom_apply)

        caplog.set_level(logging.ERROR, logger=_LOGGER_NAME)
        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=_constant_log(("Available", False)),  # -> green every cycle
            process_detector=_constant_bool(True),
            camera_detector=_constant_bool(False),
            sleep=sleep_stub,
            clock=lambda: 0.0,
        )

        # Cache was never updated, so the loop tried 3 times.
        assert apply_calls == ["green", "green", "green"]
        errors = [
            r for r in caplog.records
            if r.name == _LOGGER_NAME and r.levelno == logging.ERROR
        ]
        assert errors, "expected an ERROR log for the apply_color failure"
        joined = " ".join(r.getMessage() for r in errors)
        assert "simulated programming error in apply_color" in joined

    def test_keyboard_interrupt_propagates(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Per plan §9 and the loop docstring, KeyboardInterrupt must
        # NOT be caught -- it must propagate to T013's top-level
        # handler so the shutdown path runs.
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()

        def boom() -> LogReading:
            raise KeyboardInterrupt()

        monkeypatch.setattr(cli, "apply_color", lambda _b, _c: None)

        with pytest.raises(KeyboardInterrupt):
            run_loop(
                config,
                bulb,
                stop_event=stop_event,
                log_detector=boom,
                process_detector=_constant_bool(True),
                camera_detector=_constant_bool(False),
                sleep=lambda _s: None,
                clock=lambda: 0.0,
            )

    def test_system_exit_propagates(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Companion to the KeyboardInterrupt test: SystemExit also
        # bypasses the broad except.
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()

        def boom() -> LogReading:
            raise SystemExit(2)

        monkeypatch.setattr(cli, "apply_color", lambda _b, _c: None)

        with pytest.raises(SystemExit):
            run_loop(
                config,
                bulb,
                stop_event=stop_event,
                log_detector=boom,
                process_detector=_constant_bool(True),
                camera_detector=_constant_bool(False),
                sleep=lambda _s: None,
                clock=lambda: 0.0,
            )


# ---------------------------------------------------------------------------
# run_loop teams_running=False propagation (plan §5 override)
# ---------------------------------------------------------------------------


class TestRunLoopProcessOverride:
    """The process detector's False must reach the resolver intact."""

    def test_teams_running_false_drives_offline_branch(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # ARRANGE: log detector says "Available" but the process
        # detector reports Teams is not running. The real
        # ConditionResolver applies the override
        # (teams_running=False -> presence='Offline') and the
        # ``offline_fallback`` condition (color="off") matches.
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=1)

        apply_calls: list[Any] = []
        captured_state: list[TeamsState] = []

        # Wrap the real resolver in a thin spy to capture the snapshot.
        real_resolver = ConditionResolver()

        class _SpyResolver:
            def resolve(
                self,
                state: TeamsState,
                conditions: Any,
            ) -> ResolvedColor:
                captured_state.append(state)
                return real_resolver.resolve(state, conditions)

        monkeypatch.setattr(
            cli,
            "apply_color",
            lambda _b, c: apply_calls.append(c),
        )

        # ACT
        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=_constant_log(("Available", False)),
            process_detector=_constant_bool(False),  # Teams not running
            camera_detector=_constant_bool(False),
            sleep=sleep_stub,
            clock=lambda: 0.0,
            color_resolver=_SpyResolver(),
        )

        # ASSERT: the loop fed teams_running=False into TeamsState
        # verbatim; the resolver applied the Offline override and
        # selected the offline_fallback row (color="off"). The
        # presence field of TeamsState itself is "Available" because
        # the override is internal to the resolver -- the loop must
        # NOT pre-mangle presence.
        assert len(captured_state) == 1
        assert captured_state[0].teams_running is False
        assert captured_state[0].presence == "Available"
        assert apply_calls == ["off"]


# ---------------------------------------------------------------------------
# Transition INFO log shape
# ---------------------------------------------------------------------------


class TestRunLoopTransitionLogShape:
    """The transition log is the documented contract for T013/T014."""

    def test_first_transition_logs_previous_none(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # On the very first apply, previous color is None.
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=1)

        monkeypatch.setattr(cli, "apply_color", lambda _b, _c: None)

        caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=_constant_log(("Available", False)),
            process_detector=_constant_bool(True),
            camera_detector=_constant_bool(False),
            sleep=sleep_stub,
            clock=lambda: 0.0,
        )

        info = [
            r for r in caplog.records
            if r.name == _LOGGER_NAME and r.levelno == logging.INFO
        ]
        assert len(info) == 1
        msg = info[0].getMessage()
        # Documented prefix + previous=None + the matched fields.
        assert msg.startswith("color transition:")
        assert "None" in msg  # previous color
        assert "'green'" in msg  # new color (repr of "green")
        assert "matched=available_idle" in msg
        assert "presence='Available'" in msg
        assert "in_call=False" in msg
        assert "camera_on=False" in msg
        assert "teams_running=True" in msg

    def test_second_transition_logs_previous_color(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # On the second distinct color, previous is the prior color.
        config = _make_config()
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=2)
        log_seq = _ScriptedSequence(
            [("Available", False), ("Busy", False)]
        )

        monkeypatch.setattr(cli, "apply_color", lambda _b, _c: None)

        caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=log_seq,
            process_detector=_constant_bool(True),
            camera_detector=_constant_bool(False),
            sleep=sleep_stub,
            clock=lambda: 0.0,
        )

        info = [
            r for r in caplog.records
            if r.name == _LOGGER_NAME and r.levelno == logging.INFO
        ]
        # Two transitions: None -> green, then green -> red.
        assert len(info) == 2
        assert "'green' -> 'red'" in info[1].getMessage()
        assert "matched=busy_idle" in info[1].getMessage()

    def test_fallback_resolution_logs_fallback_marker(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # A config without any matching condition triggers the
        # built-in fallback; the transition log marks it with
        # ``matched=<fallback>`` so the operator sees that no user
        # condition matched.
        config = _make_config(
            conditions=[
                Condition(
                    name="only_busy",
                    presence="Busy",
                    in_call="any",
                    camera="any",
                    color="red",
                ),
            ],
        )
        bulb = _FakeBulb()
        stop_event = threading.Event()
        sleep_stub = _CycleStopper(stop_event, max_cycles=1)

        monkeypatch.setattr(cli, "apply_color", lambda _b, _c: None)

        caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=_constant_log(("Available", False)),  # no match
            process_detector=_constant_bool(True),
            camera_detector=_constant_bool(False),
            sleep=sleep_stub,
            clock=lambda: 0.0,
        )

        info = [
            r for r in caplog.records
            if r.name == _LOGGER_NAME and r.levelno == logging.INFO
        ]
        assert len(info) == 1
        msg = info[0].getMessage()
        assert "matched=<fallback>" in msg
        # The fallback color is the BUILTIN_UNKNOWN_COLOR (blue).
        assert repr(BUILTIN_UNKNOWN_COLOR) in msg
