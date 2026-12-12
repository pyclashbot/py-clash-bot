"""Offline tests for the fight loop's play-source integration."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from pyclashbot.bot import fight
from pyclashbot.bot.play_sources import (
    EmulatorProtocol,
    PlayAction,
    PlaySourceError,
    RemotePlaySourceAuthError,
    RemotePlaySourceUnavailableError,
)
from tests.play_sources.fakes import Emulator

if TYPE_CHECKING:
    import numpy as np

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


class _RecordingSource:
    """Play source that records each call so tests can assert loop ordering."""

    id = "test-remote"
    hz = 3.0
    session_id: str | None = "session-1"
    consent_training: bool | None = False

    def __init__(self, events: list[_Event], *, deploy: bool = True) -> None:
        self.events = events
        self.deploy = deploy

    def start(
        self,
        *,
        emulator: EmulatorProtocol | None = None,
        logger: fight.Logger | None = None,
        fight_mode: str = "Classic 1v1",
        session_id: str | None = None,
        consent_training: bool | None = None,
    ) -> None:
        self.events.append(("start", fight_mode))

    def step(self, frame_bgr: np.ndarray, seq: int, game_s: float) -> PlayAction | None:
        self.events.append(("step", seq))
        if not self.deploy:
            return None
        return PlayAction(kind="deploy", slot=2, x=100, y=200, seq=seq)

    def close(self, outcome: str | None = None) -> None:
        self.events.append(("close", outcome))


def _fake_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Make fight.time.sleep advance a fake monotonic clock instead of sleeping."""
    clock = [1000.0]
    monkeypatch.setattr(fight.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(fight.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    return clock


def _prepare_fight_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fight, "_maybe_start_fight_recording", lambda *args, **kwargs: None)
    monkeypatch.setattr(fight, "stop_fight_capture", lambda *args, **kwargs: None)


def test_fight_loop_lost_detection_never_clicks_before_recheck(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[_Event] = []
    _fake_clock(monkeypatch)
    _prepare_fight_loop(monkeypatch)

    class RecordingEmulator(Emulator):
        def click(self, x: int, y: int) -> None:
            events.append(("click", (x, y)))

    battle_results = iter([True, False, True, False])
    ended_results = iter([False, True])

    def battle_check(emulator: object) -> bool:
        result = next(battle_results, False)
        events.append(("check", result))
        return result

    monkeypatch.setattr(fight, "check_if_in_battle", battle_check)
    monkeypatch.setattr(fight, "check_if_battle_has_ended", lambda emulator: next(ended_results, True))

    assert fight._fight_loop(
        RecordingEmulator(),
        fight.Logger(timed=False),
        recording_flag=False,
        play_source=_RecordingSource(events),
    )

    lost_index = events.index(("check", False))
    # The very next thing the loop does after a miss is re-check the battle state,
    # and only then may it play again.
    assert events[lost_index + 1] == ("check", True)
    assert events[lost_index + 2][0] == "step"


def test_fight_loop_keeps_rechecking_lost_detection_for_the_full_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[_Event] = []
    clock = _fake_clock(monkeypatch)
    _prepare_fight_loop(monkeypatch)
    start_s = clock[0]

    checks = 0

    def battle_check(emulator: object) -> bool:
        nonlocal checks
        checks += 1
        return False

    monkeypatch.setattr(fight, "check_if_in_battle", battle_check)
    monkeypatch.setattr(fight, "check_if_battle_has_ended", lambda emulator: False)

    assert fight._fight_loop(
        Emulator(),
        fight.Logger(timed=False),
        recording_flag=False,
        play_source=_RecordingSource(events, deploy=False),
    )

    # A single miss must not end the battle; the loop grinds out the old
    # 3 s x 4 (~16 s) retry grace instead of giving up after ~3.5 s.
    assert clock[0] - start_s >= 15.0
    assert checks > 20
    assert not [event for event in events if event[0] == "step"], "played on a non-battle screen"


@pytest.mark.parametrize(
    "error",
    [
        RemotePlaySourceAuthError("the server rejected the remote play credentials (HTTP 401)"),
        RemotePlaySourceUnavailableError("remote play requires the optional 'clashnet' package"),
    ],
)
def test_fight_loop_propagates_permanent_remote_errors(
    error: PlaySourceError,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[_Event] = []
    finished: list[str | None] = []
    logger = fight.Logger(timed=False)
    _prepare_fight_loop(monkeypatch)
    monkeypatch.setattr(fight, "check_if_in_battle", lambda emulator: True)
    monkeypatch.setattr(fight, "is_recording", lambda: True)
    monkeypatch.setattr(fight, "finish_fight_recording", finished.append)
    monkeypatch.setattr(fight.time, "sleep", lambda seconds: None)

    class FatalSource(_RecordingSource):
        def step(self, frame_bgr: np.ndarray, seq: int, game_s: float) -> PlayAction | None:
            raise error

    with pytest.raises(type(error)) as excinfo:
        fight._fight_loop(
            Emulator(),
            logger,
            recording_flag=True,
            play_source=FatalSource(events),
        )

    assert excinfo.value is error
    assert finished == [None]
    assert ("close", None) in events
    # The loop's own status keeps the (already redacted) source message.
    assert "stopped" in logger.current_status
    assert "Fight loop failed" not in logger.current_status
