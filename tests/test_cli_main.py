"""Tests for the T013 CLI orchestrator surface in :mod:`teamtrafficlight.cli`.

Covers, per Beads task ``teamTrafficLight-4e0`` / T013:

* :func:`parse_args` argv shapes (no args, ``--config``, ``--verbose``,
  both, and ``--help`` short-circuit semantics).
* :func:`resolve_config_path` -- each layer of the §3.1 discovery
  order (CLI flag wins; cwd file when no flag; ``%APPDATA%`` file
  when neither; packaged default when none) and the INFO log of the
  resolved path.
* :class:`StatefulLogDetector` / :func:`make_log_detector` -- presence
  and in-call state retention across quiet polls, decisive updates,
  tailer exceptions re-emitting last-known, and the ``None``-tailer
  fallback returning the documented safe defaults.
* :func:`capture_bulb_state` -- happy path returns a ``(power, color)``
  snapshot; LAN errors return the sentinel and log a WARNING.
* :func:`restore_bulb_state` -- happy path issues both writes;
  sentinel is a no-op; per-call LAN errors are wrapped independently.
* :func:`install_sigint_handler` -- returns the previous handler and
  the installed handler sets the stop event when invoked.
* :func:`main` -- happy path returns ``EXIT_OK``, calls
  :func:`run_loop` with the expected callables, restores bulb state
  on shutdown, logs ``shutting down`` at INFO, and restores the
  prior SIGINT handler; config-error path returns
  ``EXIT_CONFIG_ERROR`` without touching the bulb;
  :class:`BulbUnavailableError` path returns ``EXIT_BULB_UNAVAILABLE``
  with a friendly error message; ``--verbose`` flips the root level
  to DEBUG; running ``main`` twice does not duplicate logging
  handlers; the SIGINT handler is restored to the previous value
  after ``main`` returns.
* :mod:`teamtrafficlight.__main__` -- the module-level entry point
  delegates to :func:`cli.main` and exits with its return code.

All tests use ``monkeypatch`` to stub out real LAN / registry / psutil
calls. No real LIFX traffic, no real ``winreg``, no real
``time.sleep``. The suite runs in milliseconds on any OS.
"""

from __future__ import annotations

import logging
import runpy
import signal
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from lifxlan.errors import WorkflowException

from teamtrafficlight import cli
from teamtrafficlight.cli import (
    _BULB_SNAPSHOT_UNAVAILABLE,
    DEFAULT_LOG_FAILURE_IN_CALL,
    DEFAULT_UNKNOWN_PRESENCE,
    EXIT_BULB_UNAVAILABLE,
    EXIT_CONFIG_ERROR,
    EXIT_OK,
    RotatingLogDetector,
    StatefulLogDetector,
    capture_bulb_state,
    install_sigint_handler,
    main,
    make_log_detector,
    parse_args,
    resolve_config_path,
    restore_bulb_state,
)
from teamtrafficlight.config import (
    Condition,
    ConfigError,
    ConfigResult,
)
from teamtrafficlight.detectors.teams_log import LogScanResult
from teamtrafficlight.output.lifx_bulb import BulbUnavailableError

_LOGGER_NAME = "teamtrafficlight.cli"


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def _example_config_path() -> Path:
    """Return the absolute path to the packaged ``config.toml.example``."""
    # tests/ -> repo root -> config.toml.example
    return Path(__file__).resolve().parent.parent / "config.toml.example"


def _make_minimal_config() -> ConfigResult:
    """Build a one-condition :class:`ConfigResult` for ``main`` happy paths."""
    return ConfigResult(
        path=Path("test://config"),
        poll_interval_seconds=5,
        bulb_label=None,
        bulb_mac=None,
        conditions=[
            Condition(
                name="catch_all",
                presence="*",
                in_call="any",
                camera="any",
                color="green",
            )
        ],
    )


class _FakeTailer:
    """Stand-in for :class:`LogTailer` used by stateful-detector tests.

    ``batches`` is a list of "what ``read_new_lines`` returns on call
    N". Once exhausted, subsequent calls return an empty list (the
    steady-state quiet-poll case). If a batch is an :class:`Exception`
    instance, the call raises it instead.
    """

    def __init__(self, batches: list[Any]) -> None:
        self._batches = list(batches)
        self._idx = 0
        self.calls: int = 0

    def read_new_lines(self) -> list[str]:
        self.calls += 1
        if self._idx >= len(self._batches):
            return []
        batch = self._batches[self._idx]
        self._idx += 1
        if isinstance(batch, BaseException):
            raise batch
        return list(batch)


# ===========================================================================
# parse_args
# ===========================================================================


class TestParseArgs:
    """Argument parser covers --config and --verbose in all combinations."""

    def test_no_args_yields_defaults(self) -> None:
        args = parse_args([])
        assert args.config is None
        assert args.verbose is False

    def test_config_flag_returns_path(self) -> None:
        args = parse_args(["--config", "foo.toml"])
        assert args.config == Path("foo.toml")
        assert args.verbose is False

    def test_verbose_flag_sets_true(self) -> None:
        args = parse_args(["--verbose"])
        assert args.config is None
        assert args.verbose is True

    def test_both_flags_together(self) -> None:
        args = parse_args(["--config", "x/y.toml", "--verbose"])
        assert args.config == Path("x/y.toml")
        assert args.verbose is True

    def test_help_exits_via_system_exit(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # argparse short-circuits --help with SystemExit(0); main()
        # leaves that uncaught so shell pipelines see the right code.
        with pytest.raises(SystemExit) as info:
            parse_args(["--help"])
        assert info.value.code == 0
        captured = capsys.readouterr()
        assert "usage:" in captured.out
        assert "--config" in captured.out
        assert "--verbose" in captured.out


# ===========================================================================
# resolve_config_path
# ===========================================================================


class TestResolveConfigPath:
    """The §3.1 discovery order, exercised one layer at a time."""

    def test_cli_flag_wins_when_path_exists(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # ARRANGE: a temp config file that the CLI flag points at.
        explicit = tmp_path / "explicit.toml"
        explicit.write_text("poll_interval_seconds = 5\n", encoding="utf-8")

        # ACT
        with caplog.at_level(logging.INFO, logger=_LOGGER_NAME):
            resolved = resolve_config_path(explicit)

        # ASSERT
        assert resolved == explicit
        assert any(
            "Using config file" in rec.message and str(explicit) in rec.message
            for rec in caplog.records
        )

    def test_cwd_file_wins_when_no_cli_flag(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # ARRANGE: chdir to a tmp dir containing a config.toml; clear
        # APPDATA so the cwd file outranks the APPDATA branch.
        cwd_cfg = tmp_path / "config.toml"
        cwd_cfg.write_text("poll_interval_seconds = 5\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("APPDATA", raising=False)

        # ACT
        with caplog.at_level(logging.INFO, logger=_LOGGER_NAME):
            resolved = resolve_config_path(None)

        # ASSERT
        assert resolved == cwd_cfg
        assert any("Using config file" in r.message for r in caplog.records)

    def test_appdata_file_used_when_cwd_absent(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # ARRANGE: cwd has no config; APPDATA does.
        empty_cwd = tmp_path / "empty"
        empty_cwd.mkdir()
        appdata_root = tmp_path / "appdata"
        cfg_dir = appdata_root / "teamTrafficLight"
        cfg_dir.mkdir(parents=True)
        appdata_cfg = cfg_dir / "config.toml"
        appdata_cfg.write_text("poll_interval_seconds = 5\n", encoding="utf-8")

        monkeypatch.chdir(empty_cwd)
        monkeypatch.setenv("APPDATA", str(appdata_root))

        # ACT
        resolved = resolve_config_path(None)

        # ASSERT
        assert resolved == appdata_cfg

    def test_packaged_default_used_when_no_other_layer_resolves(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # ARRANGE: empty cwd, no APPDATA file -- discovery must fall
        # all the way through to the packaged ``config.toml.example``
        # that ships at the repo root.
        empty_cwd = tmp_path / "empty"
        empty_cwd.mkdir()
        monkeypatch.chdir(empty_cwd)
        monkeypatch.delenv("APPDATA", raising=False)

        # ACT
        resolved = resolve_config_path(None)

        # ASSERT: discovery returned the packaged default file.
        assert resolved == _example_config_path()
        assert resolved.is_file()

    def test_explicit_missing_path_raises_config_error(
        self,
        tmp_path: Path,
    ) -> None:
        # ARRANGE: a CLI-supplied path that does not exist.
        missing = tmp_path / "does-not-exist.toml"

        # ACT / ASSERT
        with pytest.raises(ConfigError) as info:
            resolve_config_path(missing)
        assert "does not exist" in str(info.value)


# ===========================================================================
# StatefulLogDetector + make_log_detector
# ===========================================================================


class TestStatefulLogDetector:
    """Forward observation #2: state retention across quiet polls."""

    def test_initial_reading_is_safe_defaults(self) -> None:
        # ARRANGE: empty tailer, fresh detector.
        tailer = _FakeTailer(batches=[[]])
        detector = StatefulLogDetector(tailer)

        # ACT
        presence, in_call = detector()

        # ASSERT
        assert presence == DEFAULT_UNKNOWN_PRESENCE
        assert in_call is DEFAULT_LOG_FAILURE_IN_CALL

    def test_decisive_reading_updates_state(self) -> None:
        # ARRANGE: scanner returns Available + True.
        tailer = _FakeTailer(batches=[["line1"]])
        scan = MagicMock(
            return_value=LogScanResult(
                latest_presence="Available",
                latest_in_call=True,
                incoming_ring_count=0,
            )
        )
        detector = StatefulLogDetector(tailer, scan=scan)

        # ACT
        presence, in_call = detector()

        # ASSERT
        assert presence == "Available"
        assert in_call is True
        assert detector.last_presence == "Available"
        assert detector.last_in_call is True

    def test_quiet_poll_after_decisive_re_emits_last_known(self) -> None:
        # ARRANGE: cycle 1 has presence=Busy; cycle 2 is quiet (Nones).
        tailer = _FakeTailer(batches=[["busy_line"], []])
        scan_results = [
            LogScanResult(
                latest_presence="Busy",
                latest_in_call=False,
                incoming_ring_count=0,
            ),
            LogScanResult(
                latest_presence=None,
                latest_in_call=None,
                incoming_ring_count=0,
            ),
        ]
        scan = MagicMock(side_effect=scan_results)
        detector = StatefulLogDetector(tailer, scan=scan)

        # ACT
        first = detector()
        second = detector()

        # ASSERT
        assert first == ("Busy", False)
        # Quiet poll re-emits last-known instead of resetting to Unknown.
        assert second == ("Busy", False)

    def test_presence_and_in_call_update_independently(self) -> None:
        # Cycle 1: presence-only update. Cycle 2: in_call-only update.
        tailer = _FakeTailer(batches=[["a"], ["b"]])
        scan = MagicMock(
            side_effect=[
                LogScanResult(
                    latest_presence="DoNotDisturb",
                    latest_in_call=None,
                    incoming_ring_count=0,
                ),
                LogScanResult(
                    latest_presence=None,
                    latest_in_call=True,
                    incoming_ring_count=0,
                ),
            ]
        )
        detector = StatefulLogDetector(tailer, scan=scan)

        assert detector() == ("DoNotDisturb", False)
        # presence preserved, in_call updated to True.
        assert detector() == ("DoNotDisturb", True)

    def test_tailer_exception_re_emits_last_known_and_logs_warning(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # ARRANGE: cycle 1 succeeds with Presenting; cycle 2 raises.
        boom = RuntimeError("disk gone")
        tailer = _FakeTailer(batches=[["x"], boom])
        scan = MagicMock(
            return_value=LogScanResult(
                latest_presence="Presenting",
                latest_in_call=True,
                incoming_ring_count=0,
            )
        )
        detector = StatefulLogDetector(tailer, scan=scan)

        # ACT
        first = detector()
        with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
            second = detector()

        # ASSERT
        assert first == ("Presenting", True)
        assert second == ("Presenting", True)
        assert any(
            "log tailer raised" in rec.message for rec in caplog.records
        )

    def test_scanner_exception_re_emits_last_known_and_logs_warning(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # ARRANGE: tailer always succeeds; scanner raises on cycle 2.
        tailer = _FakeTailer(batches=[["x"], ["y"]])
        boom = ValueError("bad batch")
        scan = MagicMock(
            side_effect=[
                LogScanResult(
                    latest_presence="Available",
                    latest_in_call=False,
                    incoming_ring_count=0,
                ),
                boom,
            ]
        )
        detector = StatefulLogDetector(tailer, scan=scan)

        # ACT
        first = detector()
        with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
            second = detector()

        # ASSERT
        assert first == ("Available", False)
        assert second == ("Available", False)
        assert any(
            "log scanner raised" in rec.message for rec in caplog.records
        )


class TestRotatingLogDetector:
    def test_switches_to_new_resolved_path_and_preserves_quiet_state(
        self, tmp_path: Path
    ) -> None:
        old_log = tmp_path / "MSTeams_old.log"
        new_log = tmp_path / "MSTeams_new.log"
        old_log.write_text(
            "2026 INFO TaskbarModule overlay: status Available\n",
            encoding="utf-8",
        )
        new_log.write_text(
            "2026 INFO TaskbarModule overlay: status Busy\n",
            encoding="utf-8",
        )
        resolved_paths = [old_log, old_log, new_log, new_log]

        def resolver() -> Path | None:
            return resolved_paths.pop(0)

        detector = RotatingLogDetector(resolver, backfill_lines=20)

        assert detector() == ("Available", False)
        assert detector() == ("Available", False)
        assert detector() == ("Busy", False)
        assert detector() == ("Busy", False)

    def test_reuses_tailer_when_resolved_path_is_stable(self, tmp_path: Path) -> None:
        log_path = tmp_path / "MSTeams_current.log"
        log_path.write_text(
            "2026 INFO TaskbarModule overlay: status Available\n",
            encoding="utf-8",
        )
        created_paths: list[Path] = []

        class RecordingTailer:
            def __init__(self, path: Path, backfill_lines: int = 1000) -> None:
                created_paths.append(path)
                self._tailer = cli.LogTailer(path, backfill_lines=backfill_lines)

            def read_new_lines(self) -> list[str]:
                return self._tailer.read_new_lines()

        detector = RotatingLogDetector(
            lambda: log_path,
            tailer_factory=RecordingTailer,
        )

        assert detector() == ("Available", False)
        assert detector() == ("Available", False)
        assert created_paths == [log_path]

    def test_default_startup_backfill_sees_new_teams_presence_behind_noise(
        self, tmp_path: Path
    ) -> None:
        log_path = tmp_path / "MSTeams_current.log"
        busy_line = (
            "2026-05-18T19:03:02.000Z INFO TaskbarModule "
            "overlay: updating shell overlay with status Busy"
        )
        noise_lines = [
            f"2026 INFO NoiseModule heartbeat {i:04d}" for i in range(1001)
        ]
        log_path.write_text(
            "\n".join([busy_line, *noise_lines]) + "\n",
            encoding="utf-8",
        )

        detector = RotatingLogDetector(lambda: log_path)

        assert detector() == ("Busy", False)


class TestMakeLogDetectorFactory:
    """The :func:`make_log_detector` factory dispatches on tailer presence."""

    def test_real_tailer_yields_stateful_detector(self) -> None:
        tailer = _FakeTailer(batches=[[]])
        detector = make_log_detector(tailer)  # type: ignore[arg-type]
        assert isinstance(detector, StatefulLogDetector)

    def test_none_tailer_yields_fallback_emitting_unknown(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # ARRANGE
        with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
            detector = make_log_detector(None)

        # ACT: any number of calls always returns the safe defaults.
        first = detector()
        second = detector()

        # ASSERT
        assert first == (DEFAULT_UNKNOWN_PRESENCE, DEFAULT_LOG_FAILURE_IN_CALL)
        assert second == first
        assert any(
            "no Teams log file resolved" in rec.message
            for rec in caplog.records
        )


# ===========================================================================
# capture_bulb_state + restore_bulb_state
# ===========================================================================


class TestCaptureBulbState:
    """Reading the bulb's pre-run power/color so shutdown can restore it."""

    def test_happy_path_returns_power_color_tuple(self) -> None:
        bulb = MagicMock()
        bulb.get_power.return_value = 65535
        bulb.get_color.return_value = (100, 200, 300, 3500)

        snapshot = capture_bulb_state(bulb)

        assert snapshot == (65535, (100, 200, 300, 3500))
        bulb.get_power.assert_called_once_with()
        bulb.get_color.assert_called_once_with()

    def test_workflow_exception_on_power_returns_sentinel(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        bulb = MagicMock()
        bulb.get_power.side_effect = WorkflowException("bulb unreachable")

        with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
            snapshot = capture_bulb_state(bulb)

        assert snapshot is _BULB_SNAPSHOT_UNAVAILABLE
        # get_color must not have been called once get_power failed.
        bulb.get_color.assert_not_called()
        assert any(
            "could not capture original bulb state" in rec.message
            for rec in caplog.records
        )

    def test_oserror_on_color_returns_sentinel(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        bulb = MagicMock()
        bulb.get_power.return_value = 0
        bulb.get_color.side_effect = OSError("socket reset")

        with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
            snapshot = capture_bulb_state(bulb)

        assert snapshot is _BULB_SNAPSHOT_UNAVAILABLE
        assert any(
            "could not capture original bulb state" in rec.message
            for rec in caplog.records
        )


class TestRestoreBulbState:
    """Writing the captured snapshot back to the bulb on clean shutdown."""

    def test_happy_path_calls_set_power_then_set_color(self) -> None:
        bulb = MagicMock()
        snapshot = (65535, (1, 2, 3, 4))

        restore_bulb_state(bulb, snapshot)

        bulb.set_power.assert_called_once_with(65535)
        bulb.set_color.assert_called_once_with((1, 2, 3, 4))

    def test_sentinel_is_a_noop(self) -> None:
        # ARRANGE: simulate a failed capture.
        bulb = MagicMock()

        # ACT
        restore_bulb_state(bulb, _BULB_SNAPSHOT_UNAVAILABLE)

        # ASSERT: neither write was issued.
        bulb.set_power.assert_not_called()
        bulb.set_color.assert_not_called()

    def test_set_power_failure_does_not_skip_set_color(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Each call is wrapped independently per the task description.
        bulb = MagicMock()
        bulb.set_power.side_effect = WorkflowException("power failed")
        snapshot = (1, (5, 6, 7, 8))

        with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
            restore_bulb_state(bulb, snapshot)

        bulb.set_power.assert_called_once_with(1)
        # set_color must still have been attempted.
        bulb.set_color.assert_called_once_with((5, 6, 7, 8))
        assert any(
            "restore: bulb.set_power" in rec.message and "failed" in rec.message
            for rec in caplog.records
        )

    def test_set_color_failure_logs_but_does_not_raise(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        bulb = MagicMock()
        bulb.set_color.side_effect = WorkflowException("color failed")
        snapshot = (0, (9, 9, 9, 9))

        with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
            restore_bulb_state(bulb, snapshot)  # must not raise

        assert any(
            "restore: bulb.set_color" in rec.message and "failed" in rec.message
            for rec in caplog.records
        )

    def test_oserror_during_restore_is_also_caught(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # OSError covers socket-layer failures from the same lifxlan
        # code path -- the restore must still degrade gracefully.
        bulb = MagicMock()
        bulb.set_power.side_effect = OSError("ENETUNREACH")
        bulb.set_color.side_effect = OSError("ENETUNREACH")
        snapshot = (1, (1, 1, 1, 1))

        with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
            restore_bulb_state(bulb, snapshot)  # must not raise

        bulb.set_power.assert_called_once()
        bulb.set_color.assert_called_once()


# ===========================================================================
# install_sigint_handler
# ===========================================================================


class TestInstallSigintHandler:
    """The signal handler must set the event and let us restore the prior one."""

    def test_returns_previous_handler_and_installs_new_one(self) -> None:
        # ARRANGE
        original = signal.getsignal(signal.SIGINT)
        stop_event = threading.Event()

        try:
            # ACT
            returned = install_sigint_handler(stop_event)

            # ASSERT: returned the previous handler the OS reported.
            assert returned == original
            # And our handler is now the installed one.
            assert signal.getsignal(signal.SIGINT) is not original
        finally:
            signal.signal(signal.SIGINT, original)

    def test_invoking_installed_handler_sets_the_event(self) -> None:
        # ARRANGE
        original = signal.getsignal(signal.SIGINT)
        stop_event = threading.Event()

        try:
            install_sigint_handler(stop_event)
            handler = signal.getsignal(signal.SIGINT)
            assert callable(handler), "expected a callable handler"

            # ACT: invoke the handler directly (no real signal needed).
            assert not stop_event.is_set()
            handler(signal.SIGINT, None)  # type: ignore[misc]

            # ASSERT
            assert stop_event.is_set()
        finally:
            signal.signal(signal.SIGINT, original)


# ===========================================================================
# main() -- the orchestrator entry point
# ===========================================================================


class TestMainHappyPath:
    """End-to-end ``main`` with every external boundary stubbed."""

    def _wire_main_stubs(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        config: ConfigResult | None = None,
        bulb: MagicMock | None = None,
        run_loop_side_effect: Any = None,
    ) -> tuple[MagicMock, MagicMock]:
        """Stub every external touch ``main`` performs and return them."""
        cfg = config if config is not None else _make_minimal_config()
        if bulb is None:
            bulb_obj = MagicMock()
            bulb_obj.get_power.return_value = 0
            bulb_obj.get_color.return_value = (0, 0, 0, 0)
        else:
            bulb_obj = bulb

        # Config layer.
        monkeypatch.setattr(
            cli, "resolve_config_path", lambda _p: cfg.path
        )
        monkeypatch.setattr(cli, "load_config", lambda _p: cfg)

        # Bulb layer.
        monkeypatch.setattr(
            cli, "select_configured_bulb", lambda **_kw: bulb_obj
        )

        # Log resolution -- pretend no log file so we don't open one.
        monkeypatch.setattr(cli, "resolve_log_path", lambda: None)

        # run_loop -- we don't want the real loop to spin.
        run_loop_mock = MagicMock(side_effect=run_loop_side_effect)
        monkeypatch.setattr(cli, "run_loop", run_loop_mock)

        return run_loop_mock, bulb_obj

    def test_returns_exit_ok_on_normal_shutdown(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # ARRANGE
        run_loop_mock, _bulb = self._wire_main_stubs(monkeypatch)

        # ACT
        rc = main([])

        # ASSERT
        assert rc == EXIT_OK
        run_loop_mock.assert_called_once()

    def test_run_loop_called_with_expected_callables(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # ARRANGE
        run_loop_mock, bulb = self._wire_main_stubs(monkeypatch)

        # ACT
        main([])

        # ASSERT: positional args.
        positional_args, kwargs = run_loop_mock.call_args
        assert len(positional_args) == 2
        assert positional_args[1] is bulb

        # The detector callables come from our module-level imports.
        assert kwargs["process_detector"] is cli.is_teams_running
        assert kwargs["camera_detector"] is cli.is_camera_in_use_by_teams
        # Log detector is the make_log_detector(None) fallback (callable).
        assert callable(kwargs["log_detector"])
        # The sleep injection is the bound stop_event.wait (forward obs. #1).
        # Bound methods compare equal when underlying ``__self__`` and
        # ``__func__`` match (``is`` would fail because each attribute
        # access creates a fresh bound-method object).
        stop_event = kwargs["stop_event"]
        assert isinstance(stop_event, threading.Event)
        sleep_callable = kwargs["sleep"]
        assert sleep_callable == stop_event.wait
        assert getattr(sleep_callable, "__self__", None) is stop_event
        assert getattr(sleep_callable, "__func__", None) is threading.Event.wait

    def test_bulb_state_captured_before_loop_and_restored_after(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # ARRANGE: bulb returns specific original state.
        bulb = MagicMock()
        bulb.get_power.return_value = 12345
        bulb.get_color.return_value = (1, 2, 3, 4)
        _run_loop, _b = self._wire_main_stubs(monkeypatch, bulb=bulb)

        # ACT
        rc = main([])

        # ASSERT
        assert rc == EXIT_OK
        # Captured up-front
        bulb.get_power.assert_called_once_with()
        bulb.get_color.assert_called_once_with()
        # Restored on shutdown.
        bulb.set_power.assert_called_once_with(12345)
        bulb.set_color.assert_called_once_with((1, 2, 3, 4))

    def test_shutting_down_logged_at_info_on_clean_exit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # ARRANGE
        self._wire_main_stubs(monkeypatch)

        # ACT
        with caplog.at_level(logging.INFO, logger=_LOGGER_NAME):
            rc = main([])

        # ASSERT
        assert rc == EXIT_OK
        assert any(
            rec.message == "shutting down" and rec.levelno == logging.INFO
            for rec in caplog.records
        )

    def test_keyboard_interrupt_during_loop_still_runs_finally(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # ARRANGE: run_loop raises KeyboardInterrupt (e.g. Ctrl+C lands
        # between handler install and the first stop_event check).
        bulb = MagicMock()
        bulb.get_power.return_value = 1
        bulb.get_color.return_value = (5, 5, 5, 5)
        self._wire_main_stubs(
            monkeypatch,
            bulb=bulb,
            run_loop_side_effect=KeyboardInterrupt(),
        )

        # ACT
        with caplog.at_level(logging.INFO, logger=_LOGGER_NAME):
            rc = main([])

        # ASSERT
        assert rc == EXIT_OK
        # Bulb still restored
        bulb.set_power.assert_called_once_with(1)
        bulb.set_color.assert_called_once_with((5, 5, 5, 5))
        # And "shutting down" still logged.
        assert any(
            rec.message == "shutting down" for rec in caplog.records
        )

    def test_sigint_handler_restored_to_previous_after_main_returns(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # ARRANGE
        self._wire_main_stubs(monkeypatch)
        prior = signal.getsignal(signal.SIGINT)

        # ACT
        main([])

        # ASSERT
        assert signal.getsignal(signal.SIGINT) == prior


class TestMainConfigErrorPath:
    """Config failures must exit cleanly without touching the bulb."""

    def test_config_error_returns_exit_config_error_and_does_not_touch_bulb(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # ARRANGE: discovery succeeds, but load fails validation.
        monkeypatch.setattr(
            cli, "resolve_config_path", lambda _p: Path("/fake/config.toml")
        )

        def _bad_load(_p: Path) -> ConfigResult:
            raise ConfigError("bad presence token 'Banana'")

        monkeypatch.setattr(cli, "load_config", _bad_load)

        select_mock = MagicMock()
        monkeypatch.setattr(cli, "select_configured_bulb", select_mock)
        run_loop_mock = MagicMock()
        monkeypatch.setattr(cli, "run_loop", run_loop_mock)

        # ACT
        with caplog.at_level(logging.ERROR, logger=_LOGGER_NAME):
            rc = main([])

        # ASSERT
        assert rc == EXIT_CONFIG_ERROR
        select_mock.assert_not_called()
        run_loop_mock.assert_not_called()
        assert any(
            "Configuration error" in rec.message and rec.levelno == logging.ERROR
            for rec in caplog.records
        )

    def test_resolve_config_path_error_also_returns_exit_config_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # ARRANGE: the discovery layer raises (e.g. --config to a
        # missing path). Must be caught and reported the same way.
        def _bad_resolve(_p: Path | None) -> Path:
            raise ConfigError("--config path does not exist: /nope.toml")

        monkeypatch.setattr(cli, "resolve_config_path", _bad_resolve)
        # load_config should never be reached, but stub for safety.
        monkeypatch.setattr(
            cli,
            "load_config",
            MagicMock(side_effect=AssertionError("should not be called")),
        )
        select_mock = MagicMock()
        monkeypatch.setattr(cli, "select_configured_bulb", select_mock)

        # ACT
        with caplog.at_level(logging.ERROR, logger=_LOGGER_NAME):
            rc = main([])

        # ASSERT
        assert rc == EXIT_CONFIG_ERROR
        select_mock.assert_not_called()


class TestMainBulbUnavailablePath:
    """Bulb-discovery failures must exit cleanly with a friendly error."""

    def test_bulb_unavailable_returns_exit_bulb_unavailable(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # ARRANGE: config loads cleanly; bulb discovery raises.
        cfg = _make_minimal_config()
        monkeypatch.setattr(
            cli, "resolve_config_path", lambda _p: cfg.path
        )
        monkeypatch.setattr(cli, "load_config", lambda _p: cfg)
        monkeypatch.setattr(
            cli,
            "select_configured_bulb",
            MagicMock(
                side_effect=BulbUnavailableError("LIFX discovery returned 0 bulbs")
            ),
        )
        run_loop_mock = MagicMock()
        monkeypatch.setattr(cli, "run_loop", run_loop_mock)

        # ACT
        with caplog.at_level(logging.ERROR, logger=_LOGGER_NAME):
            rc = main([])

        # ASSERT
        assert rc == EXIT_BULB_UNAVAILABLE
        run_loop_mock.assert_not_called()
        # Friendly framing per the task description.
        assert any(
            "No LIFX bulb found" in rec.message and rec.levelno == logging.ERROR
            for rec in caplog.records
        )


class TestMainLogging:
    """``--verbose`` semantics and idempotent handler setup."""

    def _stub_to_let_main_complete(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = _make_minimal_config()
        bulb = MagicMock()
        bulb.get_power.return_value = 0
        bulb.get_color.return_value = (0, 0, 0, 0)
        monkeypatch.setattr(
            cli, "resolve_config_path", lambda _p: cfg.path
        )
        monkeypatch.setattr(cli, "load_config", lambda _p: cfg)
        monkeypatch.setattr(
            cli, "select_configured_bulb", lambda **_kw: bulb
        )
        monkeypatch.setattr(cli, "resolve_log_path", lambda: None)
        monkeypatch.setattr(cli, "run_loop", MagicMock())

    def test_verbose_flag_sets_root_level_to_debug(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ARRANGE
        self._stub_to_let_main_complete(monkeypatch)
        # Save root level so we restore it (test isolation).
        original_level = logging.root.level
        try:
            # ACT
            rc = main(["--verbose"])

            # ASSERT
            assert rc == EXIT_OK
            assert logging.root.level == logging.DEBUG
        finally:
            logging.root.setLevel(original_level)

    def test_default_flags_set_root_level_to_info(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ARRANGE
        self._stub_to_let_main_complete(monkeypatch)
        original_level = logging.root.level
        try:
            # ACT
            rc = main([])

            # ASSERT
            assert rc == EXIT_OK
            assert logging.root.level == logging.INFO
        finally:
            logging.root.setLevel(original_level)

    def test_main_is_idempotent_wrt_root_handler_count(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ARRANGE
        self._stub_to_let_main_complete(monkeypatch)
        original_level = logging.root.level
        original_handlers = list(logging.root.handlers)
        try:
            # ACT: call main() twice.
            main([])
            handlers_after_first = len(logging.root.handlers)
            main([])
            handlers_after_second = len(logging.root.handlers)

            # ASSERT
            assert handlers_after_first == handlers_after_second
        finally:
            logging.root.setLevel(original_level)
            logging.root.handlers = original_handlers


# ===========================================================================
# python -m teamtrafficlight (__main__) module
# ===========================================================================


class TestModuleEntryPoint:
    """``python -m teamtrafficlight`` must delegate to :func:`cli.main`."""

    def test_main_module_calls_cli_main_and_sys_exits_with_return_code(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # ARRANGE: stub cli.main BEFORE runpy imports/runs the module.
        called: dict[str, Any] = {}

        def _fake_main(argv: list[str] | None = None) -> int:
            called["argv"] = argv
            return 7  # arbitrary non-zero so we can prove it's forwarded

        monkeypatch.setattr(cli, "main", _fake_main)

        # ACT: run the module as if invoked with ``python -m ...``.
        with pytest.raises(SystemExit) as info:
            runpy.run_module(
                "teamtrafficlight", run_name="__main__", alter_sys=True
            )

        # ASSERT: cli.main was called and its return code was forwarded.
        assert called  # main was actually invoked
        assert info.value.code == 7
