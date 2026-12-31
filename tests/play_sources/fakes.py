"""Shared typed fakes and helpers for the play-source tests."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Literal, TypedDict, cast

import numpy as np

import pyclashbot.bot.play_sources.heuristic as heuristic
from pyclashbot.bot import fight
from pyclashbot.bot.play_sources import (
    DEFAULT_HZ,
    DEFAULT_RESPONSE_TIMEOUT_S,
    DEFAULT_STALE_AFTER_S,
    FRAME_H,
    FRAME_W,
    HeuristicPlaySource,
    PlaySource,
    RemotePlaySource,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    import pytest
    from clashnet.decode import (
        DecodedErrorMessage,
        DecodedPlay,
        DecodedPlayMessage,
        ModelInfo,
        PlayableMask,
        QueuedServerMessage,
    )
    from clashnet.types import Capabilities


class SentFrame(TypedDict):
    w: int
    h: int
    seq: int
    image_format: str
    frame_ts: int
    want: Sequence[Literal["state", "play"]]
    consent_training: bool | None


class FakeClient:
    """Minimal stand-in for ``clashnet.client.Client``."""

    def __init__(
        self,
        *,
        fail_on_connect: Exception | None = None,
        fail_on_send: Exception | None = None,
        fail_on_drain: Exception | None = None,
    ) -> None:
        self._connected = False
        self.hello_ack: dict[str, object] | None = None
        self.frames: list[tuple[bytes, SentFrame]] = []
        self.messages: list[QueuedServerMessage] = []
        self._dropped = 0
        self._unknown_types = 0
        self._last_drop_reason: str | None = None
        self._last_error: str | None = None
        self.fail_on_connect = fail_on_connect
        self.fail_on_send = fail_on_send
        self.fail_on_drain = fail_on_drain
        self.closed = False

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def dropped(self) -> int:
        return self._dropped

    @property
    def unknown_types(self) -> int:
        return self._unknown_types

    @property
    def last_drop_reason(self) -> str | None:
        return self._last_drop_reason

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def mark_last_error(self, text: str | None) -> None:
        self._last_error = text

    def mark_dropped(self, count: int = 1, reason: str | None = None) -> None:
        self._dropped = count
        self._last_drop_reason = reason

    def mark_unknown_types(self, count: int = 1) -> None:
        self._unknown_types = count

    def connect(self) -> Capabilities | None:
        if self.fail_on_connect is not None:
            raise self.fail_on_connect
        self._connected = True
        self.hello_ack = {
            "vision": True,
            "play": True,
            "actions": ["deploy", "none", "ability"],
            "state_schema": "1.1",
        }
        return cast("Capabilities", self.hello_ack)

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
        if self.fail_on_send is not None:
            raise self.fail_on_send
        self.frames.append(
            (
                image,
                {
                    "w": w,
                    "h": h,
                    "seq": seq,
                    "image_format": image_format,
                    "frame_ts": frame_ts,
                    "want": want,
                    "consent_training": consent_training,
                },
            ),
        )

    def drain(self) -> list[QueuedServerMessage]:
        if self.fail_on_drain is not None:
            raise self.fail_on_drain
        messages = self.messages
        self.messages = []
        return messages

    def close(self) -> None:
        self._connected = False
        self.closed = True


def make_client_factory(
    client: FakeClient,
    captured: dict[str, object] | None = None,
) -> Callable[..., FakeClient]:
    def make(url: str, **kwargs: object) -> FakeClient:
        if captured is not None:
            captured["url"] = url
            captured["kwargs"] = kwargs
        return client

    return make


def make_remote_source(
    client: FakeClient,
    *,
    captured: dict[str, object] | None = None,
    fallback: PlaySource | None = None,
    fallback_enabled: bool = False,
    consent_training: bool = False,
    auth_token: str | None = None,
    hello_metadata: dict[str, object] | None = None,
    model_version: str | None = None,
    stale_after_s: float = DEFAULT_STALE_AFTER_S,
    response_timeout_s: float = DEFAULT_RESPONSE_TIMEOUT_S,
    hz: float = DEFAULT_HZ,
    reply_wait_s: float = 0.0,
    binary_frames: bool = True,
) -> RemotePlaySource:
    return RemotePlaySource(
        "wss://example.invalid/cnp",
        client_factory=make_client_factory(client, captured),
        fallback=fallback,
        fallback_enabled=fallback_enabled,
        consent_training=consent_training,
        auth_token=auth_token,
        hello_metadata=hello_metadata,
        model_version=model_version,
        stale_after_s=stale_after_s,
        response_timeout_s=response_timeout_s,
        hz=hz,
        reply_wait_s=reply_wait_s,
        binary_frames=binary_frames,
    )


def frame() -> np.ndarray:
    return np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)


class Emulator:
    def screenshot(self) -> np.ndarray:
        return frame()

    def click(self, x: int, y: int) -> None:
        pass


def decoded_play(
    seq: int,
    play: Mapping[str, object] | None,
    playable: PlayableMask | None = None,
    model: ModelInfo | None = None,
) -> DecodedPlayMessage:
    """Build a decoded ``play`` message, the shape ``clashnet.decode`` emits.

    ``playable`` is the canonical 4-bool tuple. ``play=None`` models a valid
    ``play: null`` envelope (contract §4.2). ``model`` is the envelope-level
    model identity.
    """
    message = cast(
        "DecodedPlayMessage",
        {"type": "play", "seq": seq, "play": cast("DecodedPlay | None", play)},
    )
    if playable is not None:
        message["playable"] = playable
    if model is not None:
        message["model"] = model
    return message


def decoded_error(seq: int, code: str, message: str) -> DecodedErrorMessage:
    """Build a decoded ``error`` message."""
    return cast(
        "DecodedErrorMessage",
        {"type": "error", "seq": seq, "error": {"code": code, "message": message}},
    )


def started_heuristic(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fight_mode: str = "Classic 1v1",
) -> HeuristicPlaySource:
    monkeypatch.setattr(heuristic, "create_default_bridge_iar", lambda emulator: None)
    source = HeuristicPlaySource()
    source.start(emulator=Emulator(), logger=fight.Logger(timed=False), fight_mode=fight_mode)
    return source


def stub_heuristic_decision(
    monkeypatch: pytest.MonkeyPatch,
    *,
    offset: float,
    cards: list[int],
    elixir_ready: bool = False,
) -> None:
    monkeypatch.setattr(heuristic, "select_elixir_amount", lambda phase: 4)
    monkeypatch.setattr(heuristic, "count_elixir", lambda emulator, target: elixir_ready)
    monkeypatch.setattr(heuristic, "check_which_cards_are_available", lambda emulator, check_side=False: cards)
    monkeypatch.setattr(heuristic, "switch_side", lambda: (offset, "left"))
    monkeypatch.setattr(
        heuristic,
        "get_play_coords_for_card",
        lambda emulator, logger, card_index, elapsed_time=0: ("Knight", (100, 200)),
    )


def block_clashnet_import(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "clashnet", None)
    monkeypatch.delitem(sys.modules, "clashnet.client", raising=False)
