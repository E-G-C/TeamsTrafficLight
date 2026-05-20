"""Teams log path resolver, polled tailer, and pattern matchers.

Implements the path-resolution, tailer, and pattern-matching portions of
``specs/001-teams-traffic-light/plan.md`` section 4.1. The state engine
that consumes :class:`LogScanResult` lives in a later task.

Public surface
==============

* :data:`CLASSIC_LOG_RELATIVE` -- ``Microsoft/Teams/logs.txt`` relative
  to ``%AppData%``. Exported as a :class:`pathlib.PurePath` so callers and
  tests can join it onto an arbitrary root.
* :data:`NEW_TEAMS_LOGS_RELATIVE` --
  ``Packages/MSTeams_8wekyb3d8bbwe/LocalCache/Microsoft/MSTeams/Logs``
  relative to ``%LocalAppData%``.
* :func:`resolve_log_path` -- return the most-recently-modified valid
  Teams log across classic ``logs.txt`` and New Teams ``MSTeams_*.log``
  candidates. Returns ``None`` if neither exists.
* :class:`LogTailer` -- polled tailer that yields newly-appended lines on
  every call, with one-shot backfill of the most recent lines on the
  first call and rotation/truncation detection on subsequent calls.
* :data:`CANONICAL_PRESENCE_TOKENS` -- the 10 Teams presence tokens that
  the matchers recognize.
* :class:`LogScanResult` -- frozen dataclass returned by
  :func:`scan_lines`. Carries the latest presence (if any), the latest
  in-call boolean (if any), and the number of incoming-ring events seen
  in the batch.
* :func:`scan_lines` -- pure matcher that walks a batch of tailer output
  and applies the "most recent match wins" rule for both presence and
  in-call state.

Design notes
============

Environment lookup
------------------

:func:`resolve_log_path` takes an explicit ``env`` mapping so tests can
inject a fake environment without monkeypatching ``os.environ``. When
``env`` is ``None`` the real :data:`os.environ` is used. Missing
``APPDATA``/``LOCALAPPDATA`` entries are tolerated -- the function falls
through to the next candidate rather than raising.

Backfill strategy
-----------------

The tailer reads the file backward in 8 KiB chunks and stops as soon as
it has accumulated ``backfill_lines + 1`` newlines (the extra one lets
us drop a possibly-partial first line at the chunk boundary). For files
smaller than the backfill window the whole file is read. This keeps
memory bounded even when Teams' ``logs.txt`` grows to many megabytes
between restarts.

Partial-line handling
---------------------

A "line" is defined as a span ending in a newline byte. Data after the
last ``\\n`` is treated as a partial write in progress and is **deferred**
until a future call sees the newline. This avoids emitting half-lines
when polling races a Teams log write. The same rule is applied during
backfill so behaviour is consistent across the first and subsequent
calls.

Encoding
--------

Files are read in binary mode and decoded as UTF-8 with
``errors="replace"``. Teams log lines are normally ASCII, but the
replacement strategy means a stray non-UTF-8 byte will surface as
``\\ufffd`` instead of crashing the poll loop.

Line endings
------------

Teams' Windows log files use ``\\r\\n`` line terminators. The tailer
splits on ``\\n`` (so offset bookkeeping stays simple) and then trims a
trailing ``\\r`` from each emitted line. Consumers therefore see clean
logical lines regardless of whether the underlying log uses LF or
CRLF.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Iterable, Literal, Mapping, Optional

__all__ = [
    "CLASSIC_LOG_RELATIVE",
    "NEW_TEAMS_LOGS_RELATIVE",
    "resolve_log_path",
    "LogTailer",
    "CANONICAL_PRESENCE_TOKENS",
    "LogScanResult",
    "scan_lines",
]


# ---------------------------------------------------------------------------
# Relative path constants (plan.md section 4.1)
# ---------------------------------------------------------------------------

#: Classic-Teams log file location, relative to ``%AppData%``.
CLASSIC_LOG_RELATIVE: PurePath = PurePath("Microsoft/Teams/logs.txt")

#: New-Teams (MSIX) logs directory, relative to ``%LocalAppData%``.
NEW_TEAMS_LOGS_RELATIVE: PurePath = PurePath(
    "Packages/MSTeams_8wekyb3d8bbwe/LocalCache/Microsoft/MSTeams/Logs"
)


# ---------------------------------------------------------------------------
# Path resolution
# ---------------------------------------------------------------------------


def resolve_log_path(env: Optional[Mapping[str, str]] = None) -> Optional[Path]:
    """Return the current Teams log file, or ``None``.

    The resolver considers both known Teams log surfaces and chooses the
    most-recently-modified valid candidate:

    * ``%AppData%/Microsoft/Teams/logs.txt`` (classic Teams).
    * ``MSTeams_*.log`` files under the New Teams MSIX logs directory.

    Choosing by ``st_mtime`` avoids binding the runtime to a stale classic
    ``logs.txt`` when New Teams is actively writing a newer MSIX log. The
    New Teams glob is intentionally constrained to ``MSTeams_*.log`` so a
    generic helper/debug ``*.log`` in the same directory cannot win.
    """
    if env is None:
        env = os.environ

    candidates: list[Path] = []

    appdata = env.get("APPDATA")
    if appdata:
        classic = Path(appdata) / CLASSIC_LOG_RELATIVE
        if classic.is_file():
            candidates.append(classic)

    localappdata = env.get("LOCALAPPDATA")
    if localappdata:
        logs_dir = Path(localappdata) / NEW_TEAMS_LOGS_RELATIVE
        if logs_dir.is_dir():
            candidates.extend(p for p in logs_dir.glob("MSTeams_*.log") if p.is_file())

    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def _strip_cr(line: str) -> str:
    """Trim a trailing carriage return from ``line``.

    Teams' Windows log files use ``\\r\\n`` terminators. Splitting on
    ``\\n`` leaves a ``\\r`` at the end of each line; this helper trims
    it so consumers see clean logical lines. A line that does not end
    in ``\\r`` is returned unchanged.
    """
    if line.endswith("\r"):
        return line[:-1]
    return line


# ---------------------------------------------------------------------------
# Polled tailer
# ---------------------------------------------------------------------------


class LogTailer:
    """Polled tail of a Teams log file.

    The first call to :meth:`read_new_lines` performs a one-shot backfill
    of up to ``backfill_lines`` recent complete lines. Every subsequent
    call returns only lines appended since the previous call, with
    rotation/truncation detection (a current size smaller than the last
    recorded offset resets the offset to zero).

    The constructor performs no I/O; the file is opened lazily on each
    call so a transiently-missing log does not raise.
    """

    #: Read this many bytes at a time when walking backward through the
    #: file for the backfill. Big enough to keep the syscall count
    #: trivial, small enough that the memory footprint stays bounded.
    _CHUNK_SIZE: int = 8192

    def __init__(self, path: Path, backfill_lines: int = 1000) -> None:
        if backfill_lines < 0:
            raise ValueError("backfill_lines must be >= 0")
        self._path: Path = Path(path)
        self._backfill_lines: int = backfill_lines
        # ``None`` means "no call has happened yet -> do a backfill on
        # the next call". After any successful call (or a missing-file
        # event) this becomes an ``int`` byte offset.
        self._offset: Optional[int] = None

    # -- public ----------------------------------------------------------

    @property
    def path(self) -> Path:
        """The file path this tailer is bound to."""
        return self._path

    def read_new_lines(self) -> list[str]:
        """Return newly available complete lines.

        Behaviour
        ---------
        * First call: backfill up to ``backfill_lines`` of the most
          recent complete lines (lines terminated by ``\\n``). Any
          trailing partial line is deferred until a future call.
        * Subsequent calls: seek to the last recorded offset and read
          to end-of-file. If the file is shorter than that offset the
          tailer treats it as a rotation, resets the offset to zero,
          and reads the whole file from the start.
        * If the file is missing, return ``[]`` and reset the offset
          to zero so a future recreation is picked up cleanly.

        Returns
        -------
        list[str]
            Complete lines with the trailing newline stripped. Empty
            list if nothing new is available.
        """
        if self._offset is None:
            return self._backfill()
        return self._incremental()

    # -- internals -------------------------------------------------------

    def _backfill(self) -> list[str]:
        """Read the last ``backfill_lines`` complete lines.

        Walks the file backward in :data:`_CHUNK_SIZE` increments until
        we have at least ``backfill_lines + 1`` newlines (the extra one
        lets us safely discard the first, possibly-partial, segment at
        the chunk boundary).
        """
        try:
            with open(self._path, "rb") as fh:
                file_size = os.fstat(fh.fileno()).st_size
                if file_size == 0:
                    self._offset = 0
                    return []

                # Need backfill_lines + 1 newlines in the buffer to be
                # sure the first split segment is not a partial line.
                # If we run out of file (pos == 0) we have the entire
                # file in-buffer and the "first segment" is real.
                target_newlines = self._backfill_lines + 1
                pos = file_size
                buffer = b""
                while pos > 0:
                    read_size = min(self._CHUNK_SIZE, pos)
                    pos -= read_size
                    fh.seek(pos)
                    buffer = fh.read(read_size) + buffer
                    if buffer.count(b"\n") >= target_newlines:
                        break
        except FileNotFoundError:
            # Leave offset at ``None`` so a re-created file triggers a
            # fresh backfill rather than a from-zero incremental read.
            return []

        last_nl = buffer.rfind(b"\n")
        if last_nl < 0:
            # No complete line yet -- defer everything. Record offset 0
            # so subsequent calls do incremental reads against the file.
            self._offset = 0
            return []

        trailing_len = len(buffer) - (last_nl + 1)
        self._offset = file_size - trailing_len

        complete = buffer[:last_nl]
        if not complete:
            return []
        text = complete.decode("utf-8", errors="replace")
        lines = [_strip_cr(line) for line in text.split("\n")]
        # ``lines`` may include a partial first segment when ``pos > 0``
        # at exit (we read fewer than the whole file). Slicing to the
        # last ``backfill_lines`` discards it whenever we hit the target
        # newline count -- and is a no-op for small files.
        if self._backfill_lines == 0:
            return []
        return lines[-self._backfill_lines :]

    def _incremental(self) -> list[str]:
        """Read newly-appended bytes since the last offset."""
        try:
            with open(self._path, "rb") as fh:
                file_size = os.fstat(fh.fileno()).st_size
                if self._offset is not None and file_size < self._offset:
                    # Rotation / truncation detected: start fresh.
                    self._offset = 0
                fh.seek(self._offset or 0)
                data = fh.read()
        except FileNotFoundError:
            # Reset so a future re-created file is picked up cleanly,
            # starting from the beginning of that new file.
            self._offset = 0
            return []

        if not data:
            return []

        last_nl = data.rfind(b"\n")
        if last_nl < 0:
            # Partial write only -- defer until a newline arrives.
            return []

        # Advance offset past the final newline so the partial trailing
        # bytes (if any) are re-read on the next poll.
        assert self._offset is not None  # for type-checkers
        self._offset += last_nl + 1

        complete = data[:last_nl]
        if not complete:
            return []
        text = complete.decode("utf-8", errors="replace")
        return [_strip_cr(line) for line in text.split("\n")]


# ---------------------------------------------------------------------------
# Pattern matchers (plan.md section 4.1, "Presence patterns" + "Activity
# patterns")
# ---------------------------------------------------------------------------

#: The 10 Teams presence tokens recognized by the matchers. Order is the
#: spec's listed order; tests rely on the tuple being iterable but not on
#: its ordering. Anything outside this tuple is intentionally rejected --
#: a log line such as ``Setting the taskbar overlay icon - Hibernating``
#: produces no presence event.
CANONICAL_PRESENCE_TOKENS: tuple[str, ...] = (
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
)


# Capturing-group alternation of the canonical tokens. Built from the
# tuple above so the two never drift. ``\b`` is appended at each usage
# site to anchor the right edge of the token.
_TOKEN_GROUP: str = "(" + "|".join(CANONICAL_PRESENCE_TOKENS) + ")"


#: ``Setting the taskbar overlay icon - <Status>`` -- the overlay-icon
#: log line. ``\b`` after the token rejects ``BusyXYZ`` etc.
_PRESENCE_OVERLAY_RE: re.Pattern[str] = re.compile(
    r"Setting the taskbar overlay icon - " + _TOKEN_GROUP + r"\b"
)

#: ``StatusIndicatorStateService: Added <Status>`` -- the "Added"
#: variant. A negative lookahead for ``NewActivity`` keeps this regex
#: from competing with :data:`_PRESENCE_NEWACTIVITY_RE` on the
#: ``Added NewActivity (current state: <Status> -> NewActivity`` line.
#: Strictly speaking the alternation alone already rejects that line
#: (``NewActivity`` is not a canonical token), but the explicit
#: lookahead documents the intent and is cheap insurance against future
#: token-set changes.
_PRESENCE_ADDED_RE: re.Pattern[str] = re.compile(
    r"StatusIndicatorStateService: Added (?!NewActivity\b)"
    + _TOKEN_GROUP
    + r"\b"
)

#: ``StatusIndicatorStateService: Added NewActivity (current state:
#: <Status> -> NewActivity`` -- the "NewActivity" variant. The captured
#: group is the *previous* status (``<Status>``), not the literal
#: ``NewActivity``.
_PRESENCE_NEWACTIVITY_RE: re.Pattern[str] = re.compile(
    r"StatusIndicatorStateService: Added NewActivity "
    r"\(current state: " + _TOKEN_GROUP + r" -> NewActivity"
)

#: ``UserDataGlobalState ... { availability: <Status>, ... }`` -- New Teams
#: local-user state surface. The module name anchors the otherwise generic
#: ``availability`` key.
_PRESENCE_USERDATA_RE: re.Pattern[str] = re.compile(
    r"UserDataGlobalState.*?(?:^|[{,\s])availability\s*:\s*"
    + _TOKEN_GROUP
    + r"\b"
)

#: ``TaskbarModule`` / ``TaskbarBadgeServiceLegacy`` /
#: ``SetTaskbarIconOverlay`` lines that carry ``status <Status>``. The
#: taskbar/overlay module names keep this from matching unrelated status text.
_PRESENCE_TASKBAR_STATUS_RE: re.Pattern[str] = re.compile(
    r"(?:TaskbarModule|TaskbarBadgeServiceLegacy|SetTaskbarIconOverlay)"
    r".*?\bstatus\s*:?[\s=]+"
    + _TOKEN_GROUP
    + r"\b"
)

#: ``UserPresenceAction: {cloud_context: ..., availability: <Status>}`` --
#: supported only when the line also includes Teams cloud context. The
#: lowercase ``availability`` key intentionally does not capture the older
#: ``previousAvailability`` field.
_PRESENCE_USER_ACTION_RE: re.Pattern[str] = re.compile(
    r"UserPresenceAction:\s*\{(?=[^}]*\bcloud_context\b)[^}]*"
    r"(?:^|[{,\s])availability\s*:\s*"
    + _TOKEN_GROUP
    + r"\b"
)

# Order matters for short-circuit matching in :func:`scan_lines`: try
# the cheaper / more-distinctive shapes first. Overlay is by far the
# most common in practice, so it comes first; NewActivity is checked
# before the bare Added regex purely for readability.
_PRESENCE_PATTERNS: tuple[re.Pattern[str], ...] = (
    _PRESENCE_OVERLAY_RE,
    _PRESENCE_NEWACTIVITY_RE,
    _PRESENCE_ADDED_RE,
    _PRESENCE_USERDATA_RE,
    _PRESENCE_TASKBAR_STATUS_RE,
    _PRESENCE_USER_ACTION_RE,
)


#: Substrings that mark the user as in a call. Any one of these in a
#: log line is enough.
_IN_CALL_SUBSTRINGS: tuple[str, ...] = (
    "Pausing daemon App updates",
    "SfB:TeamsActiveCall",
    "name: desktop_call_state_change_send, isOngoing: true",
)

#: Substrings that mark the user as no longer in a call. Any one of
#: these in a log line is enough.
_NOT_IN_CALL_SUBSTRINGS: tuple[str, ...] = (
    "Resuming daemon App updates",
    "SfB:TeamsNoCall",
    "name: desktop_call_state_change_send, isOngoing: false",
)

# New Teams (MSIX) call lifecycle events use different modules/tokens than
# classic Teams. Keep these regexes context-constrained to observed call
# lifecycle surfaces rather than matching generic lines that merely contain
# the word "call".
_CALL_TRUE_FIELD: str = (
    r'["\']?(?:isInCall|inCall|isOngoing|active)["\']?\s*[:=]\s*true\b'
)
_CALL_FALSE_FIELD: str = (
    r'["\']?(?:isInCall|inCall|isOngoing|active)["\']?\s*[:=]\s*false\b'
)

_NEW_TEAMS_IN_CALL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bNotifyCallActive\b"),
    re.compile(r"\bTeamsCallTracker\b.*" + _CALL_TRUE_FIELD),
    re.compile(r"\bCallInfo\b.*" + _CALL_TRUE_FIELD),
)

_NEW_TEAMS_NOT_IN_CALL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bNotifyCallEnded\b"),
    re.compile(r"\bcalling_call_disconnected\b"),
    re.compile(r"\bTeamsCallTracker\b.*" + _CALL_FALSE_FIELD),
    re.compile(r"\bCallInfo\b.*" + _CALL_FALSE_FIELD),
)

#: Substring that marks an incoming ring. Per plan.md section 4.1 this
#: is observed-only -- it does NOT toggle in-call state.
_INCOMING_RING_SUBSTRING: str = "Attempting to play audio for notification type 1"


# ``Literal`` here keeps the classifier's three-way return type
# self-documenting and lets the caller exhaustively branch on it.
_ActivityKind = Literal["in_call", "not_in_call", "ring"]


def _classify_activity(line: str) -> Optional[_ActivityKind]:
    """Classify ``line`` as in-call, not-in-call, ring, or ``None``.

    Classic buckets use simple substring containment; New Teams
    buckets use context-constrained regexes. End-call markers are
    checked before start-call markers so a lifecycle line that mentions
    both historical and current events resolves to the terminal state.

    Returns ``None`` when no bucket matches; the caller should ignore
    such lines for activity purposes.
    """
    if any(needle in line for needle in _NOT_IN_CALL_SUBSTRINGS) or any(
        pattern.search(line) for pattern in _NEW_TEAMS_NOT_IN_CALL_PATTERNS
    ):
        return "not_in_call"
    if any(needle in line for needle in _IN_CALL_SUBSTRINGS) or any(
        pattern.search(line) for pattern in _NEW_TEAMS_IN_CALL_PATTERNS
    ):
        return "in_call"
    if _INCOMING_RING_SUBSTRING in line:
        return "ring"
    return None


@dataclass(frozen=True)
class LogScanResult:
    """Result of :func:`scan_lines`.

    Attributes
    ----------
    latest_presence:
        The canonical presence token from the most recent presence
        match in the scanned batch, or ``None`` if no presence event
        was seen. The state engine treats ``None`` as "no change" and
        retains its previous presence value.
    latest_in_call:
        ``True`` if the most recent in-call/not-in-call event was an
        in-call event, ``False`` if it was a not-in-call event, or
        ``None`` if no in-call event was seen in the batch. Incoming
        ring events do NOT contribute to this field.
    incoming_ring_count:
        Number of incoming-ring events seen in the batch. Logged-only;
        the state engine does not use this field to change in-call
        state.
    """

    latest_presence: Optional[str]
    latest_in_call: Optional[bool]
    incoming_ring_count: int


def scan_lines(lines: Iterable[str]) -> LogScanResult:
    """Scan a batch of tailer lines and apply the recency rule.

    Per plan.md section 4.1, for both presence and in-call state the
    **most recent** match in the input wins. ``lines`` is walked in
    order; each line is tested against the three presence regexes
    first (short-circuit on the first hit) and only against the
    activity classifier if no presence regex matched. Lines that match
    neither are ignored.

    The function is pure: no I/O, no global state, no exceptions for
    normal inputs. It is safe to call on an empty iterable -- the
    result is :class:`LogScanResult` ``(None, None, 0)``.

    Parameters
    ----------
    lines:
        Iterable of already-decoded, already-CR-stripped log lines, as
        produced by :meth:`LogTailer.read_new_lines`.

    Returns
    -------
    LogScanResult
        Frozen result carrying the latest presence (if any), the
        latest in-call boolean (if any), and the count of ring events.
    """
    latest_presence: Optional[str] = None
    latest_in_call: Optional[bool] = None
    incoming_ring_count: int = 0

    for line in lines:
        # Presence regexes first: short-circuit on the first hit so a
        # line that happens to also contain an activity substring is
        # not double-counted.
        matched_presence: Optional[str] = None
        for pattern in _PRESENCE_PATTERNS:
            m = pattern.search(line)
            if m is not None:
                matched_presence = m.group(1)
                break
        if matched_presence is not None:
            latest_presence = matched_presence
            continue

        kind = _classify_activity(line)
        if kind == "in_call":
            latest_in_call = True
        elif kind == "not_in_call":
            latest_in_call = False
        elif kind == "ring":
            incoming_ring_count += 1
        # else: line matched nothing -- ignore it.

    return LogScanResult(
        latest_presence=latest_presence,
        latest_in_call=latest_in_call,
        incoming_ring_count=incoming_ring_count,
    )
