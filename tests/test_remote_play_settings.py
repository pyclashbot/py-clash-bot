"""Offline tests for user-configurable remote play."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

import pyclashbot.bot.play_sources.config as play_source_config
import pyclashbot.interface.ui as ui_module
from pyclashbot.bot import fight, states
from pyclashbot.bot.jobs import make_job_dictionary
from pyclashbot.bot.play_sources import (
    HeuristicPlaySource,
    PlaySourceConfig,
    PlaySourceConfigError,
    RemotePlaySource,
    RemotePlaySourceAuthError,
    RemotePlaySourceError,
    RemotePlaySourceUnavailableError,
    create_play_source,
    validate_play_source_config,
    validate_remote_url,
)
from pyclashbot.interface.config import USER_CONFIG_KEYS
from pyclashbot.interface.enums import UIField
from pyclashbot.interface.ui import PyClashBotUI
from pyclashbot.utils import caching
from pyclashbot.utils.logger import (
    _THIRD_PARTY_LOGGERS,
    Logger,
    ProcessLogger,
    _attach_log_file_handler,
    _redact_log_text,
    _RedactionFilter,
)
from pyclashbot.utils.redaction import (
    REDACTED,
    endpoint_id,
    redact_secret,
    redact_urls,
    redaction_values_for_url,
)
from tests.play_sources.fakes import (
    Emulator,
    FakeClient,
    block_clashnet_import,
    decoded_error,
    frame,
)

if TYPE_CHECKING:
    import tkinter as tk
    from multiprocessing import Queue
    from multiprocessing.synchronize import Event

    import ttkbootstrap as ttk

REPO_ROOT = Path(__file__).resolve().parents[1]
REMOTE_URL = "wss://example.invalid/v1/cnp"
SECRET_URL = "wss://remote-user:remote-password@example.invalid:8443/v1/cnp?token=query-secret#fragment-secret"
ADVERSARIAL_URL = "wss://e:p@example.invalid:8443/v1/cnp?x=0"
ADVERSARIAL_KEY = "endpoint"
API_KEY = "test-api-key-not-real"
SENSITIVE_URL_PARTS = (
    SECRET_URL,
    "remote-user",
    "remote-password",
    "remote-user:remote-password@",
    "example.invalid",
    "Example.Invalid",
    "EXAMPLE.INVALID",
    "example.invalid:8443",
    "EXAMPLE.INVALID:8443",
    "query-secret",
    "fragment-secret",
)


class _FakeVar:
    def __init__(self, value: object = "") -> None:
        self._value = value

    def get(self) -> object:
        return self._value

    def set(self, value: object) -> None:
        self._value = value


class _OpenShutdown:
    def is_set(self) -> bool:
        return False


class _FakeLabel:
    def __init__(self) -> None:
        self.kwargs: dict[str, object] = {}

    def configure(self, **kwargs: object) -> None:
        self.kwargs.update(kwargs)


class _FailingCloseClient(FakeClient):
    def close(self) -> None:
        raise RuntimeError(f"close failed for {SECRET_URL} using {API_KEY}")


class _FailingLogger:
    def log(self, message: object) -> None:
        raise RuntimeError(f"logger failed for {SECRET_URL} using {API_KEY}")


@pytest.fixture(autouse=True)
def _typed_clashnet_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most settings tests assume the optional remote extra is installed.

    A plain ``uv sync`` environment does not ship it, so the availability check
    would reject every remote-enabled config before the assertion under test.
    Availability itself is covered by the dedicated tests in this module.
    """
    monkeypatch.setattr(play_source_config, "clashnet_typed_api_available", lambda: True, raising=False)


def _assert_no_sensitive_url_parts(text: str) -> None:
    assert "\x00" not in text
    for secret in (*SENSITIVE_URL_PARTS, API_KEY):
        assert secret not in text


def _assert_adversarial_clean(text: str, expected: str) -> None:
    assert expected in text
    assert "\x00" not in text
    for plaintext in ("e:p@", "example.invalid", "8443", "x=0", ADVERSARIAL_KEY):
        assert plaintext not in text


def _remote_values() -> dict[str, object]:
    return {
        UIField.REMOTE_PLAY_USER_TOGGLE.value: True,
        UIField.REMOTE_PLAY_URL.value: REMOTE_URL,
        UIField.REMOTE_PLAY_API_KEY.value: API_KEY,
        UIField.REMOTE_FALLBACK_USER_TOGGLE.value: False,
    }


def test_remote_fields_are_persisted_and_tab_is_wired() -> None:
    assert UIField.REMOTE_PLAY_USER_TOGGLE.value in USER_CONFIG_KEYS
    assert UIField.REMOTE_PLAY_URL.value in USER_CONFIG_KEYS
    assert UIField.REMOTE_PLAY_API_KEY.value in USER_CONFIG_KEYS
    assert UIField.REMOTE_FALLBACK_USER_TOGGLE.value in USER_CONFIG_KEYS
    assert hasattr(PyClashBotUI, "_create_remote_tab")
    assert UIField.REMOTE_PLAY_USER_TOGGLE in UIField


def test_remote_values_round_trip_through_ui_helpers() -> None:
    ui = PyClashBotUI.__new__(PyClashBotUI)
    ui.remote_play_var = cast("tk.BooleanVar", _FakeVar(False))
    ui.remote_url_var = cast("tk.StringVar", _FakeVar(""))
    ui.remote_api_key_var = cast("tk.StringVar", _FakeVar(""))
    ui.remote_fallback_var = cast("tk.BooleanVar", _FakeVar(False))

    assert ui._remote_values() == {
        UIField.REMOTE_PLAY_USER_TOGGLE.value: False,
        UIField.REMOTE_PLAY_URL.value: "",
        UIField.REMOTE_PLAY_API_KEY.value: "",
        UIField.REMOTE_FALLBACK_USER_TOGGLE.value: False,
    }

    ui._apply_remote_values(_remote_values())

    assert ui._remote_values() == {
        UIField.REMOTE_PLAY_USER_TOGGLE.value: True,
        UIField.REMOTE_PLAY_URL.value: REMOTE_URL,
        UIField.REMOTE_PLAY_API_KEY.value: API_KEY,
        UIField.REMOTE_FALLBACK_USER_TOGGLE.value: False,
    }


def test_remote_feedback_reports_random_card_plays_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ui_module, "clashnet_typed_api_available", lambda: True)
    ui = PyClashBotUI.__new__(PyClashBotUI)
    ui.remote_play_var = cast("tk.BooleanVar", _FakeVar(True))
    ui.remote_url_var = cast("tk.StringVar", _FakeVar(REMOTE_URL))
    ui.remote_api_key_var = cast("tk.StringVar", _FakeVar(""))
    ui.remote_endpoint_id_var = cast("tk.StringVar", _FakeVar(""))
    ui.jobs_vars = cast(
        "dict[UIField, ttk.BooleanVar]",
        {UIField.RANDOM_PLAYS_USER_TOGGLE: _FakeVar(True)},
    )
    label = _FakeLabel()
    ui.remote_feedback = cast("ttk.Label", label)

    ui._update_remote_feedback()

    text = str(label.kwargs["text"])
    assert "Random card plays" in text
    assert "configured" not in text
    assert label.kwargs["bootstyle"] == "danger"
    log_id = str(ui.remote_endpoint_id_var.get())
    assert log_id == endpoint_id(REMOTE_URL)
    assert "example.invalid" not in log_id
    assert "/v1/cnp" not in log_id


def test_remote_feedback_reports_missing_typed_clashnet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ui = PyClashBotUI.__new__(PyClashBotUI)
    ui.remote_play_var = cast("tk.BooleanVar", _FakeVar(True))
    ui.remote_url_var = cast("tk.StringVar", _FakeVar(REMOTE_URL))
    ui.remote_api_key_var = cast("tk.StringVar", _FakeVar(""))
    ui.remote_endpoint_id_var = cast("tk.StringVar", _FakeVar(""))
    ui.jobs_vars = cast("dict[UIField, ttk.BooleanVar]", {})
    ui._button_state = "idle"
    url_entry = _FakeLabel()
    api_key_entry = _FakeLabel()
    checkbox = _FakeLabel()
    feedback = _FakeLabel()
    ui.remote_url_entry = cast("ttk.Entry", url_entry)
    ui.remote_api_key_entry = cast("ttk.Entry", api_key_entry)
    ui.remote_play_checkbox = cast("ttk.Checkbutton", checkbox)
    ui.remote_feedback = cast("ttk.Label", feedback)
    monkeypatch.setattr(ui_module, "clashnet_typed_api_available", lambda: False)

    ui._sync_remote_controls()

    for widget in (url_entry, api_key_entry, checkbox):
        assert widget.kwargs["state"] == "disabled"
    text = str(feedback.kwargs["text"])
    assert "unavailable" in text
    assert "does not ship" in text
    # The saved toggle cannot stay on when the transport is missing.
    assert ui.remote_play_var.get() is False

    monkeypatch.setattr(ui_module, "clashnet_typed_api_available", lambda: True)
    ui.remote_play_var.set(True)

    ui._sync_remote_controls()

    for widget in (url_entry, api_key_entry, checkbox):
        assert widget.kwargs["state"] == "normal"
    configured = str(feedback.kwargs["text"])
    assert "unavailable" not in configured
    assert "configured" in configured


def test_ui_clears_and_disables_remote_toggle_when_typed_api_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ui = PyClashBotUI.__new__(PyClashBotUI)
    play_var = _FakeVar(True)
    ui.remote_play_var = cast("tk.BooleanVar", play_var)
    ui.remote_url_var = cast("tk.StringVar", _FakeVar(REMOTE_URL))
    ui.remote_api_key_var = cast("tk.StringVar", _FakeVar(""))
    ui.remote_endpoint_id_var = cast("tk.StringVar", _FakeVar(""))
    ui.remote_fallback_var = cast("tk.BooleanVar", _FakeVar(False))
    ui.jobs_vars = cast("dict[UIField, ttk.BooleanVar]", {})
    ui._button_state = "idle"
    ui.remote_url_entry = cast("ttk.Entry", _FakeLabel())
    ui.remote_api_key_entry = cast("ttk.Entry", _FakeLabel())
    checkbox = _FakeLabel()
    ui.remote_play_checkbox = cast("ttk.Checkbutton", checkbox)
    ui.remote_feedback = cast("ttk.Label", _FakeLabel())
    monkeypatch.setattr(ui_module, "clashnet_typed_api_available", lambda: False)

    ui._sync_remote_controls()

    assert play_var.get() is False
    assert checkbox.kwargs["state"] == "disabled"


def test_ui_remote_checkbox_stays_disabled_while_running(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = PyClashBotUI.__new__(PyClashBotUI)
    ui.remote_play_var = cast("tk.BooleanVar", _FakeVar(True))
    ui.remote_url_var = cast("tk.StringVar", _FakeVar(REMOTE_URL))
    ui.remote_api_key_var = cast("tk.StringVar", _FakeVar(""))
    ui.remote_endpoint_id_var = cast("tk.StringVar", _FakeVar(""))
    ui.remote_fallback_var = cast("tk.BooleanVar", _FakeVar(False))
    ui.jobs_vars = cast("dict[UIField, ttk.BooleanVar]", {})
    ui._button_state = "running"
    ui.remote_url_entry = cast("ttk.Entry", _FakeLabel())
    ui.remote_api_key_entry = cast("ttk.Entry", _FakeLabel())
    checkbox = _FakeLabel()
    ui.remote_play_checkbox = cast("ttk.Checkbutton", checkbox)
    ui.remote_feedback = cast("ttk.Label", _FakeLabel())
    monkeypatch.setattr(ui_module, "clashnet_typed_api_available", lambda: True)

    ui._sync_remote_controls()

    assert checkbox.kwargs["state"] == "disabled"


def test_remote_fallback_checkbox_follows_remote_toggle_and_availability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ui = PyClashBotUI.__new__(PyClashBotUI)
    play_var = _FakeVar(False)
    ui.remote_play_var = cast("tk.BooleanVar", play_var)
    ui.remote_url_var = cast("tk.StringVar", _FakeVar(REMOTE_URL))
    ui.remote_api_key_var = cast("tk.StringVar", _FakeVar(""))
    ui.remote_endpoint_id_var = cast("tk.StringVar", _FakeVar(""))
    ui.remote_fallback_var = cast("tk.BooleanVar", _FakeVar(False))
    ui.jobs_vars = cast("dict[UIField, ttk.BooleanVar]", {})
    ui._button_state = "idle"
    ui.remote_url_entry = cast("ttk.Entry", _FakeLabel())
    ui.remote_api_key_entry = cast("ttk.Entry", _FakeLabel())
    ui.remote_play_checkbox = cast("ttk.Checkbutton", _FakeLabel())
    fallback_checkbox = _FakeLabel()
    ui.remote_fallback_checkbox = cast("ttk.Checkbutton", fallback_checkbox)
    ui.remote_feedback = cast("ttk.Label", _FakeLabel())
    monkeypatch.setattr(ui_module, "clashnet_typed_api_available", lambda: True)

    ui._sync_remote_controls()
    assert fallback_checkbox.kwargs["state"] == "disabled"

    play_var.set(True)
    ui._sync_remote_controls()
    assert fallback_checkbox.kwargs["state"] == "normal"

    monkeypatch.setattr(ui_module, "clashnet_typed_api_available", lambda: False)
    ui._sync_remote_controls()
    assert fallback_checkbox.kwargs["state"] == "disabled"


def test_settings_file_is_private_before_and_after_save(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name != "posix":
        pytest.skip("POSIX file modes only")
    monkeypatch.setattr(caching, "top_level", str(tmp_path))
    path = tmp_path / "user_settings.json"
    cache = caching.FileCache("user_settings.json")

    cache.cache_data({UIField.REMOTE_PLAY_API_KEY.value: API_KEY})
    assert path.stat().st_mode & 0o777 == 0o600

    path.chmod(0o644)
    cache.cache_data({UIField.REMOTE_PLAY_URL.value: REMOTE_URL})

    assert path.stat().st_mode & 0o777 == 0o600
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved[UIField.REMOTE_PLAY_API_KEY.value] == API_KEY
    assert saved[UIField.REMOTE_PLAY_URL.value] == REMOTE_URL


def test_global_url_redaction_leaves_bare_hosts_but_endpoint_values_redact_them() -> None:
    text = "connect failed for example.invalid:8443 /v1/cnp token=query-secret"

    assert redact_urls(text) == text

    redacted = redaction_values_for_url(SECRET_URL).redact(text)
    for plaintext in ("example.invalid", "8443", "/v1/cnp", "query-secret"):
        assert plaintext not in redacted
    assert REDACTED in redacted


def test_remote_values_persist_and_map_into_worker_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(caching, "top_level", str(tmp_path))
    cache = caching.FileCache("user_settings.json")
    cache.cache_data(_remote_values())

    loaded = cache.load_data()
    jobs = make_job_dictionary(loaded)

    assert loaded[UIField.REMOTE_PLAY_USER_TOGGLE.value] is True
    assert jobs[UIField.REMOTE_PLAY_URL.value] == REMOTE_URL
    assert jobs[UIField.REMOTE_PLAY_API_KEY.value] == API_KEY
    if os.name == "posix":
        mode = (tmp_path / "user_settings.json").stat().st_mode & 0o777
        assert mode == 0o600


def test_disabled_remote_returns_heuristic() -> None:
    source = create_play_source(PlaySourceConfig())

    assert isinstance(source, HeuristicPlaySource)
    assert source.id == "heuristic"


def test_remote_fallback_setting_builds_heuristic_fallback() -> None:
    config = PlaySourceConfig(
        remote_enabled=True,
        remote_url=REMOTE_URL,
        remote_api_key=API_KEY,
        remote_fallback_enabled=True,
    )

    source = create_play_source(config)

    assert isinstance(source, RemotePlaySource)
    assert isinstance(source.fallback, HeuristicPlaySource)


def test_remote_fallback_defaults_to_disabled() -> None:
    config = PlaySourceConfig(remote_enabled=True, remote_url=REMOTE_URL, remote_api_key=API_KEY)

    source = create_play_source(config)

    assert isinstance(source, RemotePlaySource)
    assert source.fallback is None


def test_remote_fallback_setting_reads_job_dictionary() -> None:
    values = {**_remote_values(), UIField.REMOTE_FALLBACK_USER_TOGGLE.value: True}

    jobs = make_job_dictionary(values)

    assert jobs[UIField.REMOTE_FALLBACK_USER_TOGGLE.value] is True
    config = PlaySourceConfig.from_job_dictionary(jobs)
    assert config.remote_fallback_enabled is True


def test_short_remote_api_key_is_rejected() -> None:
    config = PlaySourceConfig(remote_enabled=True, remote_url=REMOTE_URL, remote_api_key="abc")

    with pytest.raises(PlaySourceConfigError, match="at least 4"):
        validate_play_source_config(config)
    with pytest.raises(PlaySourceConfigError, match="at least 4"):
        create_play_source(config)


def test_four_char_remote_api_key_is_accepted() -> None:
    validate_play_source_config(
        PlaySourceConfig(remote_enabled=True, remote_url=REMOTE_URL, remote_api_key="abcd"),
    )


def test_empty_remote_api_key_is_allowed() -> None:
    validate_play_source_config(PlaySourceConfig(remote_enabled=True, remote_url=REMOTE_URL))


def test_validate_play_source_config_rejects_missing_typed_clashnet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(play_source_config, "clashnet_typed_api_available", lambda: False)
    config = PlaySourceConfig(remote_enabled=True, remote_url=REMOTE_URL)

    with pytest.raises(PlaySourceConfigError, match=r"clash-net-lib 0\.3"):
        validate_play_source_config(config)
    with pytest.raises(PlaySourceConfigError, match=r"clash-net-lib 0\.3"):
        create_play_source(config)


def test_gui_preflight_rejects_saved_remote_toggle_without_typed_clashnet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyclashbot.__main__ import start_button_event

    monkeypatch.setattr(play_source_config, "clashnet_typed_api_available", lambda: False)
    logger = Logger(stats=None, timed=False)
    values = {
        UIField.CLASSIC_1V1_USER_TOGGLE.value: True,
        UIField.REMOTE_PLAY_USER_TOGGLE.value: True,
        UIField.REMOTE_PLAY_URL.value: REMOTE_URL,
        UIField.REMOTE_PLAY_API_KEY.value: API_KEY,
    }

    result = start_button_event(
        logger,
        cast("PyClashBotUI", object()),
        values,
        cast("Queue[object]", None),
        cast("Event", None),
    )

    # Rejected before the emulator boots, with a redacted, actionable status.
    assert result is None
    assert "Start cancelled" in logger.current_status
    assert "clash-net-lib 0.3" in logger.current_status
    assert API_KEY not in logger.current_status
    assert REMOTE_URL not in logger.current_status


def test_enabled_remote_builds_source_with_exact_url_and_token() -> None:
    jobs = make_job_dictionary(_remote_values())
    config = PlaySourceConfig.from_job_dictionary(jobs)
    source = create_play_source(config)

    assert isinstance(source, RemotePlaySource)
    assert source.url == REMOTE_URL
    assert source.auth_token == API_KEY
    assert source.fallback is None


def test_connection_and_client_factory_receive_exact_original_url_and_key() -> None:
    captured: dict[str, object] = {}

    def _factory(url: str, **kwargs: object) -> FakeClient:
        captured["url"] = url
        captured["kwargs"] = kwargs
        return FakeClient()

    configured = create_play_source(
        PlaySourceConfig(remote_enabled=True, remote_url=SECRET_URL, remote_api_key=API_KEY),
    )
    assert isinstance(configured, RemotePlaySource)
    assert configured.url == SECRET_URL
    assert configured.auth_token == API_KEY

    source = RemotePlaySource(SECRET_URL, auth_token=API_KEY, client_factory=_factory)
    source.start()

    assert captured["url"] == SECRET_URL
    kwargs = cast("dict[str, object]", captured["kwargs"])
    assert kwargs["headers"] == {"Authorization": f"Bearer {API_KEY}"}
    source.close()


@pytest.mark.parametrize("url", ["", "   ", "https://example.invalid/v1/cnp", "example.invalid/v1/cnp", "ws://"])
def test_invalid_remote_url_fails_before_constructing_a_client(
    url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    constructed: list[str] = []

    class _NeverConstructed:
        def __init__(self, *args: object, **kwargs: object) -> None:
            constructed.append(url)
            raise AssertionError("invalid configuration must not construct a remote client")

    monkeypatch.setattr(play_source_config, "RemotePlaySource", _NeverConstructed)
    config = PlaySourceConfig(remote_enabled=True, remote_url=url, remote_api_key=API_KEY)

    with pytest.raises(PlaySourceConfigError, match="Remote play"):
        create_play_source(config)
    assert constructed == []


def test_remote_url_validation_accepts_ws_and_wss() -> None:
    assert validate_remote_url(f"  {REMOTE_URL}  ") == REMOTE_URL
    assert validate_remote_url("ws://localhost:8765/cnp") == "ws://localhost:8765/cnp"


def test_validate_play_source_config_does_not_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    class _NeverConstructed:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("validation must not construct or connect")

    monkeypatch.setattr(play_source_config, "RemotePlaySource", _NeverConstructed)

    validate_play_source_config(
        PlaySourceConfig(remote_enabled=True, remote_url=REMOTE_URL, remote_api_key=API_KEY),
    )


def test_api_key_is_redacted_from_job_dictionary_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    logger = Logger(stats=None, timed=False)
    with caplog.at_level("INFO"):
        logger.log_job_dictionary(
            {
                UIField.REMOTE_PLAY_USER_TOGGLE.value: "True",
                UIField.REMOTE_PLAY_URL.value: REMOTE_URL,
                UIField.REMOTE_PLAY_API_KEY.value: API_KEY,
            },
        )

    assert API_KEY not in caplog.text
    assert REDACTED in caplog.text
    assert REMOTE_URL not in caplog.text
    assert "example.invalid" not in caplog.text
    assert "/v1/cnp" not in caplog.text
    assert endpoint_id(REMOTE_URL) in caplog.text


def test_configured_url_and_key_are_redacted_from_connection_errors() -> None:
    source = RemotePlaySource(
        SECRET_URL,
        auth_token=API_KEY,
        client_factory=lambda *_args, **_kwargs: FakeClient(
            fail_on_connect=RuntimeError(f"connect failed for {SECRET_URL}: Authorization: Bearer {API_KEY}"),
        ),
    )

    with pytest.raises(RemotePlaySourceError) as excinfo:
        source.start()

    message = str(excinfo.value)
    _assert_no_sensitive_url_parts(message)
    assert REDACTED in message
    for partial in ("test-api", "not-real", "***"):
        assert partial not in message
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None


def test_connection_error_is_raised_without_exception_chaining() -> None:
    source = RemotePlaySource(
        SECRET_URL,
        auth_token=API_KEY,
        client_factory=lambda *_args, **_kwargs: FakeClient(
            fail_on_connect=RuntimeError(f"handshake failed with {API_KEY}"),
        ),
    )

    with pytest.raises(RemotePlaySourceError) as excinfo:
        source.start()

    assert API_KEY not in str(excinfo.value)
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None


def test_configured_url_and_key_are_redacted_from_step_errors() -> None:
    source = RemotePlaySource(
        SECRET_URL,
        auth_token=API_KEY,
        client_factory=lambda *_args, **_kwargs: FakeClient(
            fail_on_send=RuntimeError(f"send failed for {SECRET_URL}: Authorization: Bearer {API_KEY}"),
        ),
    )
    source.start()

    with pytest.raises(RemotePlaySourceError) as excinfo:
        source.step(frame(), 1, 1.0)

    _assert_no_sensitive_url_parts(str(excinfo.value))
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None
    source.close()


def test_configured_url_and_key_are_redacted_from_connect_fallback_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = RemotePlaySource(
        SECRET_URL,
        auth_token=API_KEY,
        fallback_enabled=True,
        client_factory=lambda *_args, **_kwargs: FakeClient(
            fail_on_connect=RuntimeError(f"connect failed for {SECRET_URL}: Authorization: Bearer {API_KEY}"),
        ),
    )

    with caplog.at_level("INFO"):
        source.start(emulator=Emulator(), logger=Logger(stats=None, timed=False))

    _assert_no_sensitive_url_parts(caplog.text)
    assert "Remote play unavailable" in caplog.text
    source.close()


def test_configured_url_and_key_are_redacted_from_step_fallback_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = RemotePlaySource(
        SECRET_URL,
        auth_token=API_KEY,
        fallback_enabled=True,
        client_factory=lambda *_args, **_kwargs: FakeClient(
            fail_on_send=RuntimeError(f"send failed for {SECRET_URL}: Authorization: Bearer {API_KEY}"),
        ),
    )
    source.start(emulator=Emulator(), logger=Logger(stats=None, timed=False))

    with caplog.at_level("INFO"):
        source.step(frame(), 1, 1.0)

    _assert_no_sensitive_url_parts(caplog.text)
    assert "Remote play unavailable" in caplog.text
    source.close()


def test_third_party_urls_are_redacted_in_errors_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    third_party = "https://third-party.invalid/private/path?token=third-secret#third-fragment"
    source = RemotePlaySource(
        SECRET_URL,
        auth_token=API_KEY,
        client_factory=lambda *_args, **_kwargs: FakeClient(
            fail_on_connect=RuntimeError(f"failed {SECRET_URL} then {third_party}"),
        ),
    )

    with pytest.raises(RemotePlaySourceError) as excinfo:
        source.start()

    message = str(excinfo.value)
    assert endpoint_id(SECRET_URL) in message
    assert endpoint_id(third_party) in message
    _assert_no_sensitive_url_parts(message)
    for plaintext in ("third-party.invalid", "/private/path", "third-secret", "third-fragment"):
        assert plaintext not in message

    fallback = RemotePlaySource(
        SECRET_URL,
        auth_token=API_KEY,
        fallback_enabled=True,
        client_factory=lambda *_args, **_kwargs: FakeClient(
            fail_on_connect=RuntimeError(f"failed {third_party}"),
        ),
    )
    with caplog.at_level("INFO"):
        fallback.start(emulator=Emulator(), logger=Logger(stats=None, timed=False))

    assert endpoint_id(third_party) in caplog.text
    for plaintext in ("third-party.invalid", "/private/path", "third-secret", "third-fragment"):
        assert plaintext not in caplog.text
    _assert_no_sensitive_url_parts(caplog.text)
    fallback.close()


def test_close_error_logs_redacted_traceback(caplog: pytest.LogCaptureFixture) -> None:
    source = RemotePlaySource(
        SECRET_URL,
        auth_token=API_KEY,
        client_factory=lambda *_args, **_kwargs: _FailingCloseClient(),
    )
    source.start()

    with caplog.at_level("DEBUG"):
        source.close()

    assert "error closing remote play client" in caplog.text
    assert "RuntimeError" in caplog.text
    _assert_no_sensitive_url_parts(caplog.text)


def test_logger_error_logs_redacted_traceback(caplog: pytest.LogCaptureFixture) -> None:
    source = RemotePlaySource(SECRET_URL, auth_token=API_KEY, client_factory=lambda *_args, **_kwargs: FakeClient())

    with caplog.at_level("DEBUG"):
        source.start(logger=cast("Logger", _FailingLogger()))

    assert "error writing to bot logger" in caplog.text
    assert "RuntimeError" in caplog.text
    _assert_no_sensitive_url_parts(caplog.text)
    source.close()


def test_play_source_config_repr_hides_api_key_and_url() -> None:
    config = PlaySourceConfig(
        remote_enabled=True,
        remote_url=SECRET_URL,
        remote_api_key=API_KEY,
        random_plays_enabled=False,
    )
    config_repr = repr(config)

    assert API_KEY not in config_repr
    assert SECRET_URL not in config_repr
    for plaintext in ("example.invalid", "8443", "/v1/cnp", "remote-user", "query-secret", "fragment-secret"):
        assert plaintext not in config_repr


def test_endpoint_id_is_stable_and_hides_url_components() -> None:
    first = endpoint_id(SECRET_URL)
    rotated = endpoint_id("wss://other-user:other-password@EXAMPLE.invalid:8443/v1/cnp?token=other#other")

    assert first == rotated
    assert first.startswith("wss://<redacted:")
    assert first.endswith(">")
    for plaintext in ("example.invalid", "8443", "/v1/cnp", "remote-user", "query-secret", "fragment-secret"):
        assert plaintext not in first


def test_endpoint_id_differs_by_host_or_path() -> None:
    base = endpoint_id("wss://example.invalid/v1/cnp")
    assert base != endpoint_id("wss://other.invalid/v1/cnp")
    assert base != endpoint_id("wss://example.invalid/v2/cnp")


def test_endpoint_id_normalizes_default_ports() -> None:
    assert endpoint_id("wss://example.invalid:443/v1/cnp") == endpoint_id("wss://example.invalid/v1/cnp")
    assert endpoint_id("ws://example.invalid:80/v1/cnp") == endpoint_id("ws://example.invalid/v1/cnp")


def test_bare_configured_host_and_port_are_redacted_in_errors_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bare_message = "connection to EXAMPLE.INVALID:8443 refused"
    source = RemotePlaySource(
        SECRET_URL,
        auth_token=API_KEY,
        client_factory=lambda *_args, **_kwargs: FakeClient(
            fail_on_connect=RuntimeError(bare_message),
        ),
    )

    with pytest.raises(RemotePlaySourceError) as excinfo:
        source.start()

    message = str(excinfo.value)
    _assert_no_sensitive_url_parts(message)
    assert "8443" not in message

    fallback = RemotePlaySource(
        SECRET_URL,
        auth_token=API_KEY,
        fallback_enabled=True,
        client_factory=lambda *_args, **_kwargs: FakeClient(
            fail_on_connect=RuntimeError(bare_message),
        ),
    )
    with caplog.at_level("INFO"):
        fallback.start(emulator=Emulator(), logger=Logger(stats=None, timed=False))

    _assert_no_sensitive_url_parts(caplog.text)
    assert "8443" not in caplog.text
    fallback.close()


@pytest.mark.parametrize(
    "variant",
    [
        "EXAMPLE.INVALID",
        "Example.Invalid",
        "ExAmPlE.iNvAlId",
        "example.invalid",
    ],
)
def test_bare_host_redaction_is_case_insensitive(
    variant: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bare_message = f"connection to {variant}:8443 refused"
    source = RemotePlaySource(
        SECRET_URL,
        auth_token=API_KEY,
        client_factory=lambda *_args, **_kwargs: FakeClient(
            fail_on_connect=RuntimeError(bare_message),
        ),
    )

    with pytest.raises(RemotePlaySourceError) as excinfo:
        source.start()

    message = str(excinfo.value)
    _assert_no_sensitive_url_parts(message)
    assert variant not in message
    assert "8443" not in message

    fallback = RemotePlaySource(
        SECRET_URL,
        auth_token=API_KEY,
        fallback_enabled=True,
        client_factory=lambda *_args, **_kwargs: FakeClient(
            fail_on_connect=RuntimeError(bare_message),
        ),
    )
    with caplog.at_level("INFO"):
        fallback.start(emulator=Emulator(), logger=Logger(stats=None, timed=False))

    _assert_no_sensitive_url_parts(caplog.text)
    assert variant not in caplog.text
    assert "8443" not in caplog.text
    fallback.close()


def test_short_url_components_and_keys_do_not_corrupt_unrelated_text() -> None:
    url_source = RemotePlaySource("wss://u:p@example.invalid/a")
    assert url_source._redact("authorization failed") == "authorization failed"

    key_source = RemotePlaySource("wss://example.invalid/v1/cnp", auth_token="a")
    assert key_source._redact("cannot connect to server") == "cannot connect to server"


def test_short_secret_and_userinfo_do_not_corrupt_endpoint_id(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ui_module, "clashnet_typed_api_available", lambda: True)
    url = "wss://a:b@example.invalid:8443/v1/cnp"
    expected = endpoint_id(url)
    ui = PyClashBotUI.__new__(PyClashBotUI)
    ui.remote_play_var = cast("tk.BooleanVar", _FakeVar(True))
    ui.remote_url_var = cast("tk.StringVar", _FakeVar(url))
    ui.remote_api_key_var = cast("tk.StringVar", _FakeVar(""))
    ui.remote_endpoint_id_var = cast("tk.StringVar", _FakeVar(""))
    ui.jobs_vars = cast("dict[UIField, ttk.BooleanVar]", {})
    label = _FakeLabel()
    ui.remote_feedback = cast("ttk.Label", label)
    ui._update_remote_feedback()

    source = RemotePlaySource(
        url,
        auth_token="wss",
        client_factory=lambda *_args, **_kwargs: FakeClient(),
    )
    with caplog.at_level("INFO"):
        source.start(logger=Logger(stats=None, timed=False))

    assert str(ui.remote_endpoint_id_var.get()) == expected
    assert expected in caplog.text
    assert expected in source._redact(f"endpoint={expected}")
    source.close()

    digest_prefix = expected.rsplit(":", 1)[-1].rstrip(">")[:2]
    short_source = RemotePlaySource(
        url,
        auth_token=digest_prefix,
        client_factory=lambda *_args, **_kwargs: FakeClient(),
    )
    assert short_source._redact(expected) == expected


def test_span_redaction_survives_reserved_values_across_paths(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ui_module, "clashnet_typed_api_available", lambda: True)
    expected = endpoint_id(ADVERSARIAL_URL)
    ui = PyClashBotUI.__new__(PyClashBotUI)
    ui.remote_play_var = cast("tk.BooleanVar", _FakeVar(True))
    ui.remote_url_var = cast("tk.StringVar", _FakeVar(ADVERSARIAL_URL))
    ui.remote_api_key_var = cast("tk.StringVar", _FakeVar(""))
    ui.remote_endpoint_id_var = cast("tk.StringVar", _FakeVar(""))
    ui.jobs_vars = cast("dict[UIField, ttk.BooleanVar]", {})
    ui.remote_feedback = cast("ttk.Label", _FakeLabel())
    ui._update_remote_feedback()
    assert str(ui.remote_endpoint_id_var.get()) == expected

    success = RemotePlaySource(
        ADVERSARIAL_URL,
        auth_token=ADVERSARIAL_KEY,
        client_factory=lambda *_args, **_kwargs: FakeClient(),
    )
    with caplog.at_level("INFO"):
        success.start(logger=Logger(stats=None, timed=False))
    _assert_adversarial_clean(caplog.text, expected)
    _assert_adversarial_clean(success._redact(f"endpoint={expected}"), expected)
    success.close()

    caplog.clear()
    failed = RemotePlaySource(
        ADVERSARIAL_URL,
        auth_token=ADVERSARIAL_KEY,
        client_factory=lambda *_args, **_kwargs: FakeClient(
            fail_on_connect=RuntimeError(f"failed {ADVERSARIAL_URL} {ADVERSARIAL_KEY}"),
        ),
    )
    with pytest.raises(RemotePlaySourceError) as excinfo:
        failed.start()
    _assert_adversarial_clean(str(excinfo.value), expected)

    caplog.clear()
    fallback = RemotePlaySource(
        ADVERSARIAL_URL,
        auth_token=ADVERSARIAL_KEY,
        fallback_enabled=True,
        client_factory=lambda *_args, **_kwargs: FakeClient(
            fail_on_connect=RuntimeError(f"failed {ADVERSARIAL_URL} {ADVERSARIAL_KEY}"),
        ),
    )
    with caplog.at_level("INFO"):
        fallback.start(emulator=Emulator(), logger=Logger(stats=None, timed=False))
    _assert_adversarial_clean(caplog.text, expected)
    fallback.close()


def test_span_redaction_survives_reserved_values_in_close_and_logger_paths(
    caplog: pytest.LogCaptureFixture,
) -> None:
    expected = endpoint_id(ADVERSARIAL_URL)

    class _Close(FakeClient):
        def close(self) -> None:
            raise RuntimeError(f"close {ADVERSARIAL_URL} {ADVERSARIAL_KEY}")

    class _Logger:
        def log(self, message: object) -> None:
            raise RuntimeError(f"logger {ADVERSARIAL_URL} {ADVERSARIAL_KEY}")

    close_source = RemotePlaySource(
        ADVERSARIAL_URL,
        auth_token=ADVERSARIAL_KEY,
        client_factory=lambda *_args, **_kwargs: _Close(),
    )
    close_source.start()
    caplog.clear()
    with caplog.at_level("DEBUG"):
        close_source.close()
    _assert_adversarial_clean(caplog.text, expected)

    caplog.clear()
    logger_source = RemotePlaySource(
        ADVERSARIAL_URL,
        auth_token=ADVERSARIAL_KEY,
        client_factory=lambda *_args, **_kwargs: FakeClient(),
    )
    with caplog.at_level("DEBUG"):
        logger_source.start(logger=cast("Logger", _Logger()))
    _assert_adversarial_clean(caplog.text, expected)
    logger_source.close()


def test_redact_urls_survives_lone_surrogate() -> None:
    assert redact_urls("failed http://\ud800/x") == "failed <redacted-url>"


def test_remote_source_sanitizes_lone_surrogate_exceptions() -> None:
    source = RemotePlaySource(
        SECRET_URL,
        auth_token=API_KEY,
        client_factory=lambda *_args, **_kwargs: FakeClient(
            fail_on_connect=RuntimeError("failed http://\ud800/x"),
        ),
    )

    with pytest.raises(RemotePlaySourceError) as excinfo:
        source.start()

    assert "<redacted-url>" in str(excinfo.value)
    _assert_no_sensitive_url_parts(str(excinfo.value))


def test_remote_logs_and_errors_use_endpoint_id(caplog: pytest.LogCaptureFixture) -> None:
    source = RemotePlaySource(
        SECRET_URL,
        auth_token=API_KEY,
        client_factory=lambda *_args, **_kwargs: FakeClient(
            fail_on_connect=RuntimeError(f"Authorization: Bearer {API_KEY}"),
        ),
    )

    with caplog.at_level("INFO"), pytest.raises(RemotePlaySourceError) as excinfo:
        source.start()

    expected = endpoint_id(SECRET_URL)
    message = str(excinfo.value)
    assert expected in message
    _assert_no_sensitive_url_parts(message)
    assert "/v1/cnp" not in message
    assert API_KEY not in caplog.text

    def _success_factory(*args: object, **kwargs: object) -> FakeClient:
        return FakeClient()

    success = RemotePlaySource(SECRET_URL, auth_token=API_KEY, client_factory=_success_factory)
    with caplog.at_level("INFO"):
        success.start(logger=Logger(stats=None, timed=False))

    assert expected in caplog.text
    assert "/v1/cnp" not in caplog.text
    _assert_no_sensitive_url_parts(caplog.text)
    success.close()


@pytest.mark.parametrize(
    "url",
    [
        "ws://:8080",
        "ws://@",
        "ws:// user",
        "ws://example.invalid:bad",
        "ws://example.invalid:70000",
        "wss://example.invalid:",
        "wss://example.invalid:/x",
        "wss://[::1]:",
    ],
)
def test_malformed_remote_urls_fail_before_worker_start(url: str) -> None:
    with pytest.raises(PlaySourceConfigError):
        validate_remote_url(url)


def test_malformed_url_errors_do_not_echo_the_entered_url() -> None:
    malformed = "wss://secret-host.invalid:bad/private/path?token=secret-query"

    with pytest.raises(PlaySourceConfigError) as excinfo:
        validate_remote_url(malformed)

    message = str(excinfo.value)
    for plaintext in ("secret-host.invalid", "/private/path", "secret-query", "wss://"):
        assert plaintext not in message


def test_ipv6_remote_url_is_supported() -> None:
    assert validate_remote_url("wss://[::1]:8443/v1/cnp") == "wss://[::1]:8443/v1/cnp"


def test_random_card_plays_with_remote_play_is_rejected() -> None:
    config = PlaySourceConfig(
        remote_enabled=True,
        remote_url=REMOTE_URL,
        remote_api_key=API_KEY,
        random_plays_enabled=True,
    )

    with pytest.raises(PlaySourceConfigError, match="Random card plays"):
        validate_play_source_config(config)
    with pytest.raises(PlaySourceConfigError, match="Random card plays"):
        create_play_source(config)


def test_insecure_ws_with_api_key_is_rejected() -> None:
    config = PlaySourceConfig(
        remote_enabled=True,
        remote_url="ws://example.invalid/v1/cnp",
        remote_api_key=API_KEY,
    )

    with pytest.raises(PlaySourceConfigError, match="wss"):
        validate_play_source_config(config)
    with pytest.raises(PlaySourceConfigError, match="wss"):
        create_play_source(config)


def test_insecure_ws_without_api_key_is_allowed() -> None:
    validate_play_source_config(
        PlaySourceConfig(remote_enabled=True, remote_url="ws://example.invalid/v1/cnp"),
    )


def test_insecure_ws_with_api_key_is_allowed_for_loopback() -> None:
    validate_play_source_config(
        PlaySourceConfig(
            remote_enabled=True,
            remote_url="ws://[::1]:8765/cnp",
            remote_api_key=API_KEY,
        ),
    )
    validate_play_source_config(
        PlaySourceConfig(
            remote_enabled=True,
            remote_url="ws://localhost:8765/cnp",
            remote_api_key=API_KEY,
        ),
    )


def test_gui_preflight_rejects_random_card_plays_with_remote_play() -> None:
    from pyclashbot.__main__ import start_button_event

    logger = Logger(stats=None, timed=False)
    values = {
        UIField.CLASSIC_1V1_USER_TOGGLE.value: True,
        UIField.REMOTE_PLAY_USER_TOGGLE.value: True,
        UIField.REMOTE_PLAY_URL.value: REMOTE_URL,
        UIField.REMOTE_PLAY_API_KEY.value: API_KEY,
        UIField.RANDOM_PLAYS_USER_TOGGLE.value: True,
    }
    original_values = dict(values)

    result = start_button_event(
        logger,
        cast("PyClashBotUI", object()),
        values,
        cast("Queue[object]", None),
        cast("Event", None),
    )

    assert result is None
    assert "Random card plays" in logger.current_status
    assert API_KEY not in logger.current_status
    assert REMOTE_URL not in logger.current_status
    assert "example.invalid" not in logger.current_status
    assert values == original_values
    assert values[UIField.RANDOM_PLAYS_USER_TOGGLE.value] is True


def test_heuristic_still_works_when_remote_dependency_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    block_clashnet_import(monkeypatch)

    source = create_play_source(PlaySourceConfig(remote_enabled=False))

    assert isinstance(source, HeuristicPlaySource)


def test_worker_builds_remote_source_from_jobs() -> None:
    from pyclashbot.bot.worker import WorkerProcess

    jobs = make_job_dictionary(_remote_values())
    built = WorkerProcess.__new__(WorkerProcess)
    built.jobs = jobs

    source = built._build_play_source()

    assert isinstance(source, RemotePlaySource)
    assert source.url == REMOTE_URL
    assert source.auth_token == API_KEY


def test_worker_build_play_source_rejects_random_remote_play() -> None:
    from pyclashbot.bot.worker import WorkerProcess

    jobs = make_job_dictionary({**_remote_values(), UIField.RANDOM_PLAYS_USER_TOGGLE.value: True})
    built = WorkerProcess.__new__(WorkerProcess)
    built.jobs = jobs

    with pytest.raises(PlaySourceConfigError, match="Random card plays"):
        built._build_play_source()


def test_worker_passes_play_source_to_state_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyclashbot.bot import worker as worker_module

    captured: list[object] = []

    def _capture_state_tree(*args: object, **kwargs: object) -> str:
        captured.append(args[-1] if args else kwargs.get("play_source"))
        return "stop"

    monkeypatch.setattr(worker_module, "state_tree", _capture_state_tree)
    worker = worker_module.WorkerProcess.__new__(worker_module.WorkerProcess)
    worker.shutdown_event = cast("Event", _OpenShutdown())
    source = RemotePlaySource(REMOTE_URL, auth_token=API_KEY)

    assert worker._run_bot_loop(object(), {}, ProcessLogger(None), source) is False
    assert captured == [source]


@pytest.mark.parametrize(
    ("state", "fight_mode"),
    [("1v1_fight", "Classic 1v1"), ("2v2_fight", "Classic 2v2")],
)
def test_state_tree_injects_play_source_into_fight(
    state: str,
    fight_mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[object] = []

    def _capture_fight(*args: object, **kwargs: object) -> bool:
        captured.append(kwargs.get("play_source"))
        return True

    logger = Logger(stats=None, timed=False)
    source = RemotePlaySource(REMOTE_URL, auth_token=API_KEY)
    monkeypatch.setattr(states, "do_fight_state", _capture_fight)
    monkeypatch.setattr(states, "mode_used_in_1v1", fight_mode)
    monkeypatch.setattr(states.time, "sleep", lambda _seconds: None)

    states.state_tree(
        object(),
        logger,
        state,
        {},
        states.StateHistory(logger),
        states.StateOrder(),
        play_source=source,
    )

    assert captured == [source]


@pytest.mark.parametrize("state", ["1v1_fight", "2v2_fight"])
@pytest.mark.parametrize(
    "error",
    [
        RemotePlaySourceAuthError("the server rejected the remote play credentials (HTTP 401)"),
        RemotePlaySourceUnavailableError("remote play requires the optional 'clashnet' package"),
    ],
)
def test_state_tree_stops_on_remote_auth_and_unavailable_errors(
    state: str,
    error: RemotePlaySourceError,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fight_mode = "Classic 1v1" if state == "1v1_fight" else "Classic 2v2"

    def _raise(*args: object, **kwargs: object) -> bool:
        raise error

    logger = Logger(stats=None, timed=False)
    monkeypatch.setattr(states, "do_fight_state", _raise)
    monkeypatch.setattr(states, "mode_used_in_1v1", fight_mode)
    monkeypatch.setattr(states.time, "sleep", lambda _seconds: None)

    result = states.state_tree(
        object(),
        logger,
        state,
        {},
        states.StateHistory(logger),
        states.StateOrder(),
    )

    assert result == "stop"
    assert str(error) in logger.current_status
    assert "restart" not in logger.current_status.lower()


def test_do_fight_state_forwards_play_source_to_fight_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[object] = []

    def _capture_fight_loop(*args: object, **kwargs: object) -> bool:
        captured.append(kwargs.get("play_source"))
        return True

    monkeypatch.setattr(fight, "wait_for_battle_start", lambda *args, **kwargs: True)
    monkeypatch.setattr(fight, "_fight_loop", _capture_fight_loop)
    monkeypatch.setattr(fight.time, "sleep", lambda _seconds: None)
    logger = Logger(stats=None, timed=False)
    source = RemotePlaySource(REMOTE_URL, auth_token=API_KEY)

    assert fight.do_fight_state(
        object(),
        logger,
        False,
        "Classic 1v1",
        play_source=source,
    )
    assert captured == [source]


def test_remote_source_can_start_and_close_across_multiple_battles() -> None:
    clients: list[FakeClient] = []

    def _client_factory(*args: object, **kwargs: object) -> FakeClient:
        client = FakeClient()
        clients.append(client)
        return client

    source = RemotePlaySource(REMOTE_URL, client_factory=_client_factory, reply_wait_s=0.0)
    logger = Logger(stats=None, timed=False)

    for seq in (1, 2):
        source.start(emulator=Emulator(), logger=logger)
        source.step(frame(), seq, float(seq))
        source.close()

    assert len(clients) == 2
    assert [len(client.frames) for client in clients] == [1, 1]
    assert all(client.closed for client in clients)


def test_worker_invalid_config_never_sets_up_emulator(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from multiprocessing import Event, Queue

    from pyclashbot.bot import worker as worker_module

    jobs = make_job_dictionary(
        {
            UIField.REMOTE_PLAY_USER_TOGGLE.value: True,
            UIField.REMOTE_PLAY_URL.value: "https://example.invalid/v1/cnp",
        },
    )
    setup_calls: list[object] = []

    def _setup_emulator(*args: object, **kwargs: object) -> object:
        setup_calls.append(object())
        return object()

    monkeypatch.setattr(worker_module.WorkerProcess, "_setup_emulator", _setup_emulator)
    worker = worker_module.WorkerProcess(jobs, Queue(), Event(), str(tmp_path / "worker.log"))

    with pytest.raises(SystemExit) as excinfo:
        worker.run()

    assert excinfo.value.code == 1
    assert setup_calls == []


def test_worker_random_remote_conflict_never_sets_up_emulator(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from multiprocessing import Event, Queue

    from pyclashbot.bot import worker as worker_module

    jobs = make_job_dictionary({**_remote_values(), UIField.RANDOM_PLAYS_USER_TOGGLE.value: True})
    setup_calls: list[object] = []

    def _setup_emulator(*args: object, **kwargs: object) -> object:
        setup_calls.append(object())
        return object()

    monkeypatch.setattr(worker_module.WorkerProcess, "_setup_emulator", _setup_emulator)
    worker = worker_module.WorkerProcess(jobs, Queue(), Event(), str(tmp_path / "worker.log"))

    with pytest.raises(SystemExit) as excinfo:
        worker.run()

    assert excinfo.value.code == 1
    assert setup_calls == []


_TEST_URL_HOST = re.compile(
    r"\b(?:wss?|https?)://(?:[^@/\s]+@)?(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+)",
)
_RESERVED_TEST_SUFFIXES = (".invalid", ".test", ".example")


def _is_reserved_test_host(host: str) -> bool:
    normalized = host.strip("[]").lower()
    if normalized == "localhost" or normalized.endswith(_RESERVED_TEST_SUFFIXES):
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def test_test_tree_urls_use_reserved_or_loopback_hosts() -> None:
    """Public tests must only reference reserved example domains or loopback."""
    offenders: list[str] = []
    for path in (REPO_ROOT / "tests").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for match in _TEST_URL_HOST.finditer(text):
            host = match.group(1)
            if not _is_reserved_test_host(host):
                offenders.append(f"{path.relative_to(REPO_ROOT)}: {host}")
    assert not offenders, "non-reserved test hosts: " + ", ".join(offenders)


def test_file_redaction_filter_sanitizes_handshake_records_and_tracebacks() -> None:
    record = logging.LogRecord(
        "websockets.client",
        logging.DEBUG,
        __file__,
        1,
        "> GET /v1/cnp?token=%s HTTP/1.1\n> Host: %s\n> Authorization: Bearer %s",
        ("query-secret", "127.0.0.1:39201", API_KEY),
        None,
    )

    assert _RedactionFilter().filter(record) is True
    text = record.getMessage()
    for marker in (API_KEY, "query-secret", "127.0.0.1", "39201", "/v1/cnp", "Bearer", "Authorization"):
        assert marker not in text

    failed = logging.LogRecord("websockets.client", logging.DEBUG, __file__, 1, "connection failed", (), None)
    failed.exc_info = (
        ValueError,
        ValueError(f"bad {SECRET_URL} Authorization: Bearer {API_KEY}"),
        None,
    )
    assert _RedactionFilter().filter(failed) is True
    failure_text = failed.getMessage()
    _assert_no_sensitive_url_parts(failure_text)
    assert REDACTED in failure_text
    assert failed.exc_info is None


def test_session_log_redacts_websockets_handshake(tmp_path: Path) -> None:
    pytest.importorskip("websockets")
    from websockets.sync.server import serve

    api_key = "test-websockets-api-key-not-real"
    query_secret = "test-websockets-query-secret"
    host = "127.0.0.1"
    log_path = tmp_path / "session.log"

    root = logging.getLogger()
    original_level = root.level
    original_handlers = list(root.handlers)
    original_filters = {handler: list(handler.filters) for handler in original_handlers}
    original_logger_levels = {name: logging.getLogger(name).level for name in _THIRD_PARTY_LOGGERS}

    def _hold_connection(connection: object) -> None:
        # Accept the upgrade, then stay quiet so the client fails waiting for hello_ack.
        time.sleep(0.4)

    try:
        _attach_log_file_handler(str(log_path))
        with serve(_hold_connection, host, 0) as server:
            port = server.socket.getsockname()[1]
            url = f"ws://{host}:{port}/v1/cnp?token={query_secret}"
            source = RemotePlaySource(url, auth_token=api_key, connect_timeout=0.2)
            try:
                with pytest.raises(RemotePlaySourceError):
                    source.start()
            finally:
                source.close()

        for handler in root.handlers:
            handler.flush()
        text = log_path.read_text(encoding="utf-8")
    finally:
        for handler in list(root.handlers):
            if handler not in original_handlers:
                root.removeHandler(handler)
                handler.close()
        for handler, filters in original_filters.items():
            handler.filters[:] = filters
        root.setLevel(original_level)
        for name, level in original_logger_levels.items():
            logging.getLogger(name).setLevel(level)

    for marker in (
        api_key,
        query_secret,
        host,
        str(port),
        "/v1/cnp",
        "Bearer",
        "Authorization",
    ):
        assert marker not in text


def test_redaction_strips_a_scheme_prefixed_api_key_token() -> None:
    token = "sk_live_secret123"

    for key in (f"Bearer {token}", f"Token {token}"):
        redacted = redact_secret(f"server said: invalid key {token} (from {key})", key)
        assert token not in redacted
        assert REDACTED in redacted


def test_remote_redacts_the_untrusted_server_error_code() -> None:
    token = "sk_live_secret123"
    client = FakeClient()
    source = RemotePlaySource(
        REMOTE_URL,
        auth_token=f"Bearer {token}",
        client_factory=lambda *_args, **_kwargs: client,
    )
    source.start()
    client.messages = [decoded_error(1, token, f"invalid key: {token}")]

    with pytest.raises(RemotePlaySourceError) as excinfo:
        source.step(frame(), 1, 1.0)

    message = str(excinfo.value)
    assert token not in message
    assert "remote error" in message
    source.close()


def test_redaction_filter_strips_quoted_dict_authorization_headers() -> None:
    token = "sk_live_secret123"

    for text in (
        f"{{'Authorization': 'Token {token}', 'x': 1}}",
        f'{{"Authorization": "Bearer {token}", "x": 1}}',
    ):
        redacted = _redact_log_text(text)
        assert token not in redacted
        assert "Authorization" not in redacted
        assert REDACTED in redacted


def test_logger_console_output_redacts_bearer_credentials(capsys: pytest.CaptureFixture[str]) -> None:
    logger = Logger(stats=None, timed=False)
    logger.set_current_state("test_state", console=True)

    logger.log("connecting with Bearer sk_live_secret123")

    out = capsys.readouterr().out
    assert "sk_live_secret123" not in out
    assert REDACTED in out


def test_worker_state_loop_exception_output_is_redacted(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyclashbot.bot import worker as worker_module

    def _raise(*args: object, **kwargs: object) -> str:
        raise RuntimeError("handshake failed with Authorization: Bearer sk_live_secret123")

    monkeypatch.setattr(worker_module, "state_tree", _raise)
    worker = worker_module.WorkerProcess.__new__(worker_module.WorkerProcess)
    worker.shutdown_event = cast("Event", _OpenShutdown())

    assert worker._run_bot_loop(object(), {}, ProcessLogger(None)) is False

    out = capsys.readouterr().out
    assert "sk_live_secret123" not in out
    assert "Authorization" not in out
