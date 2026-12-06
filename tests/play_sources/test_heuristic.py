"""Offline tests for the built-in heuristic play source."""

from __future__ import annotations

import logging
from collections import deque

import pytest

import pyclashbot.bot.play_sources.heuristic as heuristic
from pyclashbot.bot.play_sources import (
    HeuristicPlaySourceError,
    PlayAction,
    PlaySourceError,
    RemotePlaySourceError,
)
from tests.play_sources.fakes import (
    block_clashnet_import,
    frame,
    started_heuristic,
    stub_heuristic_decision,
)


def test_play_source_error_hierarchy() -> None:
    assert issubclass(HeuristicPlaySourceError, PlaySourceError)
    assert issubclass(RemotePlaySourceError, PlaySourceError)


def test_heuristic_source_default_path_works_without_clashnet(monkeypatch: pytest.MonkeyPatch) -> None:
    block_clashnet_import(monkeypatch)
    stub_heuristic_decision(monkeypatch, offset=0, cards=[2], elixir_ready=True)
    monkeypatch.setattr(heuristic, "get_play_coords_for_card", lambda *args, **kwargs: ("Hog Rider", (212, 410)))

    source = started_heuristic(monkeypatch)
    action = source.step(frame(), 7, 12.0)

    assert action == PlayAction(
        kind="deploy",
        slot=2,
        x=212,
        y=410,
        seq=7,
        card="Hog Rider",
        source="heuristic",
    )
    source.close()


def test_heuristic_source_no_available_cards_is_explicit_none(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_heuristic_decision(monkeypatch, offset=0, cards=[], elixir_ready=True)

    source = started_heuristic(monkeypatch)
    action = source.step(frame(), 3, 1.0)

    assert action is not None
    assert action.kind == "none"
    assert action.seq == 3
    source.close()


def test_heuristic_logs_all_per_play_status_messages(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stub_heuristic_decision(monkeypatch, offset=0, cards=[], elixir_ready=True)

    source = started_heuristic(monkeypatch)
    with caplog.at_level(logging.INFO):
        failed = source.step(frame(), 1, 8.0)
        stub_heuristic_decision(monkeypatch, offset=0, cards=[2], elixir_ready=True)
        monkeypatch.setattr(heuristic, "get_play_coords_for_card", lambda *args, **kwargs: ("Hog Rider", (212, 410)))
        played = source.step(frame(), 2, 9.0)

    assert failed is not None and failed.kind == "none"
    assert played is not None and played.kind == "deploy"
    for message in (
        "Looking at which cards are available",
        "These cards are available",
        "Choosing this card index",
        "Calculated play for",
        "Made the play",
        "Failed to play a card",
    ):
        assert message in caplog.text
    source.close()


def test_heuristic_logs_failure_when_play_coordinates_are_missing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stub_heuristic_decision(monkeypatch, offset=0, cards=[2], elixir_ready=True)
    monkeypatch.setattr(heuristic, "get_play_coords_for_card", lambda *args, **kwargs: ("Hog Rider", None))

    source = started_heuristic(monkeypatch)
    with caplog.at_level(logging.INFO):
        action = source.step(frame(), 1, 9.0)

    assert action is not None and action.kind == "none"
    assert "Failed to play a card" in caplog.text
    source.close()


def test_heuristic_source_uses_phase_elixir_target(monkeypatch: pytest.MonkeyPatch) -> None:
    targets: list[int] = []
    phases: list[str] = []
    stub_heuristic_decision(monkeypatch, offset=0, cards=[0], elixir_ready=True)
    monkeypatch.setattr(heuristic, "select_elixir_amount", lambda phase: phases.append(phase) or 6)
    monkeypatch.setattr(heuristic, "count_elixir", lambda emulator, target: targets.append(target) or True)

    source = started_heuristic(monkeypatch)
    source.step(frame(), 1, 10.0)  # single phase (7-90s)
    source.step(frame(), 2, 100.0)  # double phase (90-200s)
    source.step(frame(), 3, 250.0)  # triple phase (200s+)

    assert phases == ["single", "double", "triple"]
    assert targets == [6, 6, 6]
    source.close()


@pytest.mark.parametrize(
    ("fight_mode", "game_s", "offset", "cards", "expected"),
    [
        # 1v1 single phase: wait threshold 6000 needs four cards, play threshold 9000 needs one.
        ("Classic 1v1", 30.0, 6500, [0, 1], "none"),
        ("Classic 1v1", 30.0, 6500, [0, 1, 2, 3], "deploy"),
        ("Classic 1v1", 30.0, 9500, [0], "deploy"),
        # 2v2 double phase waits for 8000 (vs 7000 in 1v1).
        ("Classic 1v1", 120.0, 7500, [0, 1, 2, 3], "deploy"),
        ("Classic 2v2", 120.0, 7500, [0, 1, 2, 3], "none"),
        ("Classic 2v2", 120.0, 8500, [0, 1, 2, 3], "deploy"),
    ],
)
def test_heuristic_respects_phase_elixir_thresholds(
    monkeypatch: pytest.MonkeyPatch, fight_mode: str, game_s: float, offset: int, cards: list[int], expected: str
) -> None:
    stub_heuristic_decision(monkeypatch, offset=offset, cards=cards)

    source = started_heuristic(monkeypatch, fight_mode=fight_mode)
    action = source.step(frame(), 1, game_s)

    assert action is not None
    assert action.kind == expected
    source.close()


def test_heuristic_raises_after_elixir_wait_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_heuristic_decision(monkeypatch, offset=0, cards=[0])

    source = started_heuristic(monkeypatch)
    assert source.step(frame(), 1, 10.0) is not None
    with pytest.raises(HeuristicPlaySourceError, match="elixir"):
        source.step(frame(), 2, 10.0 + heuristic.ELIXIR_WAIT_TIMEOUT + 1.0)
    source.close()


def test_heuristic_ready_elixir_plays_without_waiting_for_thresholds(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_heuristic_decision(monkeypatch, offset=0, cards=[1], elixir_ready=True)
    monkeypatch.setattr(heuristic, "switch_side", lambda: pytest.fail("switch_side should not run"))

    source = started_heuristic(monkeypatch)
    action = source.step(frame(), 1, 30.0)

    assert action is not None
    assert action.kind == "deploy"
    source.close()


def test_heuristic_selects_card_and_uses_play_coords(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, float]] = []
    stub_heuristic_decision(monkeypatch, offset=0, cards=[1, 3], elixir_ready=True)
    monkeypatch.setattr(heuristic, "select_card_index", lambda indices, history: 3)
    monkeypatch.setattr(
        heuristic,
        "get_play_coords_for_card",
        lambda emulator, logger, card_index, elapsed_time=0: (
            calls.append((card_index, elapsed_time)) or "Hog Rider",
            (212, 410),
        ),
    )

    source = started_heuristic(monkeypatch)
    action = source.step(frame(), 7, 12.5)

    assert calls == [(3, 12.5)]
    assert action == PlayAction(
        kind="deploy",
        slot=3,
        x=212,
        y=410,
        seq=7,
        card="Hog Rider",
        source="heuristic",
    )
    assert list(source._last_three_cards) == [3]
    source.close()


def test_card_selection_rotates_three_card_history(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(heuristic.random, "choice", lambda options: next(iter(options)))

    assert heuristic.select_card_index([0, 1, 2, 3], deque([0, 1, 2], maxlen=3)) == 3
    assert heuristic.select_card_index([1, 2], deque([1, 2], maxlen=3)) == 1
    assert heuristic.select_card_index([1, 2], deque([1, 2, 1], maxlen=3)) == 2
