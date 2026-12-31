"""Offline tests for the CNP remote play source.

The tests use a fake transport (the same surface as ``clashnet.client.Client``)
so they need neither a live server nor the optional ``clashnet`` dependency.
"""

from __future__ import annotations

import inspect
import json
import logging
import sys
import threading
import time
import types
from typing import TYPE_CHECKING, Literal, cast

import numpy as np
import pytest

from pyclashbot.bot import fight
from pyclashbot.bot.coords import ARENA_PLAY_REGION_LTRB, PLAYABLE_PLAY_REGION_LTRB, clamp_to_playable
from pyclashbot.bot.play_sources import (
    FRAME_H,
    FRAME_W,
    HeuristicPlaySource,
    PlayAction,
    RemotePlaySource,
    RemotePlaySourceAuthError,
    RemotePlaySourceError,
    RemotePlaySourceUnavailableError,
    RemotePlaySourceUpstreamError,
    clashnet_typed_api_available,
    encode_frame_bgr,
)
from pyclashbot.bot.play_sources import remote as remote_module
from tests.play_sources.fakes import (
    FakeClient,
    decoded_error,
    decoded_play,
    frame,
    make_remote_source,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from clashnet.decode import (
        DecodedErrorMessage,
        DecodedPlay,
        DecodedPlayMessage,
        ModelInfo,
        QueuedServerMessage,
    )
    from clashnet.types import Capabilities


def test_installed_clashnet_exposes_the_typed_api() -> None:
    pytest.importorskip("clashnet")
    import clashnet.client
    import clashnet.decode

    assert callable(clashnet.decode.decode_server_message)
    assert clashnet_typed_api_available() is True
    parameters = inspect.signature(clashnet.client.Client.__init__).parameters
    assert {
        "headers",
        "hello_metadata",
        "model_version",
        "reconnect",
        "binary_frames",
        "compression",
    } <= parameters.keys()
    assert callable(getattr(clashnet.client.Client, "wait_for_message", None))
    assert hasattr(clashnet.client.Client, "dropped")
    assert hasattr(clashnet.client.Client, "unknown_types")


def test_remote_hello_frame_and_deploy_action() -> None:
    client = FakeClient()
    captured: dict[str, object] = {}
    source = make_remote_source(client, captured=captured, consent_training=True)
    source.start(emulator=None, logger=fight.Logger(timed=False))

    assert client.connected
    assert client.hello_ack is not None
    assert client.hello_ack["play"] is True
    assert captured["url"] == "wss://example.invalid/cnp"

    client.messages = [
        decoded_play(
            1,
            {
                "type": "deploy",
                "slot": 2,
                "card": "Hog Rider",
                "xy_px": (212.0, 410.0),
                "game_s": 3.0,
                "source": "remote-policy",
                "model": {"id": "policy", "version": "2026-07"},
            },
        ),
    ]

    action = source.step(frame(), 1, 3.0)

    assert action is not None
    assert (action.kind, action.slot, action.x, action.y, action.seq) == ("deploy", 2, 212, 410, 1)
    assert action.card == "Hog Rider"
    assert action.model == {"id": "policy", "version": "2026-07"}

    assert len(client.frames) == 1
    image, sent = client.frames[0]
    assert image[:2] == b"\xff\xd8"  # JPEG SOI
    assert sent["w"] == FRAME_W
    assert sent["h"] == FRAME_H
    assert sent["seq"] == 1
    assert sent["consent_training"] is True
    assert sent["image_format"] == "jpeg"
    source.close()


class _DelayedClient(FakeClient):
    """Delivers queued messages only after a few empty drains."""

    def __init__(self, *, after_drains: int) -> None:
        super().__init__()
        self.remaining = after_drains
        self.drains = 0

    def drain(self) -> list[QueuedServerMessage]:
        self.drains += 1
        if self.remaining > 0:
            self.remaining -= 1
            return []
        return super().drain()


class _WaitClient(FakeClient):
    """FakeClient with the library's blocking ``wait_for_message`` surface."""

    def __init__(self) -> None:
        super().__init__()
        self._cond = threading.Condition()
        self.wait_timeouts: list[float | None] = []

    def push(self, message: QueuedServerMessage) -> None:
        with self._cond:
            self.messages.append(message)
            self._cond.notify_all()

    def drain(self) -> list[QueuedServerMessage]:
        with self._cond:
            messages = self.messages
            self.messages = []
            return messages

    def wait_for_message(self, timeout: float | None = None) -> QueuedServerMessage | None:
        self.wait_timeouts.append(timeout)
        with self._cond:
            deadline = None if timeout is None else time.monotonic() + timeout
            while not self.messages:
                if deadline is None:
                    self._cond.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    self._cond.wait(remaining)
            return self.messages.pop(0)


class _CapabilityClient(FakeClient):
    """FakeClient whose ``connect()`` returns a caller-supplied capability result."""

    def __init__(self, play: bool | None) -> None:
        super().__init__()
        self._play = play

    def connect(self) -> Capabilities | None:
        super().connect()
        if self._play is None:
            return None
        return cast(
            "Capabilities",
            {"vision": True, "play": self._play, "actions": ["deploy", "none"], "state_schema": "1.2"},
        )


def test_remote_start_fails_when_server_disables_play() -> None:
    source = make_remote_source(_CapabilityClient(play=False))

    with pytest.raises(RemotePlaySourceError, match="does not advertise play support") as excinfo:
        source.start(emulator=None, logger=fight.Logger(timed=False))

    assert "example.invalid" not in str(excinfo.value)
    assert source.capabilities is None


def test_remote_start_stores_advertised_capabilities() -> None:
    source = make_remote_source(_CapabilityClient(play=True))

    source.start(emulator=None, logger=fight.Logger(timed=False))

    assert source.capabilities is not None
    assert source.capabilities["play"] is True
    source.close()


def test_remote_start_tolerates_missing_capabilities() -> None:
    source = make_remote_source(_CapabilityClient(play=None))

    source.start(emulator=None, logger=fight.Logger(timed=False))

    assert source.capabilities is None
    assert source.connected
    source.close()


class _FlakyConnectClient(FakeClient):
    """Fails a scripted number of connects, then behaves like FakeClient."""

    def __init__(self, failures: list[Exception], last_error: str | None) -> None:
        super().__init__()
        self._failures = failures
        self._last_error = last_error
        self.attempts = 0

    def connect(self) -> Capabilities | None:
        self.attempts += 1
        if self._failures:
            raise self._failures.pop(0)
        return super().connect()


@pytest.mark.parametrize("status", ["401", "403"])
def test_remote_auth_failure_is_typed_and_not_retried(
    status: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(remote_module.time, "sleep", lambda _seconds: None)
    client = _FlakyConnectClient(
        [TimeoutError("timed out waiting for hello_ack")],
        f"InvalidStatus: server rejected WebSocket connection: HTTP {status}",
    )
    source = make_remote_source(client, auth_token="secret-key-1234")

    with pytest.raises(RemotePlaySourceAuthError) as excinfo:
        source.start(emulator=None, logger=fight.Logger(timed=False))

    message = str(excinfo.value)
    assert status in message
    assert "API key" in message
    assert client.attempts == 1
    assert "example.invalid" not in message
    assert "secret-key-1234" not in message
    assert "example.invalid" not in caplog.text
    assert "secret-key-1234" not in caplog.text


def test_remote_non_auth_connect_failure_keeps_generic_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_module.time, "sleep", lambda _seconds: None)
    client = _FlakyConnectClient([ConnectionError("refused")], None)
    source = make_remote_source(client)

    with pytest.raises(RemotePlaySourceError) as excinfo:
        source.start(emulator=None, logger=fight.Logger(timed=False))

    assert not isinstance(excinfo.value, RemotePlaySourceAuthError | RemotePlaySourceUpstreamError)
    assert "could not connect" in str(excinfo.value)
    assert client.attempts == 1


def test_remote_retries_transient_connect_failures_then_connects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_module.time, "sleep", lambda _seconds: None)
    client = _FlakyConnectClient(
        [TimeoutError("handshake"), TimeoutError("handshake")],
        "503 no upstreams available",
    )
    source = make_remote_source(client)

    source.start(emulator=None, logger=fight.Logger(timed=False))

    assert client.attempts == 3
    assert source.connected
    source.close()


def test_remote_gives_up_after_three_transient_connect_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_module.time, "sleep", lambda _seconds: None)
    client = _FlakyConnectClient([TimeoutError("handshake")] * 5, "503 no upstreams available")
    source = make_remote_source(client)

    with pytest.raises(RemotePlaySourceUpstreamError, match="retry"):
        source.start(emulator=None, logger=fight.Logger(timed=False))

    assert client.attempts == 3


def test_remote_503_handshake_is_transient_not_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_module.time, "sleep", lambda _seconds: None)
    client = _FlakyConnectClient(
        [TimeoutError("timed out waiting for hello_ack")] * 3,
        "InvalidStatus: server rejected WebSocket connection: HTTP 503",
    )
    source = make_remote_source(client, auth_token="secret-key-1234")

    with pytest.raises(RemotePlaySourceUpstreamError, match="unavailable"):
        source.start(emulator=None, logger=fight.Logger(timed=False))

    assert client.attempts == 3


@pytest.mark.parametrize("text", ["connection reset after 403 retries", "last seq 401"])
def test_remote_unrelated_numerics_are_not_auth_or_transient(
    text: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(remote_module.time, "sleep", lambda _seconds: None)
    client = _FlakyConnectClient([ConnectionError(text)], None)
    source = make_remote_source(client)

    with pytest.raises(RemotePlaySourceError) as excinfo:
        source.start(emulator=None, logger=fight.Logger(timed=False))

    assert not isinstance(excinfo.value, RemotePlaySourceAuthError | RemotePlaySourceUpstreamError)
    assert "could not connect" in str(excinfo.value)
    assert client.attempts == 1


def _transient_error(seq: int) -> DecodedErrorMessage:
    return decoded_error(seq, "upstream_error", "Modal inference failed (503): no upstreams available")


def test_remote_transient_upstream_error_skips_tick_without_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_module.time, "sleep", lambda _seconds: pytest.fail("step must not sleep"))
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [_transient_error(1)]

    assert source.step(frame(), 1, 1.0) is None
    assert source._transient_error_count == 1
    source.close()


def test_remote_third_consecutive_transient_error_raises_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_module.time, "sleep", lambda _seconds: pytest.fail("step must not sleep"))
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    for seq in (1, 2):
        client.messages = [_transient_error(seq)]
        assert source.step(frame(), seq, float(seq)) is None

    client.messages = [_transient_error(3)]

    with pytest.raises(RemotePlaySourceUpstreamError, match="unavailable"):
        source.step(frame(), 3, 3.0)
    source.close()


def test_remote_transient_errors_hand_over_to_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_module.time, "sleep", lambda _seconds: pytest.fail("step must not sleep"))
    monkeypatch.setattr(
        HeuristicPlaySource,
        "step",
        lambda self, frame_bgr, seq, game_s: PlayAction(kind="none", seq=seq, source="heuristic"),
    )
    client = FakeClient()
    source = make_remote_source(client, fallback_enabled=True)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    for seq in (1, 2):
        client.messages = [_transient_error(seq)]
        assert source.step(frame(), seq, float(seq)) is None

    client.messages = [_transient_error(3)]

    action = source.step(frame(), 3, 3.0)
    assert source.using_fallback
    assert action is not None
    assert action.source == "heuristic"
    source.close()


def test_remote_transient_counter_resets_after_an_action(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_module.time, "sleep", lambda _seconds: pytest.fail("step must not sleep"))
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [_transient_error(1)]
    assert source.step(frame(), 1, 1.0) is None

    client.messages = [decoded_play(2, {"type": "deploy", "slot": 0, "xy_px": (11.0, 22.0), "game_s": 2.0})]
    action = source.step(frame(), 2, 2.0)

    assert action is not None
    assert action.seq == 2
    assert source._transient_error_count == 0
    source.close()


@pytest.mark.parametrize("detail", ["rejected frame at 401 px", "rejected frame at 503 px"])
def test_remote_bad_image_with_bare_numerics_still_raises_immediately(
    detail: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(remote_module.time, "sleep", lambda _seconds: pytest.fail("step must not sleep"))
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [decoded_error(1, "bad_image", detail)]

    with pytest.raises(RemotePlaySourceError) as excinfo:
        source.step(frame(), 1, 1.0)

    assert not isinstance(excinfo.value, RemotePlaySourceAuthError | RemotePlaySourceUpstreamError)
    assert "bad_image" in str(excinfo.value)
    source.close()


def test_remote_waits_inside_step_for_matching_reply() -> None:
    client = _DelayedClient(after_drains=3)
    source = make_remote_source(client, reply_wait_s=0.2)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [decoded_play(1, {"type": "deploy", "slot": 0, "xy_px": (11.0, 22.0), "game_s": 1.0})]

    action = source.step(frame(), 1, 1.0)

    assert action is not None
    assert action.seq == 1
    assert client.drains == 4
    source.close()


def test_remote_reply_wait_uses_blocking_wait_without_sleeping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _WaitClient()
    source = make_remote_source(client, reply_wait_s=0.2)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    monkeypatch.setattr(remote_module.time, "sleep", lambda _seconds: pytest.fail("drain must not sleep"))
    timer = threading.Timer(
        0.02,
        lambda: client.push(
            decoded_play(1, {"type": "deploy", "slot": 0, "xy_px": (11.0, 22.0), "game_s": 1.0}),
        ),
    )
    timer.start()

    started = time.monotonic()
    action = source.step(frame(), 1, 1.0)
    elapsed = time.monotonic() - started
    timer.join(timeout=1.0)

    assert action is not None
    assert action.seq == 1
    assert client.wait_timeouts and client.wait_timeouts[0] is not None
    assert client.wait_timeouts[0] > 0
    assert elapsed < 0.2
    source.close()


def test_remote_tracks_reply_late_rate() -> None:
    client = FakeClient()
    source = make_remote_source(client, reply_wait_s=0.2, response_timeout_s=30.0)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    source._sent_at[1] = time.monotonic() - 0.3
    client.messages = [decoded_play(1, {"type": "deploy", "slot": 0, "xy_px": (11.0, 22.0), "game_s": 1.0})]

    action = source.step(frame(), 2, 2.0)

    assert action is not None
    assert source.reply_count == 1
    assert source.reply_late_count == 1
    assert source.reply_late_rate == pytest.approx(1.0)
    source.close()


def test_remote_reply_wait_zero_keeps_non_blocking_drain() -> None:
    client = _DelayedClient(after_drains=1)
    source = make_remote_source(client, reply_wait_s=0.0)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [decoded_play(1, {"type": "deploy", "slot": 0, "xy_px": (11.0, 22.0), "game_s": 1.0})]

    assert source.step(frame(), 1, 1.0) is None
    assert client.drains == 1
    source.close()


def test_remote_null_play_reply_stops_waiting_without_action() -> None:
    client = _DelayedClient(after_drains=3)
    source = make_remote_source(client, reply_wait_s=0.2)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [decoded_play(1, None)]

    assert source.step(frame(), 1, 1.0) is None
    assert client.drains == 4
    source.close()


class _RttClient(FakeClient):
    """Queues every reply ``rtt_s`` after the frame that produced it was sent."""

    def __init__(self, *, rtt_s: float) -> None:
        super().__init__()
        self.rtt_s = rtt_s
        self._due: list[tuple[float, QueuedServerMessage]] = []

    def send_frame(
        self,
        image: bytes,
        *,
        w: int,
        h: int,
        seq: int,
        image_format: str,
        frame_ts: int,
        want: Sequence[Literal["state", "play"]],
        consent_training: bool | None,
    ) -> None:
        super().send_frame(
            image,
            w=w,
            h=h,
            seq=seq,
            image_format=image_format,
            frame_ts=frame_ts,
            want=want,
            consent_training=consent_training,
        )
        play: DecodedPlay = {"type": "deploy", "slot": 0, "xy_px": (11.0, 22.0), "game_s": float(seq)}
        self._due.append((time.monotonic() + self.rtt_s, decoded_play(seq, play)))

    def drain(self) -> list[QueuedServerMessage]:
        now = time.monotonic()
        ready = [message for due, message in self._due if due <= now]
        self._due = [(due, message) for due, message in self._due if due > now]
        return ready


def test_remote_queued_fresh_reply_skips_the_rest_of_the_wait() -> None:
    client = FakeClient()
    source = make_remote_source(client, reply_wait_s=0.2)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    play: DecodedPlay = {"type": "deploy", "slot": 0, "xy_px": (11.0, 22.0), "game_s": 1.0}
    assert source.step(frame(), 1, 1.0) is None
    client.messages = [decoded_play(1, play)]

    started = time.monotonic()
    action = source.step(frame(), 2, 1.3)
    elapsed = time.monotonic() - started

    assert action is not None
    assert action.seq == 1
    # The reply was already queued, so there is nothing to wait for.
    assert elapsed < 0.1
    source.close()


def test_remote_default_pacing_delivers_actions_at_220ms_rtt() -> None:
    client = _RttClient(rtt_s=0.22)
    source = make_remote_source(client, reply_wait_s=remote_module.DEFAULT_REPLY_WAIT_S)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    interval = 1.0 / source.hz

    actions: list[PlayAction] = []
    started = time.monotonic()
    for seq in range(1, 10):
        action = source.step(frame(), seq, seq * interval)
        if action is not None:
            actions.append(action)
        # Pace the ticks like the fight loop at the source's default rate.
        time.sleep(max(0.0, started + seq * interval - time.monotonic()))

    assert actions, "every 220 ms reply was dropped as stale"
    assert [action.seq for action in actions] == sorted(action.seq for action in actions)
    source.close()


def test_remote_real_client_disables_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class _CapturingClient:
        def __init__(self, url: str, **kwargs: object) -> None:
            captured["url"] = url
            captured["kwargs"] = kwargs

    client_module = types.ModuleType("clashnet.client")
    setattr(client_module, "Client", _CapturingClient)  # noqa: B010
    monkeypatch.setitem(sys.modules, "clashnet", types.ModuleType("clashnet"))
    monkeypatch.setitem(sys.modules, "clashnet.client", client_module)
    monkeypatch.setattr(RemotePlaySource, "_ensure_websockets_available", staticmethod(lambda: None))
    monkeypatch.setattr(RemotePlaySource, "_ensure_typed_client_api", staticmethod(lambda client_type: None))
    source = RemotePlaySource("wss://example.invalid/cnp", auth_token="secret-key-1234")

    source._build_client()

    kwargs = cast("dict[str, object]", captured["kwargs"])
    # A battle must not sit inside the client's reconnect backoff/retry loop.
    assert kwargs["reconnect"] is False


def test_remote_real_client_enables_binary_frames_without_deflate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class _CapturingClient:
        def __init__(
            self,
            url: str,
            *,
            binary_frames: bool = False,
            compression: str | None = "deflate",
            **kwargs: object,
        ) -> None:
            captured["url"] = url
            captured["kwargs"] = kwargs
            captured["binary_frames"] = binary_frames
            captured["compression"] = compression

    client_module = types.ModuleType("clashnet.client")
    setattr(client_module, "Client", _CapturingClient)  # noqa: B010
    monkeypatch.setitem(sys.modules, "clashnet", types.ModuleType("clashnet"))
    monkeypatch.setitem(sys.modules, "clashnet.client", client_module)
    monkeypatch.setattr(RemotePlaySource, "_ensure_websockets_available", staticmethod(lambda: None))
    monkeypatch.setattr(RemotePlaySource, "_ensure_typed_client_api", staticmethod(lambda client_type: None))
    source = RemotePlaySource("wss://example.invalid/cnp")

    source._build_client()

    assert captured["binary_frames"] is True
    assert captured["compression"] is None
    kwargs = cast("dict[str, object]", captured["kwargs"])
    assert kwargs["reconnect"] is False


def test_remote_binary_frames_falls_back_to_json_on_old_clashnet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class _OldClient:
        def __init__(self, url: str, **kwargs: object) -> None:
            captured["url"] = url
            captured["kwargs"] = kwargs

    client_module = types.ModuleType("clashnet.client")
    setattr(client_module, "Client", _OldClient)  # noqa: B010
    monkeypatch.setitem(sys.modules, "clashnet", types.ModuleType("clashnet"))
    monkeypatch.setitem(sys.modules, "clashnet.client", client_module)
    monkeypatch.setattr(RemotePlaySource, "_ensure_websockets_available", staticmethod(lambda: None))
    monkeypatch.setattr(RemotePlaySource, "_ensure_typed_client_api", staticmethod(lambda client_type: None))
    source = RemotePlaySource("wss://example.invalid/cnp")

    source._build_client()

    kwargs = cast("dict[str, object]", captured["kwargs"])
    assert "binary_frames" not in kwargs
    assert "compression" not in kwargs


def test_remote_client_factory_receives_paired_binary_transport_options() -> None:
    client = FakeClient()
    captured: dict[str, object] = {}
    source = make_remote_source(client, captured=captured)

    source._build_client()

    kwargs = cast("dict[str, object]", captured["kwargs"])
    assert kwargs["binary_frames"] is True
    assert kwargs["compression"] is None


def test_remote_binary_frames_false_uses_json_transport() -> None:
    client = FakeClient()
    captured: dict[str, object] = {}
    source = make_remote_source(client, captured=captured, binary_frames=False)

    source._build_client()

    kwargs = cast("dict[str, object]", captured["kwargs"])
    assert "binary_frames" not in kwargs
    assert "compression" not in kwargs


def test_remote_handshake_retries_are_bounded_by_connect_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [100.0]
    monkeypatch.setattr(remote_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(remote_module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    class _SlowTransientClient(FakeClient):
        def connect(self) -> Capabilities | None:
            clock[0] += 10.0  # each attempt consumes the whole connect timeout
            raise ConnectionError("upstream 503")

    source = RemotePlaySource(
        "wss://example.invalid/cnp",
        connect_timeout=10.0,
        client_factory=lambda url, **kwargs: _SlowTransientClient(),
    )
    started = clock[0]

    with pytest.raises(RemotePlaySourceUpstreamError):
        source.start(emulator=None, logger=fight.Logger(timed=False))

    # Three 10 s attempts plus backoff would hold the started match for ~30 s.
    assert clock[0] - started < 11.0


def test_remote_handshake_stall_after_two_503s_stays_inside_connect_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two 503s then a stalled third attempt must not multiply the connect budget.

    The transport honours whatever ``connect_timeout`` it is handed, so an
    attempt that stalls burns its whole grant. Re-granting the full timeout to
    every attempt lets 4.5 s + 4.5 s + 10 s reach ~19.75 s on a 10 s budget,
    which a user waiting on a started match cannot tell from a hang.
    """
    clock = [100.0]
    monkeypatch.setattr(remote_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(remote_module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    granted: list[float] = []

    class _TimeoutHonouringClient(FakeClient):
        def connect(self) -> Capabilities | None:
            budget = granted[-1]
            if len(granted) <= 2:
                # A 503 comes back long before the socket could time out.
                clock[0] += min(budget, 4.5)
                raise ConnectionError("upstream 503")
            # The third attempt stalls inside the handshake until its grant runs out.
            clock[0] += budget
            raise TimeoutError("timed out waiting for hello_ack")

    def factory(url: str, **kwargs: object) -> FakeClient:
        granted.append(cast("float", kwargs["connect_timeout"]))
        return _TimeoutHonouringClient()

    connect_timeout = 10.0
    source = RemotePlaySource(
        "wss://example.invalid/cnp",
        connect_timeout=connect_timeout,
        client_factory=factory,
    )
    started = clock[0]

    with pytest.raises(RemotePlaySourceError):
        source.start(emulator=None, logger=fight.Logger(timed=False))

    elapsed = clock[0] - started
    # The two 503s were still retried as transient, so the stall was reached.
    assert len(granted) == 3
    assert elapsed <= connect_timeout + 0.25, f"handshake took {elapsed:.2f} s on a {connect_timeout} s budget"
    # Every attempt drew on the one handshake budget instead of a fresh one.
    assert all(budget > 0 for budget in granted)
    assert granted[0] <= connect_timeout
    assert granted[-1] <= 0.3


class _DisconnectingClient(FakeClient):
    """Reports a dropped socket on the first drain."""

    def drain(self) -> list[QueuedServerMessage]:
        self._connected = False
        return []


def test_remote_surfaces_a_disconnect_without_waiting_out_the_reply_wait() -> None:
    source = make_remote_source(_DisconnectingClient(), reply_wait_s=0.2)
    source.start(emulator=None, logger=fight.Logger(timed=False))

    started = time.monotonic()
    with pytest.raises(RemotePlaySourceError, match="remote play failed"):
        source.step(frame(), 1, 1.0)

    assert time.monotonic() - started < 0.1


def test_remote_times_out_when_every_reply_is_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(remote_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(remote_module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    source = make_remote_source(_RttClient(rtt_s=1.0), reply_wait_s=0.2)
    source.start(emulator=None, logger=fight.Logger(timed=False))

    # A server that stays more than one acceptance window behind must trip the
    # response timeout (and therefore the fallback/error path), not keep the
    # source silently dropping every action forever.
    with pytest.raises(RemotePlaySourceError, match="no usable remote message"):
        for seq in range(1, 400):
            source.step(frame(), seq, seq / 3.0)
            clock[0] += 1.0 / 3.0


def test_remote_none_action() -> None:
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [decoded_play(1, {"type": "none", "game_s": 1.0, "source": "remote-policy"})]

    action = source.step(frame(), 1, 1.0)

    assert action is not None
    assert action.kind == "none"
    assert action.seq == 1
    source.close()


def test_remote_normalized_coordinates_use_play_region() -> None:
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [decoded_play(1, {"type": "deploy", "slot": 0, "xy_norm": (0.5, 0.5), "game_s": 1.0})]

    action = source.step(frame(), 1, 1.0)

    assert action is not None
    x0, y0, x1, y1 = ARENA_PLAY_REGION_LTRB
    expected = clamp_to_playable((round(x0 + 0.5 * (x1 - x0)), round(y0 + 0.5 * (y1 - y0))))
    assert (action.x, action.y) == expected
    source.close()


def test_remote_normalized_corner_clamps_to_playable_region() -> None:
    source = RemotePlaySource("wss://example.invalid/cnp")
    action = source._action_from_play({"type": "deploy", "slot": 0, "xy_norm": (0.0, 0.0), "game_s": 1.0}, 1)

    assert action is not None
    assert (action.x, action.y) == (PLAYABLE_PLAY_REGION_LTRB[0], PLAYABLE_PLAY_REGION_LTRB[1])


def test_remote_ignores_stale_error_but_raises_current_error() -> None:
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))

    assert source._select_action([decoded_error(4, "bad_image", "late")], latest_seq=5, now=time.monotonic()) is None

    assert (
        source._select_action(
            [decoded_error(1, "bad_image", "late")],
            latest_seq=1,
            latest_sent_seq=2,
            now=time.monotonic(),
        )
        is None
    )

    with pytest.raises(RemotePlaySourceError, match="bad_image"):
        source._select_action([decoded_error(5, "bad_image", "now")], latest_seq=5, now=time.monotonic())
    source.close()


@pytest.mark.parametrize(
    ("playable", "slot", "expected"),
    [
        ((True, False, True, False), 2, "deploy"),
        ((True, False, True, False), 1, "none"),
        ((True, False, True, True), 2, "deploy"),
        ((True, False, True, True), 1, "none"),
        ((False, False, False, False), 0, "none"),
    ],
)
def test_remote_respects_playable(playable: tuple[bool, bool, bool, bool], slot: int, expected: str) -> None:
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [
        decoded_play(
            1,
            {"type": "deploy", "slot": slot, "xy_px": (100.0, 200.0), "game_s": 1.0},
            playable=playable,
        ),
    ]

    action = source.step(frame(), 1, 1.0)

    assert action is not None
    assert action.kind == expected
    source.close()


def test_remote_clamps_deploy_coords_to_play_region() -> None:
    source = RemotePlaySource("wss://example.invalid/cnp")
    x0, y0, x1, y1 = PLAYABLE_PLAY_REGION_LTRB

    low_play: DecodedPlay = {"type": "deploy", "slot": 0, "xy_px": (-500.0, -500.0), "game_s": 1.0}
    high_play: DecodedPlay = {"type": "deploy", "slot": 0, "xy_px": (9999.0, 9999.0), "game_s": 2.0}
    low = source._action_from_play(low_play, 1)
    high = source._action_from_play(high_play, 2)

    assert low is not None and (low.x, low.y) == (x0, y0)
    assert high is not None and (high.x, high.y) == (x1, y1)


def test_remote_clamps_stale_after_to_cover_interval_and_reply_wait() -> None:
    clamped = RemotePlaySource("wss://example.invalid/cnp", hz=3.0, stale_after_s=0.01)
    kept = RemotePlaySource("wss://example.invalid/cnp", hz=3.0, stale_after_s=0.8)
    minimum = 1.0 / 3.0 + remote_module.DEFAULT_REPLY_WAIT_S + remote_module._STALE_AFTER_MARGIN_S

    # A reply seen one tick after it was requested must still be inside the window.
    assert clamped.stale_after_s == pytest.approx(minimum)
    assert kept.stale_after_s == pytest.approx(0.8)


def test_remote_clamps_reply_wait_to_one_frame() -> None:
    clamped = RemotePlaySource("wss://example.invalid/cnp", hz=5.0, reply_wait_s=0.5)
    kept = RemotePlaySource("wss://example.invalid/cnp", hz=10.0, reply_wait_s=0.05)

    assert clamped.reply_wait_s == pytest.approx(0.2)
    assert kept.reply_wait_s == pytest.approx(0.05)


def test_decoded_builders_match_upstream_decoder() -> None:
    pytest.importorskip("clashnet")
    import clashnet.decode

    decode = clashnet.decode

    raw_play = {
        "v": "0.1",
        "type": "play",
        "seq": 3,
        "play": {
            "type": "deploy",
            "slot": 2,
            "card": "Hog Rider",
            "xy_px": [212, 410],
            "xy_norm": [0.5, 0.5],
            "game_s": 3,
            "source": "remote-policy",
            "model": {"id": "policy", "version": "2026-07", "ignored": 1},
        },
        "playable": [True, False, True, False],
    }
    expected_play = decoded_play(
        3,
        {
            "type": "deploy",
            "slot": 2,
            "card": "Hog Rider",
            "xy_px": (212.0, 410.0),
            "xy_norm": (0.5, 0.5),
            "game_s": 3.0,
            "source": "remote-policy",
            "model": {"id": "policy", "version": "2026-07"},
        },
        playable=(True, False, True, False),
    )
    assert expected_play == decode.decode_server_message(raw_play)

    raw_slot_indices = {
        "v": "0.1",
        "type": "play",
        "seq": 5,
        "play": {"type": "deploy", "slot": 1, "xy_norm": [0.25, 0.75], "game_s": 2},
        "playable": [0, 2, 3],
    }
    expected_slot_indices = decoded_play(
        5,
        {"type": "deploy", "slot": 1, "xy_norm": (0.25, 0.75), "game_s": 2.0},
        playable=(True, False, True, True),
    )
    assert expected_slot_indices == decode.decode_server_message(raw_slot_indices)

    raw_envelope_model = {
        "v": "0.1",
        "type": "play",
        "seq": 6,
        "play": {"type": "deploy", "slot": 1, "xy_px": [1, 2], "game_s": 1},
        "model": {"id": "policy", "name": "Policy", "version": "2026-10", "ignored": 1},
    }
    expected_envelope_model = decoded_play(
        6,
        {"type": "deploy", "slot": 1, "xy_px": (1.0, 2.0), "game_s": 1.0},
        model={"id": "policy", "name": "Policy", "version": "2026-10"},
    )
    assert expected_envelope_model == decode.decode_server_message(raw_envelope_model)

    raw_error = {"v": "0.1", "type": "error", "seq": 4, "error": {"code": "bad_image", "message": "too dark"}}
    assert decoded_error(4, "bad_image", "too dark") == decode.decode_server_message(raw_error)


def test_remote_consumes_real_decoder_output_end_to_end() -> None:
    pytest.importorskip("clashnet")
    import clashnet.decode

    wire = (
        '{"v":"0.1","type":"play","seq":1,"play":{"type":"deploy","slot":2,'
        '"card":"Hog Rider","xy_px":[212,410],"game_s":3.0,'
        '"model":{"id":"policy","version":"2026-07"}},"playable":[true,false,true,false]}'
    )
    decoded = clashnet.decode.decode_server_message(json.loads(wire))
    assert decoded is not None

    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [cast("QueuedServerMessage", decoded)]

    action = source.step(frame(), 1, 3.0)

    assert action is not None
    assert (action.kind, action.slot, action.x, action.y, action.seq) == ("deploy", 2, 212, 410, 1)
    assert action.card == "Hog Rider"
    assert action.model == {"id": "policy", "version": "2026-07"}
    source.close()


def test_wrong_length_playable_mask_is_omitted_by_decoder_and_bot_deploys() -> None:
    pytest.importorskip("clashnet")
    import clashnet.decode

    decoded = clashnet.decode.decode_server_message(
        {
            "type": "play",
            "seq": 1,
            "play": {"type": "deploy", "slot": 0, "xy_px": [100, 200], "game_s": 1.0},
            "playable": [True, False, True],
        },
    )
    assert decoded is not None
    message = cast("DecodedPlayMessage", decoded)
    assert "playable" not in message

    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [message]

    action = source.step(frame(), 1, 1.0)

    assert action is not None
    assert action.kind == "deploy"
    source.close()


def test_remote_selects_freshest_action_regardless_of_arrival_order() -> None:
    fresh: DecodedPlay = {"type": "deploy", "slot": 0, "xy_px": (11.0, 22.0), "game_s": 2.0}
    older: DecodedPlay = {"type": "deploy", "slot": 1, "xy_px": (33.0, 44.0), "game_s": 1.0}

    for order in ((2, 1), (1, 2)):
        client = FakeClient()
        source = make_remote_source(client)
        source.start(emulator=None, logger=fight.Logger(timed=False))
        client.messages = [decoded_play(seq, fresh if seq == 2 else older) for seq in order]

        action = source.step(frame(), 2, 2.0)

        assert action is not None
        assert action.seq == 2
        assert action.slot == 0
        assert source._last_action_seq == 2
        source.close()


def test_remote_uses_envelope_level_model() -> None:
    envelope_model: ModelInfo = {"id": "envelope-policy", "name": "policy", "version": "2026-08"}
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [
        decoded_play(
            1,
            {"type": "deploy", "slot": 0, "xy_px": (11.0, 22.0), "game_s": 1.0},
            model=envelope_model,
        ),
    ]

    action = source.step(frame(), 1, 1.0)

    assert action is not None
    assert action.model == envelope_model
    source.close()


def test_remote_play_object_model_wins_over_envelope_model() -> None:
    source = RemotePlaySource("wss://example.invalid/cnp")
    play: DecodedPlay = {
        "type": "deploy",
        "slot": 0,
        "xy_px": (11.0, 22.0),
        "game_s": 1.0,
        "model": {"id": "play-policy", "version": "2026-09"},
    }

    action = source._action_from_play(play, 1, envelope_model={"id": "envelope-policy"})

    assert action is not None
    assert action.model == {"id": "play-policy", "version": "2026-09"}


def test_remote_model_is_none_when_neither_source_provides_one() -> None:
    source = RemotePlaySource("wss://example.invalid/cnp")
    play: DecodedPlay = {"type": "deploy", "slot": 0, "xy_px": (11.0, 22.0), "game_s": 1.0}

    action = source._action_from_play(play, 1)

    assert action is not None
    assert action.model is None


@pytest.mark.parametrize(
    ("play", "accepted"),
    [
        ({"type": "deploy", "slot": 4, "xy_px": (100.0, 200.0), "game_s": 1.0}, False),
        ({"type": "deploy", "slot": -1, "xy_px": (100.0, 200.0), "game_s": 1.0}, False),
        ({"type": "deploy", "slot": 2, "game_s": 1.0}, False),
        ({"type": "deploy", "slot": 2, "xy_px": (100.0, 200.0), "game_s": 1.0}, True),
    ],
)
def test_remote_rejects_deploy_with_out_of_range_slot_or_missing_coords(
    play: Mapping[str, object], accepted: bool
) -> None:
    source = RemotePlaySource("wss://example.invalid/cnp")

    action = source._action_from_play(cast("DecodedPlay", play), 1)

    if accepted:
        assert action is not None
        assert action.kind == "deploy"
    else:
        assert action is None


def test_remote_prunes_sent_at_and_a_pruned_seq_is_unknown() -> None:
    source = RemotePlaySource("wss://example.invalid/cnp")
    now = time.monotonic()
    source._latest_seq = 100
    source._sent_at = dict.fromkeys(range(1, 101), now - 10.0)

    source._prune_sent_at()

    assert set(source._sent_at) == set(range(84, 101))
    play: DecodedPlay = {"type": "deploy", "slot": 0, "xy_px": (11.0, 22.0), "game_s": 1.0}
    action = source._select_action(
        [decoded_play(50, play)],
        latest_seq=50,
        latest_sent_seq=50,
        now=now,
    )
    assert action is not None
    assert action.seq == 50


def test_remote_response_timeout_raises_without_fallback() -> None:
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    source._last_message_at = time.monotonic() - source.response_timeout_s - 1.0

    with pytest.raises(RemotePlaySourceError, match="remote play failed"):
        source.step(frame(), 1, 1.0)

    source.close()


def test_remote_response_timeout_hands_over_to_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        HeuristicPlaySource,
        "step",
        lambda self, frame_bgr, seq, game_s: PlayAction(kind="none", seq=seq, source="heuristic"),
    )
    client = FakeClient()
    source = make_remote_source(client, fallback_enabled=True)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    source._last_message_at = time.monotonic() - source.response_timeout_s - 1.0

    action = source.step(frame(), 1, 1.0)

    assert source.using_fallback
    assert action is not None
    assert action.source == "heuristic"
    source.close()


def test_remote_warns_once_when_decoder_dropped_count_increases(caplog: pytest.LogCaptureFixture) -> None:
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [decoded_play(1, {"type": "deploy", "slot": 0, "xy_px": (11.0, 22.0), "game_s": 1.0})]
    client.mark_dropped(2, "play.seq: not an integer")

    with caplog.at_level(logging.WARNING):
        action = source.step(frame(), 1, 1.0)
        source.step(frame(), 2, 1.1)

    assert action is not None
    assert action.seq == 1
    assert source.dropped == 2
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "undecodable" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "play.seq: not an integer" in warnings[0].getMessage()
    source.close()


def test_remote_unknown_type_count_logs_debug_without_warning(caplog: pytest.LogCaptureFixture) -> None:
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.mark_unknown_types(3)
    caplog.clear()

    with caplog.at_level(logging.DEBUG):
        assert source.step(frame(), 1, 1.0) is None

    assert source.unknown_types == 3
    assert not [record for record in caplog.records if record.levelno == logging.WARNING]
    assert any(record.levelno == logging.DEBUG and "unknown type" in record.getMessage() for record in caplog.records)
    source.close()


@pytest.mark.parametrize("want", [("state",), ()])
def test_remote_rejects_want_without_play(want: tuple[Literal["state", "play"], ...]) -> None:
    with pytest.raises(ValueError, match="play"):
        RemotePlaySource("wss://example.invalid/cnp", want=want)


@pytest.mark.parametrize("want", [("play",), ("state", "play")])
def test_remote_accepts_want_with_play(want: tuple[Literal["state", "play"], ...]) -> None:
    source = RemotePlaySource("wss://example.invalid/cnp", want=want)

    assert source.want == want


def test_remote_ability_action() -> None:
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [
        decoded_play(1, {"type": "ability", "card": "Skeleton King", "xy_norm": (0.5, 0.5), "game_s": 1.0}),
    ]

    action = source.step(frame(), 1, 1.0)

    assert action is not None
    assert action.kind == "ability"
    assert action.card == "Skeleton King"
    assert action.x is None
    assert action.y is None
    source.close()


def test_remote_accepts_one_frame_late_action_once() -> None:
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))

    assert source.step(frame(), 1, 1.0) is None
    client.messages = [decoded_play(1, {"type": "deploy", "slot": 0, "xy_px": (11.0, 22.0), "game_s": 1.0})]

    action = source.step(frame(), 2, 1.3)
    assert action is not None
    assert action.seq == 1

    client.messages = [decoded_play(1, {"type": "deploy", "slot": 0, "xy_px": (11.0, 22.0), "game_s": 1.0})]
    assert source.step(frame(), 3, 1.6) is None
    source.close()


def test_remote_drops_stale_seq() -> None:
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))

    source.step(frame(), 5, 5.0)
    client.messages = [decoded_play(4, {"type": "deploy", "slot": 1, "xy_px": (10.0, 20.0), "game_s": 4.0})]

    assert source.step(frame(), 5, 5.0) is None
    source.close()


def test_remote_ignores_future_seq_without_suppressing_later_actions() -> None:
    source = RemotePlaySource("wss://example.invalid/cnp")
    play: DecodedPlay = {"type": "deploy", "slot": 1, "xy_px": (10.0, 20.0), "game_s": 1.0}
    now = time.monotonic()

    assert source._select_action([decoded_play(99, play)], latest_seq=1, latest_sent_seq=1, now=now) is None
    assert source._last_action_seq == -1

    action = source._select_action([decoded_play(1, play)], latest_seq=1, latest_sent_seq=1, now=now)
    assert action is not None
    assert action.seq == 1


def test_remote_accepts_late_reply_for_newest_frame_beyond_stale_after() -> None:
    source = RemotePlaySource("wss://example.invalid/cnp", stale_after_s=0.5)
    now = time.monotonic()
    source._sent_at[6] = now - 5.0

    play: DecodedPlay = {"type": "deploy", "slot": 1, "xy_px": (10.0, 20.0), "game_s": 1.0}
    action = source._select_action(
        [decoded_play(6, play)],
        latest_seq=6,
        now=now,
    )

    assert action is not None
    assert action.seq == 6


def test_remote_drops_previous_frame_reply_beyond_stale_after() -> None:
    source = RemotePlaySource("wss://example.invalid/cnp", stale_after_s=0.5)
    now = time.monotonic()
    source._sent_at[5] = now - 5.0
    source._sent_at[6] = now
    previous: DecodedPlay = {"type": "deploy", "slot": 1, "xy_px": (10.0, 20.0), "game_s": 1.0}
    # The newer reply is unusable (deploy missing coordinates), so the old
    # previous-frame deploy would be selected if stale_after_s did not drop it.
    invalid_newest: DecodedPlay = {"type": "deploy", "slot": 1, "game_s": 2.0}

    action = source._select_action(
        [decoded_play(5, previous), decoded_play(6, invalid_newest)],
        latest_seq=5,
        latest_sent_seq=6,
        now=now,
    )

    assert action is None
    assert source._last_action_seq == -1


def test_remote_late_newest_reply_resets_transient_error_count(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(remote_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(remote_module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    client = FakeClient()
    source = make_remote_source(client, reply_wait_s=0.2, response_timeout_s=30.0)
    source.start(emulator=None, logger=fight.Logger(timed=False))

    client.messages = [_transient_error(1)]
    assert source.step(frame(), 1, 1.0) is None
    clock[0] = 1001.0
    client.messages = [_transient_error(2)]
    assert source.step(frame(), 2, 2.0) is None
    clock[0] = 1002.0
    client.messages = []
    assert source.step(frame(), 3, 3.0) is None
    assert source._transient_error_count == 2

    # Reply for seq 3 arrives on the next tick, > stale_after_s (0.75 s) but
    # well inside response_timeout_s: it must play and reset the error count.
    clock[0] = 1003.0
    client.messages = [decoded_play(3, {"type": "deploy", "slot": 0, "xy_px": (11.0, 22.0), "game_s": 3.0})]
    action = source.step(frame(), 4, 4.0)

    assert action is not None
    assert action.seq == 3
    assert source._transient_error_count == 0
    source.close()


def test_remote_sustained_slow_server_plays_latest_instead_of_erroring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow link that answers on the next tick (> stale_after_s) keeps playing.

    The live loop runs slower than the configured 3 Hz (screencap cost), so an
    ~0.8 s reply lands on the next tick at ~1 s old: beyond stale_after_s=0.75
    but still the newest completed frame's reply inside response_timeout_s.
    """
    clock = [1000.0]
    monkeypatch.setattr(remote_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(remote_module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    source = make_remote_source(_RttClient(rtt_s=0.8), reply_wait_s=0.2, response_timeout_s=2.0)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    started = clock[0]

    actions: list[int] = []
    for seq in range(1, 7):
        clock[0] = max(clock[0], started + (seq - 1) * 1.0)
        action = source.step(frame(), seq, float(seq))
        if action is not None:
            actions.append(action.seq)

    assert actions == [1, 2, 3, 4, 5]
    assert source._transient_error_count == 0
    source.close()


def test_remote_stale_play_dropped_when_current_reply_is_a_transient_error() -> None:
    source = RemotePlaySource("wss://example.invalid/cnp", stale_after_s=0.5)
    now = time.monotonic()
    source._sent_at[5] = now - 5.0
    play: DecodedPlay = {"type": "deploy", "slot": 1, "xy_px": (10.0, 20.0), "game_s": 1.0}

    action = source._select_action(
        [decoded_play(5, play), _transient_error(6)],
        latest_seq=5,
        latest_sent_seq=6,
        now=now,
    )

    assert action is None
    assert source._transient_error_count == 1


def test_remote_duplicate_and_superseded_replies_are_never_acted() -> None:
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    play: DecodedPlay = {"type": "deploy", "slot": 0, "xy_px": (11.0, 22.0), "game_s": 1.0}

    client.messages = [decoded_play(1, play), decoded_play(1, play)]
    action = source.step(frame(), 1, 1.0)
    assert action is not None
    assert action.seq == 1
    assert source._last_action_seq == 1

    client.messages = [decoded_play(1, play)]
    assert source.step(frame(), 2, 2.0) is None

    source._latest_seq = 5
    client.messages = [decoded_play(4, play)]
    assert source.step(frame(), 5, 5.0) is None
    source.close()


@pytest.mark.parametrize("failure", [ConnectionError("socket closed"), TimeoutError("no reply")])
def test_remote_falls_back_to_heuristic(failure: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        HeuristicPlaySource,
        "step",
        lambda self, frame_bgr, seq, game_s: PlayAction(
            kind="deploy",
            slot=1,
            x=50,
            y=60,
            seq=seq,
            source="heuristic",
        ),
    )
    client = FakeClient(fail_on_send=failure)
    source = make_remote_source(client, fallback=HeuristicPlaySource())
    source.start(emulator=None, logger=fight.Logger(timed=False))

    action = source.step(frame(), 1, 1.0)

    assert source.using_fallback
    assert action is not None
    assert (action.kind, action.slot, action.source) == ("deploy", 1, "heuristic")
    assert client.closed
    source.close()


def test_remote_fallback_enabled_defaults_to_heuristic() -> None:
    source = RemotePlaySource("wss://example.invalid/cnp", fallback_enabled=True)

    assert isinstance(source.fallback, HeuristicPlaySource)


def test_remote_raises_without_fallback() -> None:
    client = FakeClient(fail_on_drain=TimeoutError("no reply"))
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))

    with pytest.raises(RemotePlaySourceError, match="remote play failed"):
        source.step(frame(), 1, 1.0)

    source.close()


def test_remote_connect_failure_without_fallback_raises() -> None:
    source = make_remote_source(FakeClient(fail_on_connect=ConnectionError("refused")))
    with pytest.raises(RemotePlaySourceError, match="could not connect"):
        source.start(emulator=None, logger=fight.Logger(timed=False))


def test_remote_missing_optional_dependency_has_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "clashnet", None)
    monkeypatch.delitem(sys.modules, "clashnet.client", raising=False)
    source = RemotePlaySource("wss://example.invalid/cnp")

    with pytest.raises(RemotePlaySourceUnavailableError, match="clashnet"):
        source.start(emulator=None, logger=fight.Logger(timed=False))


def test_remote_stale_clashnet_without_typed_client_api_has_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("clashnet")
    import clashnet.client
    import clashnet.decode

    assert callable(clashnet.decode.decode_server_message)

    class _StaleClient:
        def __init__(self, url: str) -> None:
            self.url = url

    monkeypatch.setattr(clashnet.client, "Client", _StaleClient)
    source = RemotePlaySource("wss://example.invalid/cnp")

    with pytest.raises(RemotePlaySourceUnavailableError, match=r"0\.3"):
        source.start(emulator=None, logger=fight.Logger(timed=False))


def test_remote_rejects_old_clashnet_contract_version(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("clashnet")
    import clashnet.version

    monkeypatch.setattr(clashnet.version, "CONTRACT_VERSION", "0.2.0")
    source = RemotePlaySource("wss://example.invalid/cnp")

    with pytest.raises(RemotePlaySourceUnavailableError, match=r"0\.2\.0"):
        source.start(emulator=None, logger=fight.Logger(timed=False))


def test_remote_availability_helper_is_clean_without_clashnet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "clashnet", None)
    monkeypatch.delitem(sys.modules, "clashnet.version", raising=False)

    assert clashnet_typed_api_available() is False


def test_remote_missing_websockets_with_auth_has_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("clashnet")
    monkeypatch.setitem(sys.modules, "websockets", None)
    source = RemotePlaySource("wss://example.invalid/cnp", auth_token="secret-token")

    with pytest.raises(RemotePlaySourceUnavailableError, match="websockets"):
        source.start(emulator=None, logger=fight.Logger(timed=False))


def test_remote_passes_auth_hello_metadata_and_model_version() -> None:
    client = FakeClient()
    captured: dict[str, object] = {}
    source = make_remote_source(
        client,
        captured=captured,
        auth_token="secret-token",
        hello_metadata={"app": "test-suite"},
        model_version="policy-2026-07",
    )

    source.start(emulator=None, logger=fight.Logger(timed=False))

    kwargs = cast("dict[str, object]", captured["kwargs"])
    assert kwargs["headers"] == {"Authorization": "Bearer secret-token"}
    assert kwargs["hello_metadata"] == {"app": "test-suite"}
    assert kwargs["model_version"] == "policy-2026-07"
    source.close()


def test_encode_frame_rejects_wrong_geometry() -> None:
    with pytest.raises(ValueError, match="419x633"):
        encode_frame_bgr(np.zeros((640, 480, 3), dtype=np.uint8))


def _jpeg_component_sampling(data: bytes) -> list[int]:
    index = 2
    while index + 4 <= len(data):
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker in {0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        length = int.from_bytes(data[index + 2 : index + 4], "big")
        if marker in {0xC0, 0xC1, 0xC2}:
            segment = data[index + 4 : index + 2 + length]
            components = segment[5]
            return [segment[7 + 3 * component] for component in range(components)]
        index += 2 + length
    raise AssertionError("no JPEG SOF marker found")


def test_encode_frame_uses_full_444_chroma_subsampling() -> None:
    data = encode_frame_bgr(frame())

    assert _jpeg_component_sampling(data) == [0x11, 0x11, 0x11]
