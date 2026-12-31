"""Live-transport test: a server that dies mid-battle must surface within one tick.

``test_remote.py`` drives ``RemotePlaySource`` through a fake transport. This module
uses the real ``clashnet.client.Client`` against a real ``websockets`` server, so the
library's own ``connected`` / ``ClientNotConnected`` lifecycle is part of what the
assertions cover: after the server dies, ``step()`` must fail on the next tick instead
of returning ``None`` until ``response_timeout_s`` (30 s) elapses.

The module skips when the optional ``remote`` extra is not installed, so bare
``pytest`` stays offline.
"""

from __future__ import annotations

import contextlib
import json
import struct
import threading
import time
from typing import TYPE_CHECKING

import pytest

from pyclashbot.bot.play_sources import (
    DEFAULT_RESPONSE_TIMEOUT_S,
    RemotePlaySource,
    RemotePlaySourceError,
)
from tests.play_sources.fakes import frame

if TYPE_CHECKING:
    import numpy as np
    from websockets.sync.server import Server, ServerConnection

    from pyclashbot.bot.play_sources import EmulatorProtocol, PlayAction
    from pyclashbot.utils.logger import Logger

pytest.importorskip("clashnet.client")
pytest.importorskip("websockets.sync.server")

_HELLO_ACK: dict[str, object] = {
    "v": "0.1",
    "type": "hello_ack",
    "capabilities": {
        "vision": True,
        "play": True,
        "actions": ["deploy", "none", "ability"],
        "state_schema": "1.2",
    },
}


def _play_message(seq: int) -> dict[str, object]:
    """A deploy play the typed decoder and ``RemotePlaySource`` both accept."""
    return {
        "v": "0.1",
        "type": "play",
        "seq": seq,
        "play": {
            "type": "deploy",
            "slot": 0,
            "xy_px": [208, 267],
            "xy_norm": [0.5, 0.5],
            "game_s": 1.0,
            "source": "live-server",
        },
        "playable": [True, True, True, True],
    }


class _CnpServer:
    """A real CNP server that answers hello and every frame, until killed."""

    def __init__(self) -> None:
        from websockets.sync.server import serve

        self._server: Server = serve(self._handle, host="127.0.0.1", port=0)
        self._port: int = self._server.socket.getsockname()[1]
        self._connections: list[ServerConnection] = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self._port}"

    def _handle(self, connection: ServerConnection) -> None:
        with self._lock:
            self._connections.append(connection)
        try:
            # A closed socket is the normal end of a handler; never let it escape.
            with contextlib.suppress(Exception):
                for raw in connection:
                    payload = raw
                    if isinstance(raw, bytes):
                        # Binary frame: uint32 BE header length | JSON header | image.
                        (header_len,) = struct.unpack(">I", raw[:4])
                        payload = raw[4 : 4 + header_len]
                    message = json.loads(payload)
                    if not isinstance(message, dict):
                        continue
                    if message.get("type") == "hello":
                        connection.send(json.dumps(_HELLO_ACK))
                    elif message.get("type") == "frame":
                        connection.send(json.dumps(_play_message(int(message["seq"]))))
        finally:
            with self._lock, contextlib.suppress(ValueError):
                self._connections.remove(connection)

    def kill(self) -> None:
        """Drop the listening socket and every open connection, mid-battle."""
        self._server.shutdown()
        with self._lock:
            connections = list(self._connections)
        for connection in connections:
            with contextlib.suppress(Exception):
                connection.close()
        self._thread.join(timeout=2.0)


class _RecordingFallback:
    """Minimal ``PlaySource`` that records that the source handed over to it."""

    id = "recording-fallback"
    hz = 3.0
    session_id: str | None = None
    consent_training: bool | None = None

    def __init__(self) -> None:
        self.started = False
        self.steps = 0

    def start(
        self,
        *,
        emulator: EmulatorProtocol | None = None,
        logger: Logger | None = None,
        fight_mode: str = "Classic 1v1",
        session_id: str | None = None,
        consent_training: bool | None = None,
    ) -> None:
        self.started = True

    def step(self, frame_bgr: np.ndarray, seq: int, game_s: float) -> PlayAction | None:
        self.steps += 1
        return None

    def close(self, outcome: str | None = None) -> None:
        pass


def test_mid_battle_server_death_reaches_the_caller_within_one_tick() -> None:
    server = _CnpServer()
    source = RemotePlaySource(server.url, response_timeout_s=DEFAULT_RESPONSE_TIMEOUT_S)
    try:
        source.start(emulator=None)
        assert source.connected

        # The battle is live: the first tick gets a real decision from the server.
        action = source.step(frame(), 1, 1.0)
        assert action is not None
        assert action.kind == "deploy"

        server.kill()
        started = time.monotonic()
        with pytest.raises(RemotePlaySourceError, match="remote play failed"):
            source.step(frame(), 2, 1.3)
        elapsed = time.monotonic() - started

        # One tick, not the 30 s response timeout: the disconnect itself is the signal.
        assert elapsed < 1.0, f"disconnect took {elapsed:.2f}s to surface"
        assert not source.connected
    finally:
        source.close()


def test_mid_battle_server_death_hands_over_to_the_fallback_within_one_tick() -> None:
    server = _CnpServer()
    fallback = _RecordingFallback()
    source = RemotePlaySource(
        server.url,
        fallback=fallback,
        response_timeout_s=DEFAULT_RESPONSE_TIMEOUT_S,
    )
    try:
        source.start(emulator=None)
        assert source.step(frame(), 1, 1.0) is not None

        server.kill()
        started = time.monotonic()
        action = source.step(frame(), 2, 1.3)
        elapsed = time.monotonic() - started

        assert action is None
        assert fallback.started
        assert fallback.steps == 1
        assert source.using_fallback
        assert elapsed < 1.0, f"fallback took {elapsed:.2f}s to take over"
    finally:
        source.close()
