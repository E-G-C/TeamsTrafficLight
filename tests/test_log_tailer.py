"""Tests for :mod:`teamtrafficlight.detectors.teams_log`.

Covers (per Beads task ``teamTrafficLight-ih4``):

* :func:`resolve_log_path` environment-variable tolerance, latest valid
  classic/New Teams candidate selection, and the New Teams ``MSTeams_*.log``
  filter.
* :class:`LogTailer` startup backfill, incremental tailing,
  rotation/truncation detection, missing-file recovery, partial-line
  deferral, and UTF-8 replacement on bad bytes.

All tests use ``tmp_path`` and pass an explicit ``env`` mapping into
:func:`resolve_log_path` so the suite runs on any OS without touching
real environment variables or filesystem locations.
"""

from __future__ import annotations

import os
from pathlib import Path

from teamtrafficlight.detectors.teams_log import (
    CLASSIC_LOG_RELATIVE,
    NEW_TEAMS_LOGS_RELATIVE,
    LogTailer,
    resolve_log_path,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _new_teams_logs_dir(localappdata_root: Path) -> Path:
    """Create and return the new-Teams logs directory under ``root``."""
    logs = localappdata_root / NEW_TEAMS_LOGS_RELATIVE
    logs.mkdir(parents=True, exist_ok=True)
    return logs


def _classic_log(appdata_root: Path) -> Path:
    """Create and return the classic-Teams ``logs.txt`` under ``root``."""
    classic = appdata_root / CLASSIC_LOG_RELATIVE
    classic.parent.mkdir(parents=True, exist_ok=True)
    classic.write_text("classic log content\n", encoding="utf-8")
    return classic


# ---------------------------------------------------------------------------
# resolve_log_path
# ---------------------------------------------------------------------------


class TestResolveLogPath:
    def test_newer_new_teams_log_wins_over_stale_classic(self, tmp_path: Path) -> None:
        appdata = tmp_path / "appdata"
        local = tmp_path / "local"
        classic = _classic_log(appdata)
        logs = _new_teams_logs_dir(local)
        new_teams = logs / "MSTeams_2026-05-18_18-37-35.43.log"
        new_teams.write_text("new teams log content\n", encoding="utf-8")
        os.utime(classic, (1000, 1000))
        os.utime(new_teams, (3000, 3000))

        result = resolve_log_path(
            env={"APPDATA": str(appdata), "LOCALAPPDATA": str(local)}
        )

        assert result == new_teams

    def test_newer_classic_log_can_still_win_over_old_new_teams(self, tmp_path: Path) -> None:
        appdata = tmp_path / "appdata"
        local = tmp_path / "local"
        classic = _classic_log(appdata)
        logs = _new_teams_logs_dir(local)
        new_teams = logs / "MSTeams_2026-05-18_18-37-35.43.log"
        new_teams.write_text("new teams log content\n", encoding="utf-8")
        os.utime(classic, (3000, 3000))
        os.utime(new_teams, (1000, 1000))

        result = resolve_log_path(
            env={"APPDATA": str(appdata), "LOCALAPPDATA": str(local)}
        )

        assert result == classic

    def test_new_teams_single_log_returned_when_classic_absent(
        self, tmp_path: Path
    ) -> None:
        local = tmp_path / "local"
        logs = _new_teams_logs_dir(local)
        only_log = logs / "MSTeams_2024.log"
        only_log.write_text("hi\n", encoding="utf-8")

        result = resolve_log_path(
            env={"APPDATA": str(tmp_path / "missing"), "LOCALAPPDATA": str(local)}
        )

        assert result == only_log

    def test_new_teams_picks_newest_by_mtime(self, tmp_path: Path) -> None:
        local = tmp_path / "local"
        logs = _new_teams_logs_dir(local)
        a = logs / "MSTeams_a.log"
        b = logs / "MSTeams_b.log"
        c = logs / "MSTeams_c.log"
        for name, p in (("a", a), ("b", b), ("c", c)):
            p.write_text(name, encoding="utf-8")
        os.utime(a, (1000, 1000))
        os.utime(b, (3000, 3000))  # newest
        os.utime(c, (2000, 2000))

        result = resolve_log_path(env={"LOCALAPPDATA": str(local)})

        assert result == b

    def test_new_teams_empty_dir_returns_none(self, tmp_path: Path) -> None:
        local = tmp_path / "local"
        _new_teams_logs_dir(local)  # exists but empty
        result = resolve_log_path(env={"LOCALAPPDATA": str(local)})
        assert result is None

    def test_new_teams_dir_missing_returns_none(self, tmp_path: Path) -> None:
        # LOCALAPPDATA points somewhere real, but the Packages subtree is
        # not present at all. Must not raise.
        result = resolve_log_path(env={"LOCALAPPDATA": str(tmp_path)})
        assert result is None

    def test_both_absent_returns_none(self, tmp_path: Path) -> None:
        result = resolve_log_path(
            env={
                "APPDATA": str(tmp_path / "missing-appdata"),
                "LOCALAPPDATA": str(tmp_path / "missing-local"),
            }
        )
        assert result is None

    def test_appdata_unset_falls_through_to_new_teams(self, tmp_path: Path) -> None:
        local = tmp_path / "local"
        logs = _new_teams_logs_dir(local)
        log = logs / "MSTeams_only.log"
        log.write_text("x", encoding="utf-8")

        # No APPDATA key at all -- must not raise, must fall through.
        result = resolve_log_path(env={"LOCALAPPDATA": str(local)})

        assert result == log

    def test_localappdata_unset_returns_none_when_classic_missing(
        self, tmp_path: Path
    ) -> None:
        # APPDATA points at an empty tree; no LOCALAPPDATA at all.
        result = resolve_log_path(env={"APPDATA": str(tmp_path / "missing")})
        assert result is None

    def test_no_env_at_all_returns_none(self) -> None:
        # Both env vars missing -- the bare-minimum defensive case.
        assert resolve_log_path(env={}) is None

    def test_non_log_files_in_new_teams_dir_are_ignored(self, tmp_path: Path) -> None:
        local = tmp_path / "local"
        logs = _new_teams_logs_dir(local)
        (logs / "not-a-log.txt").write_text("ignore me", encoding="utf-8")
        (logs / "also-not.json").write_text("{}", encoding="utf-8")

        result = resolve_log_path(env={"LOCALAPPDATA": str(local)})

        assert result is None

    def test_new_teams_ignores_non_msteams_log_files(self, tmp_path: Path) -> None:
        local = tmp_path / "local"
        logs = _new_teams_logs_dir(local)
        generic = logs / "debug.log"
        msteams = logs / "MSTeams_current.log"
        generic.write_text("generic", encoding="utf-8")
        msteams.write_text("teams", encoding="utf-8")
        os.utime(generic, (4000, 4000))
        os.utime(msteams, (1000, 1000))

        result = resolve_log_path(env={"LOCALAPPDATA": str(local)})

        assert result == msteams


# ---------------------------------------------------------------------------
# LogTailer
# ---------------------------------------------------------------------------


class TestLogTailer:
    def test_constructor_does_not_open_file(self, tmp_path: Path) -> None:
        # Path that does not exist -- constructor must not raise.
        missing = tmp_path / "never-created.log"
        tailer = LogTailer(missing)
        assert tailer.path == missing

    def test_first_call_small_file_returns_all_lines(self, tmp_path: Path) -> None:
        p = tmp_path / "log.txt"
        p.write_text("a\nb\nc\nd\ne\n", encoding="utf-8")

        tailer = LogTailer(p, backfill_lines=1000)

        assert tailer.read_new_lines() == ["a", "b", "c", "d", "e"]

    def test_first_call_large_file_returns_last_backfill_lines(
        self, tmp_path: Path
    ) -> None:
        p = tmp_path / "log.txt"
        lines = [f"line{i:04d}" for i in range(1500)]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")

        tailer = LogTailer(p, backfill_lines=1000)
        result = tailer.read_new_lines()

        assert len(result) == 1000
        # We should have lines 500..1499, inclusive.
        assert result[0] == "line0500"
        assert result[-1] == "line1499"

    def test_first_call_empty_file_returns_empty(self, tmp_path: Path) -> None:
        p = tmp_path / "log.txt"
        p.write_text("", encoding="utf-8")

        tailer = LogTailer(p)
        assert tailer.read_new_lines() == []

    def test_second_call_returns_only_appended_lines(self, tmp_path: Path) -> None:
        p = tmp_path / "log.txt"
        p.write_text("a\nb\n", encoding="utf-8")
        tailer = LogTailer(p)
        assert tailer.read_new_lines() == ["a", "b"]

        with open(p, "ab") as fh:
            fh.write(b"c\nd\ne\n")

        assert tailer.read_new_lines() == ["c", "d", "e"]

    def test_no_new_data_returns_empty(self, tmp_path: Path) -> None:
        p = tmp_path / "log.txt"
        p.write_text("a\nb\n", encoding="utf-8")
        tailer = LogTailer(p)
        assert tailer.read_new_lines() == ["a", "b"]
        # No changes between calls.
        assert tailer.read_new_lines() == []
        assert tailer.read_new_lines() == []

    def test_truncation_detected_returns_fresh_lines(self, tmp_path: Path) -> None:
        p = tmp_path / "log.txt"
        p.write_text("old1\nold2\nold3\n", encoding="utf-8")
        tailer = LogTailer(p)
        assert tailer.read_new_lines() == ["old1", "old2", "old3"]

        # Truncate to empty, then write a much shorter new content. The
        # new size (10 bytes) is smaller than the previously recorded
        # offset (15) -- tailer must detect rotation and return the
        # fresh content from byte 0.
        p.write_bytes(b"new1\nnew2\n")

        assert tailer.read_new_lines() == ["new1", "new2"]

    def test_file_missing_on_second_call_returns_empty_then_recovers(
        self, tmp_path: Path
    ) -> None:
        p = tmp_path / "log.txt"
        p.write_text("a\nb\n", encoding="utf-8")
        tailer = LogTailer(p)
        assert tailer.read_new_lines() == ["a", "b"]

        p.unlink()
        # Must not raise; just yield nothing.
        assert tailer.read_new_lines() == []

        # File reappears -- next call reads from the start of the new
        # file (offset was reset to 0 by the missing-file branch).
        p.write_text("x\ny\n", encoding="utf-8")
        assert tailer.read_new_lines() == ["x", "y"]

    def test_partial_line_is_deferred(self, tmp_path: Path) -> None:
        p = tmp_path / "log.txt"
        p.write_text("line1\nline2\n", encoding="utf-8")
        tailer = LogTailer(p)
        assert tailer.read_new_lines() == ["line1", "line2"]

        # Append a partial chunk with no terminating newline.
        with open(p, "ab") as fh:
            fh.write(b"partial")
        # The tailer should defer -- nothing complete yet.
        assert tailer.read_new_lines() == []

        # Now complete the line.
        with open(p, "ab") as fh:
            fh.write(b"\n")
        assert tailer.read_new_lines() == ["partial"]

    def test_unicode_replacement_on_invalid_bytes(self, tmp_path: Path) -> None:
        p = tmp_path / "log.txt"
        # \xff\xfe is not valid UTF-8. errors="replace" should turn the
        # offending bytes into U+FFFD without crashing.
        p.write_bytes(b"good\n\xff\xfe bad\nthird\n")

        tailer = LogTailer(p)
        result = tailer.read_new_lines()

        assert result[0] == "good"
        assert "\ufffd" in result[1]
        assert "bad" in result[1]
        assert result[2] == "third"

    def test_backfill_respects_partial_trailing_line(self, tmp_path: Path) -> None:
        # File initially ends without a terminating newline. The
        # backfill must NOT emit the partial trailing chunk and must
        # leave the offset positioned so the next call picks it up
        # once it's completed.
        p = tmp_path / "log.txt"
        p.write_bytes(b"complete1\ncomplete2\npart")
        tailer = LogTailer(p)
        assert tailer.read_new_lines() == ["complete1", "complete2"]

        # Nothing new yet -- still partial.
        assert tailer.read_new_lines() == []

        with open(p, "ab") as fh:
            fh.write(b"ial\n")
        assert tailer.read_new_lines() == ["partial"]

    def test_backfill_smaller_than_window_returns_everything(
        self, tmp_path: Path
    ) -> None:
        p = tmp_path / "log.txt"
        p.write_text("only1\nonly2\nonly3\n", encoding="utf-8")
        tailer = LogTailer(p, backfill_lines=1000)
        assert tailer.read_new_lines() == ["only1", "only2", "only3"]

    def test_backfill_across_chunk_boundary(self, tmp_path: Path) -> None:
        # Force the backward walk to span multiple 8 KiB chunks so the
        # "drop the partial first segment" branch is exercised.
        p = tmp_path / "log.txt"
        # Each line is ~50 bytes; 5000 lines -> ~250 KiB, well past
        # several chunks.
        lines = [f"chunkline-{i:05d}-padding-padding-padding" for i in range(5000)]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")

        tailer = LogTailer(p, backfill_lines=100)
        result = tailer.read_new_lines()

        assert len(result) == 100
        assert result[0] == lines[-100]
        assert result[-1] == lines[-1]

    def test_offset_advances_only_past_complete_lines(self, tmp_path: Path) -> None:
        # Append some complete lines plus a partial; the partial bytes
        # must be re-read on the next call once the newline arrives.
        p = tmp_path / "log.txt"
        p.write_text("seed\n", encoding="utf-8")
        tailer = LogTailer(p)
        assert tailer.read_new_lines() == ["seed"]

        with open(p, "ab") as fh:
            fh.write(b"alpha\nbeta\nincomp")
        assert tailer.read_new_lines() == ["alpha", "beta"]

        with open(p, "ab") as fh:
            fh.write(b"lete\nclosing\n")
        assert tailer.read_new_lines() == ["incomplete", "closing"]

    def test_crlf_line_endings_are_normalized(self, tmp_path: Path) -> None:
        # Teams' Windows log files use \r\n. The tailer should trim the
        # trailing \r from each emitted line so callers see clean text.
        p = tmp_path / "log.txt"
        p.write_bytes(b"alpha\r\nbeta\r\ngamma\r\n")
        tailer = LogTailer(p)
        assert tailer.read_new_lines() == ["alpha", "beta", "gamma"]

        with open(p, "ab") as fh:
            fh.write(b"delta\r\n")
        assert tailer.read_new_lines() == ["delta"]
