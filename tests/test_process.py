"""Tests for :mod:`teamtrafficlight.detectors.teams_process`.

Covers (per Beads task ``teamTrafficLight-rb5`` / T007):

* The three canonical Teams executable names match regardless of
  casing.
* Iteration short-circuits on the first match.
* Empty and all-noise iterators return ``False``.
* Per-process :class:`psutil.Error` (``NoSuchProcess``,
  ``AccessDenied``) raised while reading ``proc.info`` is swallowed
  and iteration continues.
* A top-level exception escaping :func:`psutil.process_iter` itself
  is logged at WARNING and the function returns ``False``.
* :data:`TEAMS_PROCESS_NAMES` is the documented frozenset shape.

All tests stub ``psutil.process_iter`` via ``monkeypatch.setattr`` so
they never touch the real process table and therefore run on any OS.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import psutil
import pytest

from teamtrafficlight.detectors import teams_process
from teamtrafficlight.detectors.teams_process import (
    TEAMS_PROCESS_NAMES,
    is_teams_running,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeProc:
    """Stand-in for a ``psutil.Process`` exposing only ``.info``."""

    def __init__(self, name: str | None) -> None:
        self.info: dict[str, Any] = {"name": name}


class _RaisingProc:
    """Stand-in whose ``.info`` access raises a given exception."""

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    @property
    def info(self) -> dict[str, Any]:  # pragma: no cover - trivial
        raise self._exc


def _install_iter(
    monkeypatch: pytest.MonkeyPatch,
    procs: list[Any] | Iterator[Any],
) -> None:
    """Replace ``psutil.process_iter`` with one that yields ``procs``.

    We patch the symbol imported into the module under test so the
    real ``psutil.process_iter`` is never invoked.
    """

    def fake_process_iter(attrs: list[str] | None = None) -> Iterator[Any]:
        # Mirror plan.md: callers must request only the ``name`` attr.
        assert attrs == ["name"], f"expected attrs=['name'], got {attrs!r}"
        yield from procs

    monkeypatch.setattr(teams_process.psutil, "process_iter", fake_process_iter)


def _install_iter_raises(
    monkeypatch: pytest.MonkeyPatch,
    exc: BaseException,
) -> None:
    """Replace ``psutil.process_iter`` with a callable that raises."""

    def fake_process_iter(attrs: list[str] | None = None) -> Iterator[Any]:
        raise exc

    monkeypatch.setattr(teams_process.psutil, "process_iter", fake_process_iter)


# ---------------------------------------------------------------------------
# TEAMS_PROCESS_NAMES constant
# ---------------------------------------------------------------------------


class TestTeamsProcessNamesConstant:
    def test_is_a_frozenset(self) -> None:
        assert isinstance(TEAMS_PROCESS_NAMES, frozenset)

    def test_has_exactly_three_members(self) -> None:
        assert len(TEAMS_PROCESS_NAMES) == 3

    def test_all_members_are_lowercase(self) -> None:
        for name in TEAMS_PROCESS_NAMES:
            assert name == name.lower(), name

    def test_contains_expected_executables(self) -> None:
        assert TEAMS_PROCESS_NAMES == frozenset(
            {"teams.exe", "ms-teams.exe", "msteams.exe"}
        )


# ---------------------------------------------------------------------------
# Present cases
# ---------------------------------------------------------------------------


class TestIsTeamsRunningPresent:
    @pytest.mark.parametrize(
        "name",
        [
            "Teams.exe",  # classic Teams, conventional casing
            "teams.exe",  # all-lowercase
            "TEAMS.EXE",  # all-uppercase
            "ms-teams.exe",  # new Teams
            "MS-Teams.exe",  # mixed-case new Teams
            "msteams.exe",  # alt new-Teams binary
            "MsTeams.exe",  # mixed-case alt
        ],
    )
    def test_single_matching_process_returns_true(
        self,
        monkeypatch: pytest.MonkeyPatch,
        name: str,
    ) -> None:
        _install_iter(monkeypatch, [_FakeProc(name)])
        assert is_teams_running() is True

    def test_match_among_many_noise_processes(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        noise = [_FakeProc(f"noise{i}.exe") for i in range(50)]
        procs = [*noise, _FakeProc("Teams.exe"), _FakeProc("tail.exe")]
        _install_iter(monkeypatch, procs)
        assert is_teams_running() is True

    def test_short_circuits_on_first_match(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Verify the iterator stops being consumed after a hit."""
        consumed: list[str] = []

        def gen() -> Iterator[_FakeProc]:
            for i in range(10):
                consumed.append(f"noise{i}")
                yield _FakeProc(f"noise{i}.exe")
            consumed.append("teams")
            yield _FakeProc("Teams.exe")
            # If is_teams_running keeps going we'd see this entry too.
            consumed.append("after")
            yield _FakeProc("after.exe")

        _install_iter(monkeypatch, gen())
        assert is_teams_running() is True
        # 10 noise + the Teams entry, but NOT "after".
        assert consumed[-1] == "teams"
        assert "after" not in consumed


# ---------------------------------------------------------------------------
# Absent cases
# ---------------------------------------------------------------------------


class TestIsTeamsRunningAbsent:
    def test_empty_iterator_returns_false(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_iter(monkeypatch, [])
        assert is_teams_running() is False

    def test_many_noise_processes_returns_false(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        procs = [_FakeProc(f"proc{i}.exe") for i in range(100)]
        _install_iter(monkeypatch, procs)
        assert is_teams_running() is False

    def test_name_substring_does_not_match(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``teamsoverlay.exe`` must not be confused with ``Teams.exe``."""
        procs = [
            _FakeProc("teamsoverlay.exe"),
            _FakeProc("notteams.exe"),
            _FakeProc("teams"),  # missing .exe suffix
        ]
        _install_iter(monkeypatch, procs)
        assert is_teams_running() is False

    def test_none_name_is_skipped(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A process whose name attribute came back ``None`` is benign."""
        _install_iter(monkeypatch, [_FakeProc(None), _FakeProc("other.exe")])
        assert is_teams_running() is False


# ---------------------------------------------------------------------------
# Per-process psutil.Error handling
# ---------------------------------------------------------------------------


class TestPerProcessErrors:
    def test_no_such_process_is_skipped_and_iteration_continues(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        procs = [
            _RaisingProc(psutil.NoSuchProcess(pid=42)),
            _FakeProc("Teams.exe"),
        ]
        _install_iter(monkeypatch, procs)
        assert is_teams_running() is True

    def test_access_denied_is_skipped_and_iteration_continues(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        procs = [
            _RaisingProc(psutil.AccessDenied(pid=99)),
            _FakeProc("ms-teams.exe"),
        ]
        _install_iter(monkeypatch, procs)
        assert is_teams_running() is True

    def test_access_denied_then_no_match_returns_false(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        procs = [
            _RaisingProc(psutil.AccessDenied(pid=1)),
            _FakeProc("svchost.exe"),
            _RaisingProc(psutil.NoSuchProcess(pid=2)),
            _FakeProc("explorer.exe"),
        ]
        _install_iter(monkeypatch, procs)
        assert is_teams_running() is False

    def test_zombie_process_is_skipped(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        procs = [
            _RaisingProc(psutil.ZombieProcess(pid=7)),
            _FakeProc("teams.exe"),
        ]
        _install_iter(monkeypatch, procs)
        assert is_teams_running() is True


# ---------------------------------------------------------------------------
# Top-level exception handling
# ---------------------------------------------------------------------------


class TestTopLevelException:
    def test_runtime_error_returns_false(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_iter_raises(monkeypatch, RuntimeError("simulated failure"))
        assert is_teams_running() is False

    def test_runtime_error_logs_warning(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _install_iter_raises(monkeypatch, RuntimeError("simulated failure"))
        with caplog.at_level(
            logging.WARNING,
            logger="teamtrafficlight.detectors.teams_process",
        ):
            assert is_teams_running() is False
        warnings = [
            r
            for r in caplog.records
            if r.name == "teamtrafficlight.detectors.teams_process"
            and r.levelno == logging.WARNING
        ]
        assert warnings, "expected a WARNING on the teams_process logger"
        # The logged message must mention the underlying exception text so
        # operators have something actionable to grep for.
        joined = " ".join(r.getMessage() for r in warnings)
        assert "simulated failure" in joined

    def test_os_error_is_also_caught(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Non-psutil failures from process_iter must not crash callers."""
        _install_iter_raises(monkeypatch, OSError("kernel said no"))
        with caplog.at_level(
            logging.WARNING,
            logger="teamtrafficlight.detectors.teams_process",
        ):
            assert is_teams_running() is False
        assert any(
            r.levelno == logging.WARNING
            and r.name == "teamtrafficlight.detectors.teams_process"
            for r in caplog.records
        )
