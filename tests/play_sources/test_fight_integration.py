"""Offline tests for the fight loop's play-source integration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pyclashbot.bot import fight
from pyclashbot.bot.play_sources import (
    EmulatorProtocol,
    PlayAction,
    PlaySourceError,
)
from tests.play_sources.fakes import Emulator

if TYPE_CHECKING:
    import numpy as np
    import pytest

type _Event = tuple[str, str | int | tuple[int, int] | None]


def test_fight_loop_uses_play_source_and_executes_deploy(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[_Event] = []

    class Source:
        id = "test-remote"
        hz = 3.0
        session_id: str | None = "session-1"
        consent_training: bool | None = False

        def start(
            self,
            *,
            emulator: EmulatorProtocol | None = None,
            logger: fight.Logger | None = None,
            fight_mode: str = "Classic 1v1",
            session_id: str | None = None,
            consent_training: bool | None = None,
        ) -> None:
            events.append(("start", fight_mode))

        def step(self, frame_bgr: np.ndarray, seq: int, game_s: float) -> PlayAction | None:
            events.append(("step", seq))
            if seq == 1:
                return PlayAction(kind="deploy", slot=2, x=100, y=200, seq=seq)
            return None

        def close(self, outcome: str | None = None) -> None:
            events.append(("close", outcome))

    class RecordingEmulator(Emulator):
        def click(self, x: int, y: int) -> None:
            events.append(("click", (x, y)))

    battle_results = iter([True, False])
    monkeypatch.setattr(fight, "check_if_in_battle", lambda emulator: next(battle_results, False))
    monkeypatch.setattr(fight, "check_if_battle_has_ended", lambda emulator: True)
    monkeypatch.setattr(fight, "PLAY_SOURCE_BATTLE_CHECK_INTERVAL_S", 0.0)
    monkeypatch.setattr(fight, "_maybe_start_fight_recording", lambda *args, **kwargs: None)
    monkeypatch.setattr(fight, "stop_fight_capture", lambda *args, **kwargs: None)
    monkeypatch.setattr(fight.time, "sleep", lambda seconds: None)

    assert fight._fight_loop(
        RecordingEmulator(),
        fight.Logger(timed=False),
        recording_flag=False,
        play_source=Source(),
    )

    assert ("start", "Classic 1v1") in events
    assert ("step", 1) in events
    assert ("click", fight.HAND_CARDS_COORDS[2]) in events
    assert ("click", (100, 200)) in events
    assert ("close", None) in events


def test_fight_loop_returns_false_on_play_source_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class Source:
        id = "failing-source"
        hz = 3.0
        session_id: str | None = "session-1"
        consent_training: bool | None = False

        def start(
            self,
            *,
            emulator: EmulatorProtocol | None = None,
            logger: fight.Logger | None = None,
            fight_mode: str = "Classic 1v1",
            session_id: str | None = None,
            consent_training: bool | None = None,
        ) -> None:
            raise PlaySourceError("frame rejected")

        def step(self, frame_bgr: np.ndarray, seq: int, game_s: float) -> PlayAction | None:
            return None

        def close(self, outcome: str | None = None) -> None:
            raise AssertionError("close should not run when start failed")

    monkeypatch.setattr(fight, "_maybe_start_fight_recording", lambda *args, **kwargs: None)
    monkeypatch.setattr(fight, "stop_fight_capture", lambda *args, **kwargs: None)
    monkeypatch.setattr(fight.time, "sleep", lambda seconds: None)

    assert fight._fight_loop(Emulator(), fight.Logger(timed=False), recording_flag=False, play_source=Source()) is False


def test_fight_loop_finishes_recording_when_source_start_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    finished: list[str | None] = []

    class Source:
        id = "failing-source"
        hz = 3.0
        session_id: str | None = "session-1"
        consent_training: bool | None = False

        def start(
            self,
            *,
            emulator: EmulatorProtocol | None = None,
            logger: fight.Logger | None = None,
            fight_mode: str = "Classic 1v1",
            session_id: str | None = None,
            consent_training: bool | None = None,
        ) -> None:
            raise PlaySourceError("connection refused")

        def step(self, frame_bgr: np.ndarray, seq: int, game_s: float) -> PlayAction | None:
            return None

        def close(self, outcome: str | None = None) -> None:
            raise AssertionError("close should not run when start failed")

    monkeypatch.setattr(fight, "_maybe_start_fight_recording", lambda *args, **kwargs: None)
    monkeypatch.setattr(fight, "is_recording", lambda: True)
    monkeypatch.setattr(fight, "finish_fight_recording", finished.append)
    monkeypatch.setattr(fight, "stop_fight_capture", lambda *args, **kwargs: None)
    monkeypatch.setattr(fight.time, "sleep", lambda seconds: None)

    assert fight._fight_loop(Emulator(), fight.Logger(timed=False), recording_flag=True, play_source=Source()) is False
    assert finished == [None]


def test_fight_loop_heuristic_source_occasionally_sends_emote(monkeypatch: pytest.MonkeyPatch) -> None:
    emotes: list[str] = []

    class Source:
        id = "heuristic"
        hz = 3.0
        session_id: str | None = None
        consent_training: bool | None = None

        def start(
            self,
            *,
            emulator: EmulatorProtocol | None = None,
            logger: fight.Logger | None = None,
            fight_mode: str = "Classic 1v1",
            session_id: str | None = None,
            consent_training: bool | None = None,
        ) -> None:
            pass

        def step(self, frame_bgr: np.ndarray, seq: int, game_s: float) -> PlayAction | None:
            if seq == 1:
                return PlayAction(kind="deploy", slot=2, x=100, y=200, seq=seq)
            return None

        def close(self, outcome: str | None = None) -> None:
            pass

    battle_results = iter([True, False])
    monkeypatch.setattr(fight, "check_if_in_battle", lambda emulator: next(battle_results, False))
    monkeypatch.setattr(fight, "check_if_battle_has_ended", lambda emulator: True)
    monkeypatch.setattr(fight, "PLAY_SOURCE_BATTLE_CHECK_INTERVAL_S", 0.0)
    monkeypatch.setattr(fight, "_maybe_start_fight_recording", lambda *args, **kwargs: None)
    monkeypatch.setattr(fight, "stop_fight_capture", lambda *args, **kwargs: None)
    monkeypatch.setattr(fight.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(fight.random, "randint", lambda low, high: 1)
    monkeypatch.setattr(fight, "send_emote", lambda emulator, logger: emotes.append("emote"))

    assert fight._fight_loop(Emulator(), fight.Logger(timed=False), recording_flag=False, play_source=Source())
    assert emotes == ["emote"]


def test_fight_loop_without_source_uses_default_source(monkeypatch: pytest.MonkeyPatch) -> None:
    used: list[str] = []

    class Source:
        id = "heuristic"
        hz = 10.0
        session_id: str | None = None
        consent_training: bool | None = None

        def start(
            self,
            *,
            emulator: EmulatorProtocol | None = None,
            logger: fight.Logger | None = None,
            fight_mode: str = "Classic 1v1",
            session_id: str | None = None,
            consent_training: bool | None = None,
        ) -> None:
            used.append("start")

        def step(self, frame_bgr: np.ndarray, seq: int, game_s: float) -> PlayAction | None:
            used.append("step")
            return None

        def close(self, outcome: str | None = None) -> None:
            used.append("close")

    monkeypatch.setattr(fight, "default_play_source", Source)
    monkeypatch.setattr(fight, "_maybe_start_fight_recording", lambda *args, **kwargs: None)
    monkeypatch.setattr(fight, "check_if_in_battle", lambda emulator: False)
    monkeypatch.setattr(fight, "check_if_battle_has_ended", lambda emulator: True)
    monkeypatch.setattr(fight, "stop_fight_capture", lambda *args, **kwargs: None)
    monkeypatch.setattr(fight.time, "sleep", lambda seconds: None)

    assert fight._fight_loop(None, fight.Logger(timed=False), recording_flag=False) is True
    assert used == ["start", "close"]
