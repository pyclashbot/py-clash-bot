"""Offline tests for the CNP remote play source.

The tests use a fake transport (the same surface as ``clashnet.client.Client``)
so they need neither a live server nor the optional ``clashnet`` dependency.
"""

from __future__ import annotations

import sys
import time
import types
from typing import TYPE_CHECKING, cast

import numpy as np
import pytest

from pyclashbot.bot import fight
from pyclashbot.bot.coords import ARENA_PLAY_REGION_LTRB, PLAYABLE_PLAY_REGION_LTRB, clamp_to_playable
from pyclashbot.bot.play_sources import (
    FRAME_H,
    FRAME_W,
    HeuristicPlaySource,
    PlayAction,
    PlayPayload,
    RemotePlaySource,
    RemotePlaySourceError,
    RemotePlaySourceUnavailableError,
    encode_frame_bgr,
)
from tests.play_sources.fakes import (
    FakeClient,
    error_envelope,
    frame,
    make_remote_source,
    play_envelope,
    play_message,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pyclashbot.bot.play_sources.remote import _Connection


def test_remote_hello_frame_and_deploy_action():
    client = FakeClient()
    captured: dict[str, object] = {}
    source = make_remote_source(client, captured=captured, consent_training=True)
    source.start(emulator=None, logger=fight.Logger(timed=False))

    assert client.connected
    assert client.hello_ack is not None
    assert client.hello_ack["play"] is True
    assert captured["url"] == "wss://example.invalid/cnp"

    client.messages = [
        play_message(
            1,
            {
                "type": "deploy",
                "slot": 2,
                "card": "Hog Rider",
                "xy_px": [212, 410],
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

    def drain(self) -> list[Mapping[str, object]]:
        self.drains += 1
        if self.remaining > 0:
            self.remaining -= 1
            return []
        return super().drain()


def test_remote_waits_inside_step_for_matching_reply():
    client = _DelayedClient(after_drains=3)
    source = make_remote_source(client, reply_wait_s=0.2)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [play_message(1, {"type": "deploy", "slot": 0, "xy_px": [11, 22], "game_s": 1.0})]

    action = source.step(frame(), 1, 1.0)

    assert action is not None
    assert action.seq == 1
    assert client.drains == 4
    source.close()


def test_remote_reply_wait_zero_keeps_non_blocking_drain():
    client = _DelayedClient(after_drains=1)
    source = make_remote_source(client, reply_wait_s=0.0)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [play_message(1, {"type": "deploy", "slot": 0, "xy_px": [11, 22], "game_s": 1.0})]

    assert source.step(frame(), 1, 1.0) is None
    assert client.drains == 1
    source.close()


def test_remote_none_action():
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [play_message(1, {"type": "none", "game_s": 1.0, "source": "remote-policy"})]

    action = source.step(frame(), 1, 1.0)

    assert action is not None
    assert action.kind == "none"
    assert action.seq == 1
    source.close()


def test_remote_normalized_coordinates_use_play_region():
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [play_message(1, {"type": "deploy", "slot": 0, "xy_norm": [0.5, 0.5], "game_s": 1.0})]

    action = source.step(frame(), 1, 1.0)

    assert action is not None
    x0, y0, x1, y1 = ARENA_PLAY_REGION_LTRB
    expected = clamp_to_playable((round(x0 + 0.5 * (x1 - x0)), round(y0 + 0.5 * (y1 - y0))))
    assert (action.x, action.y) == expected
    source.close()


def test_remote_normalized_corner_clamps_to_playable_region():
    source = RemotePlaySource("wss://example.invalid/cnp")
    action = source._action_from_play({"type": "deploy", "slot": 0, "xy_norm": (0.0, 0.0), "game_s": 1.0}, 1)

    assert action is not None
    assert (action.x, action.y) == (PLAYABLE_PLAY_REGION_LTRB[0], PLAYABLE_PLAY_REGION_LTRB[1])


def test_remote_ignores_stale_error_but_raises_current_error():
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))

    assert source._select_action([error_envelope(4, "bad_image", "late")], latest_seq=5, now=time.monotonic()) is None

    assert (
        source._select_action(
            [error_envelope(1, "bad_image", "late")],
            latest_seq=1,
            latest_sent_seq=2,
            now=time.monotonic(),
        )
        is None
    )

    with pytest.raises(RemotePlaySourceError, match="bad_image"):
        source._select_action([error_envelope(5, "bad_image", "now")], latest_seq=5, now=time.monotonic())
    source.close()


@pytest.mark.parametrize(
    ("playable", "slot", "expected"),
    [
        ([True, False, True, False], 2, "deploy"),
        ([True, False, True, False], 1, "none"),
        ([0, 2, 3], 2, "deploy"),
        ([0, 2, 3], 1, "none"),
        ([], 0, "none"),
    ],
)
def test_remote_respects_playable(playable, slot, expected):
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [
        {
            "v": "0.1",
            "type": "play",
            "seq": 1,
            "play": {"type": "deploy", "slot": slot, "xy_px": [100, 200], "game_s": 1.0},
            "playable": playable,
        },
    ]

    action = source.step(frame(), 1, 1.0)

    assert action is not None
    assert action.kind == expected
    source.close()


def test_remote_clamps_deploy_coords_to_play_region():
    source = RemotePlaySource("wss://example.invalid/cnp")
    x0, y0, x1, y1 = PLAYABLE_PLAY_REGION_LTRB

    low_play: PlayPayload = {"type": "deploy", "slot": 0, "xy_px": (-500.0, -500.0), "game_s": 1.0}
    high_play: PlayPayload = {"type": "deploy", "slot": 0, "xy_px": (9999.0, 9999.0), "game_s": 2.0}
    low = source._action_from_play(low_play, 1)
    high = source._action_from_play(high_play, 2)

    assert low is not None and (low.x, low.y) == (x0, y0)
    assert high is not None and (high.x, high.y) == (x1, y1)


def test_remote_clamps_stale_after_to_one_frame():
    clamped = RemotePlaySource("wss://example.invalid/cnp", hz=3.0, stale_after_s=0.01)
    kept = RemotePlaySource("wss://example.invalid/cnp", hz=3.0, stale_after_s=0.5)

    assert clamped.stale_after_s == pytest.approx(1.0 / 3.0)
    assert kept.stale_after_s == pytest.approx(0.5)


def test_extended_client_injects_auth_header_and_hello_metadata(monkeypatch):
    calls: dict[str, object] = {}

    def fake_connect(url: str, **kwargs: object) -> str:
        calls["url"] = url
        calls["kwargs"] = kwargs
        return "connection"

    fake_client_module = types.SimpleNamespace(connect=fake_connect)
    fake_sync_module = types.SimpleNamespace(client=fake_client_module)
    fake_websockets_module = types.SimpleNamespace(sync=fake_sync_module)
    monkeypatch.setitem(sys.modules, "websockets", fake_websockets_module)
    monkeypatch.setitem(sys.modules, "websockets.sync", fake_sync_module)
    monkeypatch.setitem(sys.modules, "websockets.sync.client", fake_client_module)

    class FakeBaseClient:
        def __init__(self, url: str, *, connect_timeout: float = 10.0) -> None:
            self.url = url
            self.connect_timeout = connect_timeout
            self.sent: list[dict[str, object]] = []

        def _open(self) -> _Connection:
            return "base-connection"

        def _send(self, connection: _Connection, message: Mapping[str, object]) -> None:
            self.sent.append(dict(message))

    source = RemotePlaySource(
        "wss://example.invalid/cnp",
        auth_token="secret-token",
        hello_metadata={"app": "test-suite", "v": "must-not-overwrite", "client": {"ignored": True}},
        model_version="policy-2026-07",
    )
    extended = source._extended_client(FakeBaseClient)
    client = cast("FakeBaseClient", extended("wss://example.invalid/cnp", connect_timeout=7.0))

    assert client._open() == "connection"
    assert calls["url"] == "wss://example.invalid/cnp"
    assert calls["kwargs"] == {
        "max_size": 1 << 20,
        "open_timeout": 7.0,
        "additional_headers": {"Authorization": "Bearer secret-token"},
    }

    client._send(
        "connection",
        {"v": "0.1", "type": "hello", "session_id": "s", "client": {"name": "py-clash-bot"}},
    )
    hello = client.sent[-1]
    assert hello["v"] == "0.1"
    assert hello["app"] == "test-suite"
    assert hello["client"] == {"name": "py-clash-bot", "model_version": "policy-2026-07"}

    client._send("connection", {"v": "0.1", "type": "frame", "seq": 1})
    assert client.sent[-1] == {"v": "0.1", "type": "frame", "seq": 1}


def test_remote_ability_action():
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    client.messages = [
        play_message(1, {"type": "ability", "card": "Skeleton King", "xy_norm": [0.5, 0.5], "game_s": 1.0}),
    ]

    action = source.step(frame(), 1, 1.0)

    assert action is not None
    assert action.kind == "ability"
    assert action.card == "Skeleton King"
    source.close()


def test_remote_accepts_one_frame_late_action_once():
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))

    assert source.step(frame(), 1, 1.0) is None
    client.messages = [play_message(1, {"type": "deploy", "slot": 0, "xy_px": [11, 22], "game_s": 1.0})]

    action = source.step(frame(), 2, 1.3)
    assert action is not None
    assert action.seq == 1

    client.messages = [play_message(1, {"type": "deploy", "slot": 0, "xy_px": [11, 22], "game_s": 1.0})]
    assert source.step(frame(), 3, 1.6) is None
    source.close()


def test_remote_drops_stale_seq():
    client = FakeClient()
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))

    source.step(frame(), 5, 5.0)
    client.messages = [play_message(4, {"type": "deploy", "slot": 1, "xy_px": [10, 20], "game_s": 4.0})]

    assert source.step(frame(), 5, 5.0) is None
    source.close()


def test_remote_ignores_future_seq_without_suppressing_later_actions():
    source = RemotePlaySource("wss://example.invalid/cnp")
    play: PlayPayload = {"type": "deploy", "slot": 1, "xy_px": (10.0, 20.0), "game_s": 1.0}
    now = time.monotonic()

    assert source._select_action([play_envelope(99, play)], latest_seq=1, latest_sent_seq=1, now=now) is None
    assert source._last_action_seq == -1

    action = source._select_action([play_envelope(1, play)], latest_seq=1, latest_sent_seq=1, now=now)
    assert action is not None
    assert action.seq == 1


def test_remote_drops_action_older_than_threshold():
    client = FakeClient()
    source = make_remote_source(client, stale_after_s=0.5)
    source.start(emulator=None, logger=fight.Logger(timed=False))
    source._sent_at[6] = time.monotonic() - 5.0

    play: PlayPayload = {"type": "deploy", "slot": 1, "xy_px": (10.0, 20.0), "game_s": 1.0}
    action = source._select_action(
        [play_envelope(6, play)],
        latest_seq=6,
        now=time.monotonic(),
    )

    assert action is None
    source.close()


@pytest.mark.parametrize("failure", [ConnectionError("socket closed"), TimeoutError("no reply")])
def test_remote_falls_back_to_heuristic(failure, monkeypatch):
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


def test_remote_fallback_enabled_defaults_to_heuristic():
    source = RemotePlaySource("wss://example.invalid/cnp", fallback_enabled=True)

    assert isinstance(source.fallback, HeuristicPlaySource)


def test_remote_raises_without_fallback():
    client = FakeClient(fail_on_drain=TimeoutError("no reply"))
    source = make_remote_source(client)
    source.start(emulator=None, logger=fight.Logger(timed=False))

    with pytest.raises(RemotePlaySourceError, match="remote play failed"):
        source.step(frame(), 1, 1.0)

    source.close()


def test_remote_connect_failure_without_fallback_raises():
    source = make_remote_source(FakeClient(fail_on_connect=ConnectionError("refused")))
    with pytest.raises(RemotePlaySourceError, match="could not connect"):
        source.start(emulator=None, logger=fight.Logger(timed=False))


def test_remote_missing_optional_dependency_has_clear_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "clashnet", None)
    monkeypatch.delitem(sys.modules, "clashnet.client", raising=False)
    source = RemotePlaySource("wss://example.invalid/cnp")

    with pytest.raises(RemotePlaySourceUnavailableError, match="clashnet"):
        source.start(emulator=None, logger=fight.Logger(timed=False))


def test_remote_missing_websockets_with_auth_has_clear_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "websockets", None)
    source = RemotePlaySource("wss://example.invalid/cnp", auth_token="secret-token")

    with pytest.raises(RemotePlaySourceUnavailableError, match="websockets"):
        source.start(emulator=None, logger=fight.Logger(timed=False))


def test_remote_passes_auth_hello_metadata_and_model_version():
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


def test_encode_frame_rejects_wrong_geometry():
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


def test_encode_frame_uses_full_444_chroma_subsampling():
    data = encode_frame_bgr(frame())

    assert _jpeg_component_sampling(data) == [0x11, 0x11, 0x11]
