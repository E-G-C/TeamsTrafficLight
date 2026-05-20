"""Tests for :mod:`teamtrafficlight.detectors.camera_consent`.

Covers (per Beads task ``teamTrafficLight-beb`` / T008):

* :func:`get_teams_username` happy path, ``os.getlogin`` failure
  fallback to ``%USERNAME%``, and the "both sources fail" default.
* :func:`build_consent_subkey` exact encoding, including usernames
  with spaces and non-ASCII characters.
* :func:`is_camera_in_use_by_teams` for the three documented cases
  (``LastUsedTimeStop == 0``, non-zero, subkey missing) plus the
  defensive error paths (missing value name, ``PermissionError``,
  generic ``OSError``) and the exact subkey string handed to
  ``winreg.OpenKey``.
* One-shot DEBUG log semantics for the "subkey absent" path.
* ``winreg`` unavailable at runtime raises a clear
  :class:`RuntimeError`.

All tests stub the module's ``winreg`` reference via
``monkeypatch.setattr`` so they never touch the real Windows
registry and therefore run on any OS.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from teamtrafficlight.detectors import camera_consent
from teamtrafficlight.detectors.camera_consent import (
    CONSENT_STORE_ROOT_SUBKEY,
    TEAMS_EXE_PATH_TEMPLATE,
    build_consent_subkey,
    get_teams_username,
    is_camera_in_use_by_teams,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_FAKE_HKCU: int = 0x80000001  # nominal HKEY_CURRENT_USER sentinel
_FAKE_REG_QWORD: int = 11
_PACKAGED_CONSENT_ROOT_SUBKEY: str = (
    r"SOFTWARE\Microsoft\Windows\CurrentVersion"
    r"\CapabilityAccessManager\ConsentStore\webcam"
)
_PACKAGED_NEW_TEAMS_SUBKEY: str = (
    _PACKAGED_CONSENT_ROOT_SUBKEY + r"\MSTeams_8wekyb3d8bbwe"
)


class _FakeKey:
    """Stand-in for the handle returned by ``winreg.OpenKey``."""

    def __init__(self) -> None:
        self.closed = False


def _make_fake_winreg(
    *,
    open_result: Any = None,
    open_exc: BaseException | None = None,
    query_result: Any = None,
    query_exc: BaseException | None = None,
    capture_open: list[tuple[Any, str]] | None = None,
    capture_query: list[tuple[Any, str]] | None = None,
) -> SimpleNamespace:
    """Build a stand-in ``winreg`` module for monkeypatching.

    Provides ``HKEY_CURRENT_USER``, ``REG_QWORD``, ``OpenKey``,
    ``QueryValueEx``, and ``CloseKey``. Any combination of
    return-value and raise behavior can be configured per call.
    Optional capture lists record positional arguments for later
    assertion.
    """

    def open_key(root: Any, subkey: str) -> Any:
        if capture_open is not None:
            capture_open.append((root, subkey))
        if open_exc is not None:
            raise open_exc
        return open_result if open_result is not None else _FakeKey()

    def query_value_ex(key: Any, name: str) -> Any:
        if capture_query is not None:
            capture_query.append((key, name))
        if query_exc is not None:
            raise query_exc
        return query_result

    def close_key(key: Any) -> None:
        if isinstance(key, _FakeKey):
            key.closed = True

    return SimpleNamespace(
        HKEY_CURRENT_USER=_FAKE_HKCU,
        REG_QWORD=_FAKE_REG_QWORD,
        OpenKey=open_key,
        QueryValueEx=query_value_ex,
        CloseKey=close_key,
    )


def _make_keyed_fake_winreg(
    records: dict[str, int | BaseException],
    *,
    capture_open: list[tuple[Any, str]] | None = None,
) -> SimpleNamespace:
    """Build a winreg fake keyed by ConsentStore subkey path."""

    class Key(_FakeKey):
        def __init__(self, subkey: str) -> None:
            super().__init__()
            self.subkey = subkey

    def open_key(root: Any, subkey: str) -> Key:
        if capture_open is not None:
            capture_open.append((root, subkey))
        if subkey not in records:
            raise FileNotFoundError(2, "no such key")
        return Key(subkey)

    def query_value_ex(key: Any, name: str) -> Any:
        value = records[key.subkey]
        if isinstance(value, BaseException):
            raise value
        return value, _FAKE_REG_QWORD

    def close_key(key: Any) -> None:
        if isinstance(key, _FakeKey):
            key.closed = True

    return SimpleNamespace(
        HKEY_CURRENT_USER=_FAKE_HKCU,
        REG_QWORD=_FAKE_REG_QWORD,
        OpenKey=open_key,
        QueryValueEx=query_value_ex,
        CloseKey=close_key,
    )


@pytest.fixture(autouse=True)
def _reset_one_shot_flag() -> None:
    """Ensure each test starts with the one-shot DEBUG flag cleared."""
    camera_consent._missing_subkey_logged = False


# ---------------------------------------------------------------------------
# Public-surface sanity
# ---------------------------------------------------------------------------


class TestModuleSurface:
    def test_root_subkey_is_the_documented_consentstore_path(self) -> None:
        assert CONSENT_STORE_ROOT_SUBKEY == (
            r"SOFTWARE\Microsoft\Windows\CurrentVersion"
            r"\CapabilityAccessManager\ConsentStore\webcam\NonPackaged"
        )

    def test_path_template_targets_classic_teams_under_appdata_local(
        self,
    ) -> None:
        # Must contain a {username} placeholder and target the classic
        # Teams.exe under %LocalAppData%\Microsoft\Teams\current.
        assert "{username}" in TEAMS_EXE_PATH_TEMPLATE
        formatted = TEAMS_EXE_PATH_TEMPLATE.format(username="probe")
        assert formatted.endswith(
            r"AppData\Local\Microsoft\Teams\current\Teams.exe"
        )


# ---------------------------------------------------------------------------
# get_teams_username
# ---------------------------------------------------------------------------


class TestGetTeamsUsername:
    def test_returns_os_getlogin_when_it_succeeds(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(camera_consent.os, "getlogin", lambda: "alice")
        # Also set %USERNAME% to a different value to prove preference.
        monkeypatch.setenv("USERNAME", "bob")
        assert get_teams_username() == "alice"

    def test_falls_back_to_username_env_var_when_os_getlogin_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def boom() -> str:
            raise OSError("no controlling terminal")

        monkeypatch.setattr(camera_consent.os, "getlogin", boom)
        monkeypatch.setenv("USERNAME", "bob")
        assert get_teams_username() == "bob"

    def test_returns_literal_unknown_when_both_sources_fail(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def boom() -> str:
            raise OSError("no controlling terminal")

        monkeypatch.setattr(camera_consent.os, "getlogin", boom)
        monkeypatch.delenv("USERNAME", raising=False)
        # Documented contract: never raise; return the literal
        # "unknown" so a downstream miss is the worst that happens.
        assert get_teams_username() == "unknown"

    def test_empty_getlogin_falls_through_to_env(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Defensive: if os.getlogin somehow returns "", we still
        # want the env-var fallback to win rather than returning "".
        monkeypatch.setattr(camera_consent.os, "getlogin", lambda: "")
        monkeypatch.setenv("USERNAME", "carol")
        assert get_teams_username() == "carol"


# ---------------------------------------------------------------------------
# build_consent_subkey
# ---------------------------------------------------------------------------


class TestBuildConsentSubkey:
    def test_simple_username_encodes_to_documented_leaf(self) -> None:
        assert build_consent_subkey("alice") == (
            "C:#Users#alice#AppData#Local#Microsoft#Teams#current#Teams.exe"
        )

    def test_username_with_space_appears_verbatim(self) -> None:
        # Per plan: no escaping. Windows allows spaces in usernames,
        # and ConsentStore leaves them in place when encoding.
        assert build_consent_subkey("alice smith") == (
            "C:#Users#alice smith#AppData#Local#Microsoft#Teams"
            "#current#Teams.exe"
        )

    def test_non_ascii_username_appears_verbatim(self) -> None:
        # Defensive: real Windows usernames may contain non-ASCII
        # characters. The encoded subkey preserves them as-is.
        assert build_consent_subkey("\u00e1lice") == (
            "C:#Users#\u00e1lice#AppData#Local#Microsoft#Teams"
            "#current#Teams.exe"
        )

    def test_no_backslashes_remain_in_encoded_subkey(self) -> None:
        # The whole point of the encoding is replacing \\ with #.
        encoded = build_consent_subkey("probe")
        assert "\\" not in encoded
        # And exactly the 8 separators between the 9 path segments
        # show up as '#'.
        assert encoded.count("#") == 8


# ---------------------------------------------------------------------------
# is_camera_in_use_by_teams -- happy paths
# ---------------------------------------------------------------------------


class TestIsCameraInUseHappyPath:
    def test_last_used_time_stop_zero_means_camera_in_use(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake = _make_fake_winreg(query_result=(0, _FAKE_REG_QWORD))
        monkeypatch.setattr(camera_consent, "winreg", fake)
        monkeypatch.setattr(camera_consent, "get_teams_username", lambda: "u")
        assert is_camera_in_use_by_teams() is True

    def test_nonzero_filetime_means_camera_released(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Plausible-shaped FILETIME (100-ns ticks since 1601).
        fake = _make_fake_winreg(
            query_result=(133456789012345678, _FAKE_REG_QWORD)
        )
        monkeypatch.setattr(camera_consent, "winreg", fake)
        monkeypatch.setattr(camera_consent, "get_teams_username", lambda: "u")
        assert is_camera_in_use_by_teams() is False

    def test_opens_under_hkey_current_user_with_full_joined_subkey(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        captured_open: list[tuple[Any, str]] = []
        fake = _make_fake_winreg(
            query_result=(0, _FAKE_REG_QWORD),
            capture_open=captured_open,
        )
        monkeypatch.setattr(camera_consent, "winreg", fake)
        monkeypatch.setattr(
            camera_consent, "get_teams_username", lambda: "alice"
        )

        assert is_camera_in_use_by_teams() is True

        # Single OpenKey call: root + '\\' + encoded leaf.
        assert len(captured_open) == 1
        root, subkey = captured_open[0]
        assert root == _FAKE_HKCU
        expected_leaf = (
            "C:#Users#alice#AppData#Local#Microsoft#Teams#current#Teams.exe"
        )
        assert subkey == CONSENT_STORE_ROOT_SUBKEY + "\\" + expected_leaf

    def test_queries_the_last_used_time_stop_value_name(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        captured_query: list[tuple[Any, str]] = []
        fake = _make_fake_winreg(
            query_result=(0, _FAKE_REG_QWORD),
            capture_query=captured_query,
        )
        monkeypatch.setattr(camera_consent, "winreg", fake)
        monkeypatch.setattr(camera_consent, "get_teams_username", lambda: "u")

        assert is_camera_in_use_by_teams() is True
        assert len(captured_query) == 1
        _key, name = captured_query[0]
        assert name == "LastUsedTimeStop"

    def test_closes_the_opened_key_when_done(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake_key = _FakeKey()
        fake = _make_fake_winreg(
            open_result=fake_key,
            query_result=(0, _FAKE_REG_QWORD),
        )
        monkeypatch.setattr(camera_consent, "winreg", fake)
        monkeypatch.setattr(camera_consent, "get_teams_username", lambda: "u")

        assert is_camera_in_use_by_teams() is True
        assert fake_key.closed is True

    def test_packaged_new_teams_zero_means_camera_in_use(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        captured_open: list[tuple[Any, str]] = []
        fake = _make_keyed_fake_winreg(
            {_PACKAGED_NEW_TEAMS_SUBKEY: 0},
            capture_open=captured_open,
        )
        monkeypatch.setattr(camera_consent, "winreg", fake)
        monkeypatch.setattr(camera_consent, "get_teams_username", lambda: "u")

        assert is_camera_in_use_by_teams() is True
        assert (_FAKE_HKCU, _PACKAGED_NEW_TEAMS_SUBKEY) in captured_open

    def test_packaged_new_teams_nonzero_means_camera_released(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake = _make_keyed_fake_winreg(
            {_PACKAGED_NEW_TEAMS_SUBKEY: 133456789012345678},
        )
        monkeypatch.setattr(camera_consent, "winreg", fake)
        monkeypatch.setattr(camera_consent, "get_teams_username", lambda: "u")

        assert is_camera_in_use_by_teams() is False

    def test_missing_packaged_new_teams_record_returns_false(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake = _make_keyed_fake_winreg({})
        monkeypatch.setattr(camera_consent, "winreg", fake)
        monkeypatch.setattr(camera_consent, "get_teams_username", lambda: "u")

        assert is_camera_in_use_by_teams() is False

    def test_malformed_packaged_new_teams_record_returns_false(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake = _make_keyed_fake_winreg(
            {_PACKAGED_NEW_TEAMS_SUBKEY: FileNotFoundError(2, "no such value")},
        )
        monkeypatch.setattr(camera_consent, "winreg", fake)
        monkeypatch.setattr(camera_consent, "get_teams_username", lambda: "u")

        assert is_camera_in_use_by_teams() is False

    def test_other_packaged_apps_do_not_count_as_teams_camera_use(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        other_app = _PACKAGED_CONSENT_ROOT_SUBKEY + r"\SomeOtherApp_8wekyb3d8bbwe"
        fake = _make_keyed_fake_winreg({other_app: 0})
        monkeypatch.setattr(camera_consent, "winreg", fake)
        monkeypatch.setattr(camera_consent, "get_teams_username", lambda: "u")

        assert is_camera_in_use_by_teams() is False


# ---------------------------------------------------------------------------
# is_camera_in_use_by_teams -- missing subkey (one-shot DEBUG log)
# ---------------------------------------------------------------------------


class TestSubkeyMissingOneShotLog:
    def test_returns_false_when_subkey_is_missing(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake = _make_fake_winreg(open_exc=FileNotFoundError(2, "no such key"))
        monkeypatch.setattr(camera_consent, "winreg", fake)
        monkeypatch.setattr(camera_consent, "get_teams_username", lambda: "u")
        assert is_camera_in_use_by_teams() is False

    def test_debug_logged_only_on_first_missing_subkey_call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fake = _make_fake_winreg(open_exc=FileNotFoundError(2, "no such key"))
        monkeypatch.setattr(camera_consent, "winreg", fake)
        monkeypatch.setattr(camera_consent, "get_teams_username", lambda: "u")

        caplog.set_level(
            logging.DEBUG,
            logger="teamtrafficlight.detectors.camera_consent",
        )

        # First call: produces the one-shot DEBUG record.
        assert is_camera_in_use_by_teams() is False
        first_pass = [
            r
            for r in caplog.records
            if r.name == "teamtrafficlight.detectors.camera_consent"
            and r.levelno == logging.DEBUG
        ]
        assert len(first_pass) == 1
        assert "no ConsentStore record for Teams.exe yet" in first_pass[0].getMessage()

        # Second call: still False, but no additional DEBUG record.
        caplog.clear()
        assert is_camera_in_use_by_teams() is False
        second_pass = [
            r
            for r in caplog.records
            if r.name == "teamtrafficlight.detectors.camera_consent"
            and r.levelno == logging.DEBUG
        ]
        assert second_pass == []


# ---------------------------------------------------------------------------
# is_camera_in_use_by_teams -- other registry errors (WARNING + False)
# ---------------------------------------------------------------------------


class TestRegistryErrorPaths:
    def test_missing_value_name_returns_false_and_warns(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fake = _make_fake_winreg(
            query_exc=FileNotFoundError(2, "no such value"),
        )
        monkeypatch.setattr(camera_consent, "winreg", fake)
        monkeypatch.setattr(camera_consent, "get_teams_username", lambda: "u")

        with caplog.at_level(
            logging.WARNING,
            logger="teamtrafficlight.detectors.camera_consent",
        ):
            assert is_camera_in_use_by_teams() is False
        warnings = [
            r
            for r in caplog.records
            if r.name == "teamtrafficlight.detectors.camera_consent"
            and r.levelno == logging.WARNING
        ]
        assert warnings, "missing value name must emit a WARNING"
        joined = " ".join(r.getMessage() for r in warnings)
        assert "LastUsedTimeStop" in joined

    def test_permission_error_on_open_returns_false_and_warns(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fake = _make_fake_winreg(open_exc=PermissionError("access denied"))
        monkeypatch.setattr(camera_consent, "winreg", fake)
        monkeypatch.setattr(camera_consent, "get_teams_username", lambda: "u")

        with caplog.at_level(
            logging.WARNING,
            logger="teamtrafficlight.detectors.camera_consent",
        ):
            assert is_camera_in_use_by_teams() is False
        warnings = [
            r
            for r in caplog.records
            if r.name == "teamtrafficlight.detectors.camera_consent"
            and r.levelno == logging.WARNING
        ]
        assert warnings, "PermissionError must emit a WARNING"
        joined = " ".join(r.getMessage() for r in warnings)
        assert "access denied" in joined

    def test_generic_oserror_on_open_returns_false_and_warns(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fake = _make_fake_winreg(open_exc=OSError("registry hiccup"))
        monkeypatch.setattr(camera_consent, "winreg", fake)
        monkeypatch.setattr(camera_consent, "get_teams_username", lambda: "u")

        with caplog.at_level(
            logging.WARNING,
            logger="teamtrafficlight.detectors.camera_consent",
        ):
            assert is_camera_in_use_by_teams() is False
        warnings = [
            r
            for r in caplog.records
            if r.name == "teamtrafficlight.detectors.camera_consent"
            and r.levelno == logging.WARNING
        ]
        assert warnings, "generic OSError must emit a WARNING"
        joined = " ".join(r.getMessage() for r in warnings)
        assert "registry hiccup" in joined

    def test_generic_oserror_on_query_returns_false_and_warns(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fake = _make_fake_winreg(query_exc=OSError("query exploded"))
        monkeypatch.setattr(camera_consent, "winreg", fake)
        monkeypatch.setattr(camera_consent, "get_teams_username", lambda: "u")

        with caplog.at_level(
            logging.WARNING,
            logger="teamtrafficlight.detectors.camera_consent",
        ):
            assert is_camera_in_use_by_teams() is False
        warnings = [
            r
            for r in caplog.records
            if r.name == "teamtrafficlight.detectors.camera_consent"
            and r.levelno == logging.WARNING
        ]
        assert warnings, "OSError on QueryValueEx must emit a WARNING"
        joined = " ".join(r.getMessage() for r in warnings)
        assert "query exploded" in joined


# ---------------------------------------------------------------------------
# winreg unavailable
# ---------------------------------------------------------------------------


class TestWinregUnavailable:
    def test_raises_runtime_error_when_winreg_is_none(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(camera_consent, "winreg", None)
        with pytest.raises(RuntimeError, match="winreg"):
            is_camera_in_use_by_teams()
