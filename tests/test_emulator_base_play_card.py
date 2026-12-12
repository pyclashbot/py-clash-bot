"""Offline coverage for the base ``play_card`` card-select -> placement gap."""

from contextlib import contextmanager

from pyclashbot.emulators import base
from pyclashbot.emulators.base import BaseEmulatorController


class _RecordingController(BaseEmulatorController):
    """Records the interaction calls the base class makes; no hardware."""

    _auto_stop_on_del = False

    def __init__(self, events: list[object]) -> None:
        self.events = events

    def click(self, x_coord: int, y_coord: int, clicks: int = 1, interval: float = 0.0) -> None:
        self.events.append(("click", x_coord, y_coord))


class _TappingController(_RecordingController):
    """Overrides the card-play transport context, like the emuctl adapter."""

    @contextmanager
    def card_play(self):
        def tap(x_coord: int, y_coord: int) -> None:
            self.events.append(("tap", x_coord, y_coord))

        yield tap


def test_play_card_clicks_hand_then_play_with_the_gap(monkeypatch) -> None:
    events: list[object] = []
    controller = _RecordingController(events)
    monkeypatch.setattr(base.time, "sleep", lambda seconds: events.append(("sleep", seconds)))

    controller.play_card((100, 200), (150, 320))

    assert events == [("click", 100, 200), ("sleep", base.CARD_TO_PLACEMENT_GAP_S), ("click", 150, 320)]
    assert base.CARD_TO_PLACEMENT_GAP_S == 0.06


def test_play_card_uses_the_card_play_context(monkeypatch) -> None:
    events: list[object] = []
    controller = _TappingController(events)
    monkeypatch.setattr(base.time, "sleep", lambda seconds: events.append(("sleep", seconds)))

    controller.play_card((100, 200), (150, 320))

    assert events == [("tap", 100, 200), ("sleep", base.CARD_TO_PLACEMENT_GAP_S), ("tap", 150, 320)]
