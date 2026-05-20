"""Polling-loop orchestrator for ``teamtrafficlight``.

Implements the per-cycle loop body described in
``specs/001-teams-traffic-light/plan.md`` section 7 (Beads task
``teamTrafficLight-cyn`` / T012). The loop reads the three detectors
(log tailer, process probe, camera ConsentStore), builds a
:class:`teamtrafficlight.state.TeamsState`, resolves a color via
:class:`teamtrafficlight.state.ConditionResolver`, and applies the
resolved color to the bulb only when it differs from the last applied
value (the *transition throttle* from plan §6).

Per plan §9, any detector / resolver / bulb exception inside the cycle
is logged and swallowed -- only :class:`KeyboardInterrupt` and
:class:`SystemExit` escape the loop. The utility is meant to run
unattended for hours, so a single bad poll cycle never tears down the
loop.

This module deliberately does **not** implement argv parsing, signal
handler installation, bulb discovery, the original-state
capture/restore, or the ``python -m teamtrafficlight`` ``main()`` glue.
Those responsibilities belong to T013 (``teamTrafficLight-4e0``), which
will import :func:`run_loop` and wire the rest of the CLI around it.

Public surface
==============

* :data:`CAMERA_GRACE_SECONDS` -- the 30-second grace window from
  plan §4.3, exported as a module-level constant for tests and docs.
* :data:`DEFAULT_UNKNOWN_PRESENCE`, :data:`DEFAULT_LOG_FAILURE_IN_CALL`,
  :data:`DEFAULT_PROCESS_FAILURE_RUNNING`,
  :data:`DEFAULT_CAMERA_FAILURE_ON` -- the safe-default values the
  loop substitutes when a detector raises. Exposed so tests and T013
  documentation can reference them by name rather than by literal.
* :class:`CameraGate` -- stateful, monotonic-clock-based 30-second
  grace window for the camera detector. Pure / side-effect-free for
  testability.
* :class:`LogReading` -- type alias for the log detector's per-cycle
  return value.
* :func:`run_loop` -- the polling-loop entry point. Takes injected
  detectors, sleep, and clock so tests never touch real I/O or wall
  time.

Design notes
============

* :func:`run_loop` accepts injectable detectors, sleep, clock, resolver,
  and camera gate. The injection seams are how the test suite drives
  the loop without touching real LIFX hardware, the Windows registry,
  the process table, or the Teams log file.
* ``log_detector`` is a callable returning ``(presence, in_call)``. The
  loop treats each call as authoritative; the caller (T013) is
  responsible for retaining last-known values between calls so that a
  quiet log buffer still yields the previous presence rather than
  resetting to ``"Unknown"`` every cycle.
* The :func:`apply_color` import happens at module load time as the
  bound name ``apply_color`` so tests can monkeypatch
  ``cli.apply_color`` to inject a programming-error exception. The
  real :func:`teamtrafficlight.output.lifx_bulb.apply_color` already
  swallows LIFX ``WorkflowException``; the loop does not wrap LAN
  errors a second time.
* Process-detector exceptions are treated as ``teams_running=True``
  rather than ``False``. Treating a transient ``psutil`` failure as
  "Teams is not running" would force presence to ``Offline`` on every
  registry/process-listing hiccup -- a worse user experience than
  retaining the previous color for one more cycle.
* The transition log line is built by :func:`_log_transition` so the
  exact wording lives in one place. T013 / T014 can grep for the
  ``color transition:`` prefix.
"""

from __future__ import annotations

import argparse
import logging
import signal
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import Any, Callable, Final, Protocol

from lifxlan.errors import WorkflowException

from .config import ConfigError, ConfigResult, discover_config_path, load_config
from .detectors.camera_consent import is_camera_in_use_by_teams
from .detectors.teams_log import LogTailer, resolve_log_path, scan_lines
from .detectors.teams_process import is_teams_running
from .output.lifx_bulb import (
    BulbUnavailableError,
    apply_color,
    select_configured_bulb,
)
from .state import (
    BUILTIN_UNKNOWN_COLOR,
    ConditionResolver,
    ResolvedColor,
    TeamsState,
)

__all__ = [
    "CAMERA_GRACE_SECONDS",
    "DEFAULT_UNKNOWN_PRESENCE",
    "DEFAULT_LOG_FAILURE_IN_CALL",
    "DEFAULT_PROCESS_FAILURE_RUNNING",
    "DEFAULT_CAMERA_FAILURE_ON",
    "EXIT_OK",
    "EXIT_CONFIG_ERROR",
    "EXIT_BULB_UNAVAILABLE",
    "CameraGate",
    "LogReading",
    "StatefulLogDetector",
    "RotatingLogDetector",
    "capture_bulb_state",
    "install_sigint_handler",
    "main",
    "make_log_detector",
    "parse_args",
    "resolve_config_path",
    "restore_bulb_state",
    "run_loop",
]

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Module-level defaults (plan §4.3 + §9)
# ---------------------------------------------------------------------------

#: Grace window from plan §4.3: after the camera detector reports
#: ``camera_on=False`` while we are polling it, keep polling for this
#: many seconds before stopping. Smooths brief blips during a call.
CAMERA_GRACE_SECONDS: Final[float] = 30.0

#: Safe default for ``presence`` when the log detector raises. The
#: resolver treats ``"Unknown"`` as no-canonical-match and falls
#: through to the catch-all row or the built-in unknown color.
DEFAULT_UNKNOWN_PRESENCE: Final[str] = "Unknown"

#: Safe default for ``in_call`` when the log detector raises. Treating
#: a transient log-tailer failure as "not in a call" matches the spec's
#: general "least intrusive" disposition.
DEFAULT_LOG_FAILURE_IN_CALL: Final[bool] = False

#: Safe default for ``teams_running`` when the process detector raises.
#: We intentionally default to ``True``, not ``False``: a transient
#: ``psutil`` hiccup should not force presence to ``Offline`` and
#: blip the bulb. The previous cycle's color is retained instead.
DEFAULT_PROCESS_FAILURE_RUNNING: Final[bool] = True

#: Safe default for ``camera_on`` when the camera detector raises.
#: "Camera off" is the conservative reading -- it errs toward a
#: less-alarming color when in doubt.
DEFAULT_CAMERA_FAILURE_ON: Final[bool] = False

#: Startup backfill used by :class:`RotatingLogDetector` in runtime. New
#: Teams logs can emit more than 1000 noisy lines after the latest presence
#: event, so the runtime detector uses a wider bounded window while preserving
#: :class:`LogTailer`'s lower generic default for unit-sized consumers.
DEFAULT_RUNTIME_LOG_BACKFILL_LINES: Final[int] = 10_000


# ---------------------------------------------------------------------------
# Detector callable types
# ---------------------------------------------------------------------------

#: The log detector's per-cycle return value: ``(presence, in_call)``.
#: ``presence`` is one of the 10 canonical Teams tokens, the literal
#: ``"Unknown"``, or ``"Offline"`` (when the caller already knows).
#: ``in_call`` is ``True`` while Teams is in a call or meeting.
LogReading = tuple[str, bool]


class _LogDetector(Protocol):
    """Stateful log-detector callable.

    The loop calls this once per cycle and treats the return value as
    authoritative. The caller (T013) wraps the
    :class:`teamtrafficlight.detectors.teams_log.LogTailer` plus the
    pure :func:`teamtrafficlight.detectors.teams_log.scan_lines` matcher
    and retains last-known presence/in_call across quiet polls.
    """

    def __call__(self) -> LogReading: ...


class _ProcessDetector(Protocol):
    """Stateless process-detector callable.

    Returns ``True`` iff a Teams process is currently running. Wraps
    :func:`teamtrafficlight.detectors.teams_process.is_teams_running`
    in production.
    """

    def __call__(self) -> bool: ...


class _CameraDetector(Protocol):
    """Stateless camera-detector callable.

    Returns ``True`` iff Teams currently holds the webcam. Wraps
    :func:`teamtrafficlight.detectors.camera_consent.is_camera_in_use_by_teams`
    in production. Only invoked when :class:`CameraGate` opens.
    """

    def __call__(self) -> bool: ...


# ---------------------------------------------------------------------------
# Camera gate (plan §4.3)
# ---------------------------------------------------------------------------


@dataclass
class CameraGate:
    """30-second grace window for the camera detector (plan §4.3).

    The orchestrator only queries the camera ConsentStore (a Windows
    registry read) when (a) Teams says we are in a call, or (b) we
    recently saw the camera transition from on to off and we are still
    within :data:`CAMERA_GRACE_SECONDS` of that transition. This keeps
    registry traffic minimal during the steady-state idle case while
    still catching brief camera-off blips during a call.

    The gate is purely time-based and side-effect-free; tests inject a
    fake :func:`time.monotonic` so behaviour can be verified without
    real sleeping.

    Attributes
    ----------
    grace_seconds:
        Length of the grace window in seconds. Defaults to
        :data:`CAMERA_GRACE_SECONDS`.

    State (private)
    ---------------
    The two private fields are part of the gate's contract but are not
    part of its public API:

    * ``_last_camera_off_monotonic`` -- the monotonic timestamp at
      which the camera was last observed transitioning to off, or
      ``None`` if no such transition has been observed yet (or has
      been cleared by a subsequent ``camera_on=True`` observation).
    * ``_last_camera_on_observed`` -- the most recent
      :meth:`record_observation` value, used solely to detect
      ``True -> False`` transitions.
    """

    grace_seconds: float = CAMERA_GRACE_SECONDS
    _last_camera_off_monotonic: float | None = field(default=None, init=False)
    _last_camera_on_observed: bool = field(default=False, init=False)

    def should_poll(self, in_call: bool, now_monotonic: float) -> bool:
        """Return ``True`` if the camera detector should run this cycle.

        Two open conditions, either one is sufficient:

        * ``in_call`` is ``True`` (always poll while in a call).
        * The camera was last observed transitioning to off no more
          than :attr:`grace_seconds` ago (grace window after blip).

        Pure: does not mutate state. Call :meth:`record_observation`
        afterwards with the detector's result to advance the grace
        marker.
        """
        if in_call:
            return True
        if self._last_camera_off_monotonic is None:
            return False
        elapsed = now_monotonic - self._last_camera_off_monotonic
        return elapsed <= self.grace_seconds

    def record_observation(self, camera_on: bool, now_monotonic: float) -> None:
        """Record the camera detector's outcome for this cycle.

        Updates the internal grace-window marker:

        * On a transition from ``camera_on=True`` to ``camera_on=False``,
          stamp ``now_monotonic`` so the next :attr:`grace_seconds`
          worth of polls stay open via :meth:`should_poll`.
        * On any ``camera_on=True`` observation, clear the marker so
          the grace timer restarts cleanly on a future off-transition.
        * On a steady ``camera_on=False`` observation, leave the marker
          alone -- the original off-transition timestamp is the one
          that defines the grace window.
        """
        previously_on = self._last_camera_on_observed
        self._last_camera_on_observed = camera_on

        if camera_on:
            # Camera is on now; any prior off-grace is irrelevant.
            self._last_camera_off_monotonic = None
        elif previously_on:
            # Transition True -> False: open the grace window.
            self._last_camera_off_monotonic = now_monotonic
        # else: steady off; keep the existing marker (which may be None).


# ---------------------------------------------------------------------------
# Transition logging helper
# ---------------------------------------------------------------------------


def _log_transition(
    previous: ResolvedColor | None,
    current: ResolvedColor,
    state: TeamsState,
) -> None:
    """Emit the INFO log line for a bulb-color transition.

    Single source of truth for the log shape so T013 / T014 can document
    and grep for it. The line begins with the literal prefix
    ``color transition:`` and includes:

    * the previous color (``None`` on the first transition of the run),
    * the new color,
    * the matched condition name (or the literal ``<fallback>`` when
      the built-in unknown color fired),
    * the four fields of the :class:`TeamsState` that produced the
      match -- presence, in_call, camera_on, teams_running.
    """
    previous_color = previous.color if previous is not None else None
    matched = (
        current.matched_condition
        if current.matched_condition is not None
        else "<fallback>"
    )
    _LOGGER.info(
        "color transition: %r -> %r (matched=%s, presence=%r, "
        "in_call=%s, camera_on=%s, teams_running=%s)",
        previous_color,
        current.color,
        matched,
        state.presence,
        state.in_call,
        state.camera_on,
        state.teams_running,
    )


# ---------------------------------------------------------------------------
# Polling loop (plan §7)
# ---------------------------------------------------------------------------


def run_loop(
    config: ConfigResult,
    bulb: Any,
    *,
    stop_event: threading.Event,
    log_detector: _LogDetector,
    process_detector: _ProcessDetector,
    camera_detector: _CameraDetector,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    color_resolver: ConditionResolver | None = None,
    camera_gate: CameraGate | None = None,
) -> None:
    """Run the polling loop until ``stop_event`` is set (plan §7).

    Per-cycle flow:

    1. Call ``log_detector`` -> ``(presence, in_call)``. On exception,
       log WARNING and substitute :data:`DEFAULT_UNKNOWN_PRESENCE` /
       :data:`DEFAULT_LOG_FAILURE_IN_CALL`.
    2. Call ``process_detector`` -> ``teams_running``. On exception,
       log WARNING and substitute :data:`DEFAULT_PROCESS_FAILURE_RUNNING`
       (``True``) to avoid a false-Offline blip on a transient
       ``psutil`` failure.
    3. Ask the :class:`CameraGate` whether to poll the camera detector
       this cycle. If yes, call ``camera_detector`` (on exception, log
       WARNING and substitute :data:`DEFAULT_CAMERA_FAILURE_ON`
       (``False``)) and record the observation. If no, treat
       ``camera_on`` as ``False``.
    4. Build the :class:`TeamsState` snapshot.
    5. Resolve via :meth:`ConditionResolver.resolve`. On exception, log
       ERROR and fall back to :data:`BUILTIN_UNKNOWN_COLOR`.
    6. If the resolved ``color`` differs from the last applied value,
       call :func:`apply_color`; on success update the cache and emit
       the INFO transition log via :func:`_log_transition`. On
       exception (e.g. a programming error -- the real ``apply_color``
       already swallows LAN errors), log ERROR and leave the cache
       unchanged so the next cycle will retry the same transition.
    7. Sleep ``config.poll_interval_seconds`` via the injected
       ``sleep``.

    Exits cleanly when ``stop_event.is_set()`` is observed at the top
    of a cycle. :class:`KeyboardInterrupt` and :class:`SystemExit` are
    deliberately **not** caught -- they propagate to T013's top-level
    handler so the shutdown path (bulb-state restore, exit code) runs.

    Parameters
    ----------
    config:
        Validated configuration. ``conditions`` drives the resolver,
        ``poll_interval_seconds`` drives the sleep.
    bulb:
        The selected ``lifxlan`` bulb (or any object exposing the same
        ``set_power`` / ``set_color`` shape -- tests pass
        :class:`unittest.mock.MagicMock`). Forwarded verbatim to
        :func:`apply_color`.
    stop_event:
        :class:`threading.Event` checked at the top of every cycle.
        T013 sets this from the SIGINT handler; tests set it manually
        after N cycles to terminate the loop.
    log_detector:
        See :class:`_LogDetector`.
    process_detector:
        See :class:`_ProcessDetector`.
    camera_detector:
        See :class:`_CameraDetector`.
    sleep:
        Injectable sleep function (default :func:`time.sleep`). Called
        with ``config.poll_interval_seconds`` at the end of every
        cycle. Tests substitute a stub that counts calls and sets the
        stop event after N cycles.
    clock:
        Injectable monotonic clock (default :func:`time.monotonic`).
        Called once at the top of each cycle and used solely by the
        :class:`CameraGate`. Tests pass a stub that returns
        controlled time deltas so the grace window is exercised
        without real sleeping.
    color_resolver:
        Optional :class:`ConditionResolver` instance. A fresh resolver
        is constructed when ``None``. Injection is the test seam for
        forcing a resolver exception.
    camera_gate:
        Optional :class:`CameraGate` instance. A fresh gate is
        constructed when ``None``. Injection lets tests preload the
        gate's grace marker.
    """
    resolver = color_resolver if color_resolver is not None else ConditionResolver()
    gate = camera_gate if camera_gate is not None else CameraGate()
    last_resolved: ResolvedColor | None = None

    while not stop_event.is_set():
        now = clock()

        # 1. Log detector -> (presence, in_call).
        try:
            presence, in_call = log_detector()
        except Exception as exc:  # noqa: BLE001 -- documented loop posture
            _LOGGER.warning(
                "log detector raised; using safe defaults "
                "(presence=%r, in_call=%s): %s",
                DEFAULT_UNKNOWN_PRESENCE,
                DEFAULT_LOG_FAILURE_IN_CALL,
                exc,
            )
            presence = DEFAULT_UNKNOWN_PRESENCE
            in_call = DEFAULT_LOG_FAILURE_IN_CALL

        # 2. Process detector -> teams_running.
        try:
            teams_running = process_detector()
        except Exception as exc:  # noqa: BLE001 -- documented loop posture
            _LOGGER.warning(
                "process detector raised; treating teams_running=%s "
                "to avoid false-Offline on a transient hiccup: %s",
                DEFAULT_PROCESS_FAILURE_RUNNING,
                exc,
            )
            teams_running = DEFAULT_PROCESS_FAILURE_RUNNING

        # 3. Gated camera detector.
        if gate.should_poll(in_call, now):
            try:
                camera_on = camera_detector()
            except Exception as exc:  # noqa: BLE001 -- documented loop posture
                _LOGGER.warning(
                    "camera detector raised; treating camera_on=%s: %s",
                    DEFAULT_CAMERA_FAILURE_ON,
                    exc,
                )
                camera_on = DEFAULT_CAMERA_FAILURE_ON
            gate.record_observation(camera_on, now)
        else:
            camera_on = False

        # 4. Snapshot.
        state = TeamsState(
            presence=presence,
            in_call=in_call,
            camera_on=camera_on,
            teams_running=teams_running,
        )

        # 5. Resolve color.
        try:
            resolved = resolver.resolve(state, config.conditions)
        except Exception as exc:  # noqa: BLE001 -- documented loop posture
            _LOGGER.error(
                "ConditionResolver.resolve raised for state %r; "
                "falling back to built-in unknown color %r: %s",
                state,
                BUILTIN_UNKNOWN_COLOR,
                exc,
            )
            resolved = ResolvedColor(
                color=BUILTIN_UNKNOWN_COLOR,
                matched_condition=None,
                is_fallback=True,
            )

        # 6. Transition-throttled bulb command (plan §6).
        if last_resolved is None or resolved.color != last_resolved.color:
            try:
                apply_color(bulb, resolved.color)
            except Exception as exc:  # noqa: BLE001 -- documented loop posture
                # The real apply_color already swallows LAN errors;
                # reaching here means a programming-error class
                # exception (e.g. unknown named color, malformed RGB).
                # Log and continue. CRITICAL: do not update the cache,
                # so the next cycle retries the same transition.
                _LOGGER.error(
                    "apply_color raised for color %r; cache not "
                    "updated, will retry next cycle: %s",
                    resolved.color,
                    exc,
                )
            else:
                _log_transition(last_resolved, resolved, state)
                last_resolved = resolved

        # 7. Sleep until the next cycle.
        sleep(config.poll_interval_seconds)


# ===========================================================================
# CLI orchestrator (T013 -- teamTrafficLight-4e0)
# ===========================================================================
#
# Everything below this banner is added by T013. The T012 surface above
# (``CameraGate``, ``LogReading``, the default constants, ``run_loop``) is
# left untouched on purpose so the 35 T012 tests continue to pass.


# ---------------------------------------------------------------------------
# Exit codes (plan §7 + §9)
# ---------------------------------------------------------------------------

#: ``main`` returned cleanly (loop exited via stop_event, or never started
#: because ``--help`` short-circuited argparse). Both Ctrl+C and a clean
#: ``stop_event.set()`` from the SIGINT handler land here.
EXIT_OK: Final[int] = 0

#: Config discovery, parsing, or validation failed at startup. The user
#: needs to fix the config file before re-running.
EXIT_CONFIG_ERROR: Final[int] = 1

#: Bulb discovery returned no devices or the LIFX LAN call raised. The
#: user needs to power the bulb on / put it on the LAN before re-running.
EXIT_BULB_UNAVAILABLE: Final[int] = 2


# ---------------------------------------------------------------------------
# Stateful log detector (forward observation #2 from T012)
# ---------------------------------------------------------------------------


class StatefulLogDetector:
    """Stateful wrapper around :class:`LogTailer` + :func:`scan_lines`.

    Forward observation #2 from T012's tester report: the loop calls
    ``log_detector()`` once per poll and treats the return value as
    authoritative. The underlying :func:`scan_lines` is *pure* and only
    returns "what I saw in this batch of new lines" -- on a quiet poll
    its ``latest_presence`` / ``latest_in_call`` are both ``None``.

    Without a stateful wrapper, every quiet log period would reset
    presence to :data:`DEFAULT_UNKNOWN_PRESENCE` and force the bulb to
    flicker between the real color and the unknown-fallback color.
    This class remembers the most recent decisive reading and re-emits
    it on a quiet poll.

    Tailer-exception posture
    ------------------------

    If :meth:`LogTailer.read_new_lines` raises, the detector logs a
    ``WARNING`` and re-emits the last-known reading. The :func:`run_loop`
    body also wraps every detector call (substituting
    :data:`DEFAULT_UNKNOWN_PRESENCE` / :data:`DEFAULT_LOG_FAILURE_IN_CALL`
    on an exception); catching here is the *conservative* choice and
    means a transient log read error does not blip presence to
    ``"Unknown"`` for one cycle. The loop's wrapping remains as
    defense-in-depth.

    Initial values
    --------------

    Until the first decisive presence line is seen, the detector
    returns :data:`DEFAULT_UNKNOWN_PRESENCE` (``"Unknown"``). Until the
    first decisive in-call line is seen, it returns ``False``. These
    are the same safe defaults the loop uses on a detector exception.

    Parameters
    ----------
    tailer:
        A :class:`teamtrafficlight.detectors.teams_log.LogTailer`
        bound to the resolved Teams log file. Construction is the
        caller's responsibility; see :func:`make_log_detector` for the
        convenience factory used by :func:`main`.
    scan:
        Injection seam for tests. Defaults to
        :func:`teamtrafficlight.detectors.teams_log.scan_lines`.
    """

    def __init__(
        self,
        tailer: LogTailer,
        *,
        scan: Callable[[Any], Any] = scan_lines,
    ) -> None:
        self._tailer: LogTailer = tailer
        self._scan: Callable[[Any], Any] = scan
        self._last_presence: str = DEFAULT_UNKNOWN_PRESENCE
        self._last_in_call: bool = DEFAULT_LOG_FAILURE_IN_CALL

    @property
    def last_presence(self) -> str:
        """The most recent decisive presence reading (or the initial default)."""
        return self._last_presence

    @property
    def last_in_call(self) -> bool:
        """The most recent decisive in-call reading (or the initial default)."""
        return self._last_in_call

    def __call__(self) -> LogReading:
        """Read newly-appended log lines, scan them, return the latest reading.

        Decisive findings update internal state; quiet polls re-emit
        whatever state was last set. Tailer / scanner exceptions log a
        WARNING and re-emit last-known state (see class docstring).
        """
        try:
            lines = self._tailer.read_new_lines()
        except Exception as exc:  # noqa: BLE001 -- defensive log path
            _LOGGER.warning(
                "log tailer raised; re-emitting last reading "
                "(presence=%r, in_call=%s): %s",
                self._last_presence,
                self._last_in_call,
                exc,
            )
            return (self._last_presence, self._last_in_call)

        try:
            result = self._scan(lines)
        except Exception as exc:  # noqa: BLE001 -- defensive log path
            _LOGGER.warning(
                "log scanner raised; re-emitting last reading "
                "(presence=%r, in_call=%s): %s",
                self._last_presence,
                self._last_in_call,
                exc,
            )
            return (self._last_presence, self._last_in_call)

        if result.latest_presence is not None:
            self._last_presence = result.latest_presence
        if result.latest_in_call is not None:
            self._last_in_call = result.latest_in_call

        return (self._last_presence, self._last_in_call)


class RotatingLogDetector:
    """Stateful log detector that follows Teams log rollover.

    The detector re-runs a path resolver on each poll, but only rebuilds its
    :class:`LogTailer` when the resolved path changes. Last-known presence and
    in-call values live on the detector itself, so a quiet stable poll or a
    path swap with no decisive lines preserves the previously observed state.
    """

    def __init__(
        self,
        resolver: Callable[[], Path | None] = resolve_log_path,
        *,
        tailer_factory: Callable[..., Any] = LogTailer,
        scan: Callable[[Any], Any] = scan_lines,
        backfill_lines: int = DEFAULT_RUNTIME_LOG_BACKFILL_LINES,
    ) -> None:
        self._resolver = resolver
        self._tailer_factory = tailer_factory
        self._scan = scan
        self._backfill_lines = backfill_lines
        self._tailer: Any | None = None
        self._path: Path | None = None
        self._last_presence: str = DEFAULT_UNKNOWN_PRESENCE
        self._last_in_call: bool = DEFAULT_LOG_FAILURE_IN_CALL
        self._warned_no_log = False

    @property
    def last_presence(self) -> str:
        """The most recent decisive presence reading (or the initial default)."""
        return self._last_presence

    @property
    def last_in_call(self) -> bool:
        """The most recent decisive in-call reading (or the initial default)."""
        return self._last_in_call

    @property
    def path(self) -> Path | None:
        """The currently tailed path, or ``None`` when none is resolved."""
        return self._path

    def __call__(self) -> LogReading:
        """Resolve, tail, scan, and return the latest retained reading."""
        try:
            resolved_path = self._resolver()
        except Exception as exc:  # noqa: BLE001 -- defensive resolver path
            _LOGGER.warning(
                "Teams log resolver raised; re-emitting last reading "
                "(presence=%r, in_call=%s): %s",
                self._last_presence,
                self._last_in_call,
                exc,
            )
            return (self._last_presence, self._last_in_call)

        if resolved_path != self._path:
            self._path = resolved_path
            if resolved_path is None:
                self._tailer = None
                if not self._warned_no_log:
                    _LOGGER.warning(
                        "no Teams log file resolved; presence will be reported "
                        "as %r until a log file appears",
                        DEFAULT_UNKNOWN_PRESENCE,
                    )
                    self._warned_no_log = True
            else:
                self._warned_no_log = False
                self._tailer = self._tailer_factory(
                    resolved_path,
                    backfill_lines=self._backfill_lines,
                )
                _LOGGER.info("Resolved Teams log file: %s", resolved_path)

        if self._tailer is None:
            return (self._last_presence, self._last_in_call)

        try:
            lines = self._tailer.read_new_lines()
        except Exception as exc:  # noqa: BLE001 -- defensive log path
            _LOGGER.warning(
                "log tailer raised; re-emitting last reading "
                "(presence=%r, in_call=%s): %s",
                self._last_presence,
                self._last_in_call,
                exc,
            )
            return (self._last_presence, self._last_in_call)

        try:
            result = self._scan(lines)
        except Exception as exc:  # noqa: BLE001 -- defensive log path
            _LOGGER.warning(
                "log scanner raised; re-emitting last reading "
                "(presence=%r, in_call=%s): %s",
                self._last_presence,
                self._last_in_call,
                exc,
            )
            return (self._last_presence, self._last_in_call)

        if result.latest_presence is not None:
            self._last_presence = result.latest_presence
        if result.latest_in_call is not None:
            self._last_in_call = result.latest_in_call

        return (self._last_presence, self._last_in_call)


class _UnknownLogDetector:
    """Fallback detector used when no Teams log file can be resolved.

    Always returns ``(DEFAULT_UNKNOWN_PRESENCE, DEFAULT_LOG_FAILURE_IN_CALL)``.
    This lets the loop keep running -- the resolver's catch-all (or the
    built-in blue fallback) will keep the bulb at a sensible color
    until Teams starts writing logs.

    Private because callers should reach for :func:`make_log_detector`,
    which decides between this and :class:`StatefulLogDetector` based
    on whether a real log path was discovered.
    """

    def __call__(self) -> LogReading:
        return (DEFAULT_UNKNOWN_PRESENCE, DEFAULT_LOG_FAILURE_IN_CALL)


def make_log_detector(tailer: LogTailer | None) -> Callable[[], LogReading]:
    """Build the per-cycle log detector callable for :func:`run_loop`.

    * When ``tailer`` is a real :class:`LogTailer`, returns a
      :class:`StatefulLogDetector` wrapping it.
    * When ``tailer`` is ``None`` (no Teams log file could be located
      via :func:`resolve_log_path`), returns a fallback that always
      reports ``(DEFAULT_UNKNOWN_PRESENCE, False)`` so the loop keeps
      running.

    Convenience wrapper for :func:`main`. The return type is the same
    zero-arg callable shape expected by :func:`run_loop`.
    """
    if tailer is None:
        _LOGGER.warning(
            "no Teams log file resolved; presence will be reported "
            "as %r until a log file appears",
            DEFAULT_UNKNOWN_PRESENCE,
        )
        return _UnknownLogDetector()
    return StatefulLogDetector(tailer)


# ---------------------------------------------------------------------------
# Argument parsing (plan §7)
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse argv for ``python -m teamtrafficlight``.

    Two flags per plan §7:

    * ``--config PATH`` -- explicit config file path. When omitted,
      :func:`resolve_config_path` walks the §3.1 discovery order.
    * ``--verbose`` -- flip the root logger to DEBUG (plan §8).

    Returns the populated :class:`argparse.Namespace`. ``--help`` /
    ``--version`` short-circuit via argparse's normal ``SystemExit``
    behavior, which :func:`main` does not catch (matches argparse
    convention so shell pipelines see the expected exit status).
    """
    parser = argparse.ArgumentParser(
        prog="teamtrafficlight",
        description=(
            "Mirror Microsoft Teams presence onto a LIFX bulb. "
            "Reads Teams' on-disk logs, the camera ConsentStore, "
            "and the process table; applies a configured color "
            "to a discovered LIFX bulb. Windows-only at runtime."
        ),
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        metavar="PATH",
        help=(
            "Explicit path to a TOML config file. When omitted, the "
            "discovery order is: ./config.toml, "
            "%%APPDATA%%/teamTrafficLight/config.toml, then the "
            "packaged default (config.toml.example)."
        ),
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        default=False,
        help="Enable DEBUG-level logging (default is INFO).",
    )
    return parser.parse_args(argv)


# ---------------------------------------------------------------------------
# Logging setup (plan §8)
# ---------------------------------------------------------------------------


#: Format used by :func:`_configure_logging`. Single source of truth so
#: operator-visible log lines have one shape across the run.
_LOG_FORMAT: Final[str] = "%(asctime)s %(levelname)s %(name)s: %(message)s"

#: Sentinel attribute we set on any :class:`logging.StreamHandler`
#: installed by :func:`_configure_logging`. Lets us detect a
#: previously-installed handler on a second call to :func:`main` so we
#: do not stack duplicate handlers, while still leaving foreign
#: handlers (notably pytest's ``caplog``) in place.
_CLI_HANDLER_SENTINEL: Final[str] = "_teamtrafficlight_cli_handler"


def _configure_logging(verbose: bool) -> None:
    """Configure the root logger for the CLI (plan §8).

    INFO by default; DEBUG when ``verbose`` is ``True``. The setup is
    *idempotent*: calling :func:`main` twice in the same process (the
    test path) never piles a second :class:`StreamHandler` onto the
    root logger, but any pre-existing foreign handlers (e.g. pytest's
    ``caplog`` handler) are left intact so tests can still capture
    records.

    The trade-off versus the simpler ``logging.basicConfig(force=True)``:
    that call removes *all* root handlers, which would defeat pytest's
    ``caplog`` fixture and force every CLI test to inject its own
    handler. The sentinel-tag pattern preserves test ergonomics.
    """
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)

    # Skip if we have already installed our handler on a previous call.
    for existing in root.handlers:
        if getattr(existing, _CLI_HANDLER_SENTINEL, False):
            return

    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    setattr(handler, _CLI_HANDLER_SENTINEL, True)
    root.addHandler(handler)


# ---------------------------------------------------------------------------
# Config-path resolution (plan §3.1)
# ---------------------------------------------------------------------------


def resolve_config_path(cli_config: Path | None) -> Path:
    """Resolve the active config file path, then log it at INFO.

    Delegates the §3.1 discovery order to
    :func:`teamtrafficlight.config.discover_config_path` -- that
    function is already covered by the 49 T004 tests and is the single
    source of truth for which file wins. This helper exists so the
    "Using config file ..." INFO line is emitted from one place; the
    rest of :func:`main` just hands the resolved path to
    :func:`load_config`.

    Raises :class:`ConfigError` (re-raised from
    :func:`discover_config_path`) if no candidate exists and no
    packaged default is shipped. Production always ships the
    ``config.toml.example`` packaged default, so this branch is
    defensive only.
    """
    resolved = discover_config_path(cli_config)
    _LOGGER.info("Using config file: %s", resolved)
    return resolved


# ---------------------------------------------------------------------------
# SIGINT handler (plan §7)
# ---------------------------------------------------------------------------


#: Type alias for whatever :func:`signal.signal` may have returned as
#: the previous handler -- a callable, the special ``signal.SIG_*``
#: integer constants, or ``None``. We never call it; we only restore
#: it on shutdown.
_SignalHandler = Any


def install_sigint_handler(stop_event: threading.Event) -> _SignalHandler:
    """Install a SIGINT handler that sets ``stop_event`` and return the prior one.

    Per plan §7 step 4: pressing Ctrl+C must terminate the loop
    cleanly so the shutdown path (bulb-state restore, "shutting down"
    log) runs. The handler does the minimum work the
    :mod:`signal`-module guidance permits -- just flips the event --
    so :func:`run_loop` will exit at the top of the next iteration.

    The returned value is whatever :func:`signal.signal` reports as
    the previous handler. :func:`main` saves this and restores it in
    its ``finally`` block so the process (and re-runs inside a test
    session) leave the signal disposition unchanged on exit.

    The combination of this handler and the
    ``sleep=stop_event.wait`` injection (forward observation #1 from
    T012) means a Ctrl+C while the loop is sleeping wakes the wait
    immediately rather than waiting up to ``poll_interval_seconds``.
    """

    def _handler(_signum: int, _frame: FrameType | None) -> None:
        # Keep this body tiny: any Python-level work risks deadlock
        # against the GIL re-entry from inside the handler.
        stop_event.set()

    return signal.signal(signal.SIGINT, _handler)


# ---------------------------------------------------------------------------
# Bulb original-state capture / restore (plan §6 + §7)
# ---------------------------------------------------------------------------


#: Sentinel returned by :func:`capture_bulb_state` when the LAN call
#: to read the bulb's power/color state raised. :func:`restore_bulb_state`
#: treats this value as "nothing to restore" and skips cleanly.
_BULB_SNAPSHOT_UNAVAILABLE: Final[object] = object()

#: Result of a successful :func:`capture_bulb_state` call. Carries the
#: bulb's ``get_power()`` return (typically an int: 0 or 65535) and its
#: ``get_color()`` return (typically the HSBK tuple). The orchestrator
#: treats both as opaque blobs and forwards them verbatim to
#: ``bulb.set_power(...)`` and ``bulb.set_color(...)`` on shutdown.
BulbSnapshot = tuple[Any, Any]


def capture_bulb_state(bulb: Any) -> BulbSnapshot | object:
    """Read the bulb's current power + color so :func:`main` can restore them.

    Per plan §6 *Original-state restore* and §7 step 6. Both reads
    happen up-front during ``main`` startup, before any color command
    is issued, so the bulb sees a clean before/after pair.

    LAN errors during the two reads are caught (:class:`WorkflowException`
    is the documented :mod:`lifxlan` LAN failure type;
    :class:`OSError` covers socket-layer failures from the same code
    path). On failure the function logs a single WARNING and returns
    :data:`_BULB_SNAPSHOT_UNAVAILABLE`. :func:`restore_bulb_state`
    handles the sentinel by skipping the restore entirely so a
    transient discovery-time LAN blip never tears down the program.

    Returns
    -------
    BulbSnapshot
        ``(power, color)`` tuple on success.
    object
        The :data:`_BULB_SNAPSHOT_UNAVAILABLE` sentinel on failure.
    """
    try:
        power = bulb.get_power()
        color = bulb.get_color()
    except (WorkflowException, OSError) as exc:
        _LOGGER.warning(
            "could not capture original bulb state; restore on "
            "shutdown will be skipped: %s",
            exc,
        )
        return _BULB_SNAPSHOT_UNAVAILABLE
    return (power, color)


def restore_bulb_state(bulb: Any, snapshot: BulbSnapshot | object) -> None:
    """Apply the captured ``snapshot`` back to ``bulb`` on shutdown.

    Per plan §6 / §7 step 6. Two writes:

    * ``bulb.set_power(<original power>)``
    * ``bulb.set_color(<original color>)``

    Each is wrapped in its own ``try/except WorkflowException`` (plus
    ``OSError`` for socket-layer hiccups). A failure of one does not
    skip the other -- best-effort cleanup is better than nothing.

    No-op when ``snapshot`` is :data:`_BULB_SNAPSHOT_UNAVAILABLE`. A
    DEBUG log line marks that fact so operators tracing a shutdown
    can tell apart "skipped because capture failed" from "skipped
    because the bulb already responded".
    """
    if snapshot is _BULB_SNAPSHOT_UNAVAILABLE:
        _LOGGER.debug(
            "skipping bulb-state restore: no captured original state"
        )
        return

    # Type narrowing: the sentinel check above ensures we now have a
    # real (power, color) tuple. mypy and the runtime agree.
    power, color = snapshot  # type: ignore[misc]

    try:
        bulb.set_power(power)
    except (WorkflowException, OSError) as exc:
        _LOGGER.warning(
            "restore: bulb.set_power(%r) failed: %s", power, exc
        )

    try:
        bulb.set_color(color)
    except (WorkflowException, OSError) as exc:
        _LOGGER.warning(
            "restore: bulb.set_color(%r) failed: %s", color, exc
        )


# ---------------------------------------------------------------------------
# main() -- the orchestrator entry point (plan §7)
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Top-level CLI entry point. Wires every layer together (plan §7).

    Flow:

    1. Parse ``argv`` via :func:`parse_args` (``--help`` short-circuits
       cleanly via argparse's :class:`SystemExit`).
    2. Configure logging at INFO, or DEBUG when ``--verbose``.
       Idempotent: calling :func:`main` twice never duplicates handlers.
    3. Resolve + load config. On :class:`ConfigError`, log ERROR and
       return :data:`EXIT_CONFIG_ERROR` (no bulb is touched).
    4. Build the stateful log detector via :func:`make_log_detector`,
       plus the bare :func:`is_teams_running` /
       :func:`is_camera_in_use_by_teams` detector callables.
    5. Discover + select the bulb via :func:`select_configured_bulb`.
       On :class:`BulbUnavailableError`, log ERROR and return
       :data:`EXIT_BULB_UNAVAILABLE`.
    6. Capture the bulb's original power + color via
       :func:`capture_bulb_state` (sentinel on failure -- restore
       becomes a no-op).
    7. Create the :class:`threading.Event` stop flag and install the
       SIGINT handler via :func:`install_sigint_handler`. The
       returned previous handler is saved for the ``finally`` block.
    8. Call :func:`run_loop`, passing ``sleep=stop_event.wait`` so a
       SIGINT during the inter-cycle sleep terminates immediately
       (forward observation #1 from T012). :func:`Event.wait` returns
       a bool but :func:`run_loop` ignores its return value -- the
       loop re-checks ``stop_event.is_set()`` at the top of every
       cycle either way.
    9. ``finally``: restore the SIGINT handler, restore the bulb's
       original state, emit ``shutting down`` at INFO. Return
       :data:`EXIT_OK`.

    A top-level :class:`KeyboardInterrupt` is also treated as a clean
    shutdown -- defense-in-depth in case Ctrl+C lands between the
    handler install and the loop entry.

    Parameters
    ----------
    argv:
        Optional list of arguments (excluding the program name).
        ``None`` means "use :data:`sys.argv`", which is the production
        path; tests pass a list explicitly.

    Returns
    -------
    int
        :data:`EXIT_OK`, :data:`EXIT_CONFIG_ERROR`, or
        :data:`EXIT_BULB_UNAVAILABLE`.
    """
    args = parse_args(argv)
    _configure_logging(args.verbose)

    # --- step 3: config --------------------------------------------------
    try:
        resolved_path = resolve_config_path(args.config)
        config = load_config(resolved_path)
    except ConfigError as exc:
        _LOGGER.error("Configuration error: %s", exc)
        return EXIT_CONFIG_ERROR

    # --- step 5: bulb ----------------------------------------------------
    try:
        bulb = select_configured_bulb(
            label=config.bulb_label, mac=config.bulb_mac
        )
    except BulbUnavailableError as exc:
        _LOGGER.error(
            "No LIFX bulb found on the LAN; cannot start. "
            "Check that the bulb is powered on and reachable: %s",
            exc,
        )
        return EXIT_BULB_UNAVAILABLE

    # --- step 6: original-state capture ---------------------------------
    snapshot = capture_bulb_state(bulb)

    # --- step 4: detector wiring (deferred until bulb is known so any ---
    # bulb-side failure short-circuits cheaply above). The detector resolves
    # on every poll and only rebuilds its tailer when the path changes, so it
    # follows New Teams log rollover without losing last-known state.
    log_detector = RotatingLogDetector(resolve_log_path)

    # --- step 7: stop event + SIGINT handler ----------------------------
    stop_event = threading.Event()
    previous_handler = install_sigint_handler(stop_event)

    # --- step 8 + 9: run + clean shutdown -------------------------------
    try:
        run_loop(
            config,
            bulb,
            stop_event=stop_event,
            log_detector=log_detector,
            process_detector=is_teams_running,
            camera_detector=is_camera_in_use_by_teams,
            sleep=stop_event.wait,
        )
    except KeyboardInterrupt:
        # Defense-in-depth: the SIGINT handler should set stop_event
        # and let the loop exit normally, but if a Ctrl+C lands
        # between the handler install and the first cycle check,
        # Python may still raise here. Treat as a clean shutdown.
        _LOGGER.info("KeyboardInterrupt received; shutting down")
    finally:
        signal.signal(signal.SIGINT, previous_handler)
        restore_bulb_state(bulb, snapshot)
        _LOGGER.info("shutting down")

    return EXIT_OK
