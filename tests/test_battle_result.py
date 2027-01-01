"""Battle-result recording from the post-battle banner, with a per-fight latch."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from pyclashbot.bot import fight
from pyclashbot.bot.state_detect import read_post_battle_crown_score
from pyclashbot.utils.logger import Logger

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures"


def _load_bgr(name: str) -> np.ndarray:
    rgb = np.array(Image.open(FIXTURES / name).convert("RGB"))
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)


class _FrameEmulator:
    def __init__(self, image: np.ndarray | None = None) -> None:
        self.image = np.zeros((633, 419, 3), dtype=np.uint8) if image is None else image
        self.clicks: list[tuple[int, int]] = []

    def screenshot(self) -> np.ndarray:
        return self.image

    def click(self, x: int, y: int) -> None:
        self.clicks.append((x, y))


@pytest.fixture(autouse=True)
def _reset_result_latch():
    fight.reset_battle_result_latch()
    yield
    fight.reset_battle_result_latch()


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fight.time, "sleep", lambda _seconds: None)


def _logger() -> Logger:
    return Logger(stats=None, timed=False)


def test_crown_score_win_fixture() -> None:
    assert read_post_battle_crown_score(_FrameEmulator(_load_bgr("post_battle_win.png"))) == (3, 1)


def test_crown_score_loss_fixture() -> None:
    assert read_post_battle_crown_score(_FrameEmulator(_load_bgr("post_battle_loss.png"))) == (0, 3)


@pytest.mark.parametrize("name", ["fresh_main_menu.png", "main_menu_live.png", "main_menu_live2.png"])
def test_main_menu_has_no_crown_score(name: str) -> None:
    assert read_post_battle_crown_score(_FrameEmulator(_load_bgr(name))) is None


def test_end_fight_already_on_main_menu_uses_battle_log(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = _logger()
    emulator = _FrameEmulator(_load_bgr("main_menu_live.png"))
    monkeypatch.setattr(fight, "get_to_activity_log", lambda *args, **kwargs: "good")
    monkeypatch.setattr(fight, "check_pixels_for_win_in_battle_log", lambda _emulator: True)

    assert fight.end_fight_state(emulator, logger, False, False) is True
    assert (logger.wins, logger.losses) == (1, 0)


def test_record_battle_result_is_idempotent() -> None:
    logger = _logger()
    assert fight.record_battle_result(logger, True, crowns=(3, 1)) is True
    assert fight.record_battle_result(logger, False, crowns=(0, 3)) is False
    assert (logger.wins, logger.losses) == (1, 0)
    assert (logger.friendly_crowns, logger.enemy_crowns) == (3, 1)


def test_record_battle_result_persists_crowns_in_stats() -> None:
    logger = _logger()
    fight.record_battle_result(logger, True, crowns=(3, 1))
    stats = logger.get_stats()
    assert stats is not None
    assert (stats["friendly_crowns"], stats["enemy_crowns"]) == (3, 1)


def test_record_battle_result_skips_crowns_when_not_tracking() -> None:
    logger = _logger()
    fight.record_battle_result(logger, True, track=False, crowns=(3, 1))
    assert (logger.wins, logger.losses) == (0, 0)
    assert (logger.friendly_crowns, logger.enemy_crowns) == (0, 0)


def test_end_fight_survives_nav_failure_after_early_result(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = _logger()
    emulator = _FrameEmulator(_load_bgr("post_battle_loss.png"))

    def _exit(*args: object, **kwargs: object) -> None:
        raise SystemExit(1)

    monkeypatch.setattr(fight, "get_to_main_after_fight", _exit)

    with pytest.raises(SystemExit):
        fight.end_fight_state(emulator, logger, False, False)

    assert (logger.wins, logger.losses) == (0, 1)
    assert (logger.friendly_crowns, logger.enemy_crowns) == (0, 3)


def test_end_fight_double_call_counts_once(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = _logger()
    emulator = _FrameEmulator(_load_bgr("post_battle_win.png"))
    monkeypatch.setattr(fight, "get_to_main_after_fight", lambda *args: True)
    monkeypatch.setattr(fight, "check_if_previous_game_was_win", lambda *args, **kwargs: True)

    assert fight.end_fight_state(emulator, logger, False, False) is True
    assert fight.end_fight_state(emulator, logger, False, False) is True
    assert (logger.wins, logger.losses) == (1, 0)
    assert (logger.friendly_crowns, logger.enemy_crowns) == (3, 1)


def test_restart_adds_neither(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = _logger()
    emulator = _FrameEmulator()
    monkeypatch.setattr(fight, "read_post_battle_crown_score", lambda _emulator: None)
    monkeypatch.setattr(fight, "get_to_main_after_fight", lambda *args: True)
    monkeypatch.setattr(fight, "check_if_previous_game_was_win", lambda *args, **kwargs: "restart")

    assert fight.end_fight_state(emulator, logger, False, False) is False
    assert (logger.wins, logger.losses) == (0, 0)


def test_battle_log_fallback_records_when_no_early_result(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = _logger()
    emulator = _FrameEmulator()
    monkeypatch.setattr(fight, "wait_for_clash_main_menu", lambda *args, **kwargs: True)
    monkeypatch.setattr(fight, "get_to_activity_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(fight, "check_pixels_for_win_in_battle_log", lambda _emulator: True)

    assert fight.check_if_previous_game_was_win(emulator, logger) is True
    assert (logger.wins, logger.losses) == (1, 0)


def test_end_fight_records_loss_crowns_once(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = _logger()
    emulator = _FrameEmulator(_load_bgr("post_battle_loss.png"))
    monkeypatch.setattr(fight, "get_to_main_after_fight", lambda *args: True)
    monkeypatch.setattr(fight, "check_if_previous_game_was_win", lambda *args, **kwargs: False)

    assert fight.end_fight_state(emulator, logger, False, False) is True
    assert (logger.wins, logger.losses) == (0, 1)
    assert (logger.friendly_crowns, logger.enemy_crowns) == (0, 3)


def test_shutdown_outcome_is_none_before_fight() -> None:
    assert fight.shutdown_battle_outcome() is None


def test_shutdown_outcome_reports_result_not_observed_mid_fight() -> None:
    fight.mark_fight_started()
    assert fight.shutdown_battle_outcome() == "result_not_observed"


def test_shutdown_outcome_reports_settled_result() -> None:
    logger = _logger()
    fight.mark_fight_started()
    fight.record_battle_result(logger, True, crowns=(3, 1))
    assert fight.shutdown_battle_outcome() == "win"


def test_sigterm_during_fight_loop_leaves_result_not_observed(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = _logger()
    emulator = _FrameEmulator()
    monkeypatch.setattr(fight, "wait_for_battle_start", lambda *args, **kwargs: True)

    def _interrupt(*args: object, **kwargs: object) -> bool:
        raise SystemExit(143)

    monkeypatch.setattr(fight, "_fight_loop", _interrupt)

    with pytest.raises(SystemExit):
        fight.do_fight_state(emulator, logger, False, "Classic 1v1")

    assert fight.shutdown_battle_outcome() == "result_not_observed"


def _run_worker_with_signal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, on_loop) -> dict | None:
    from multiprocessing import Event, Queue

    from pyclashbot.bot import worker as worker_module
    from pyclashbot.utils.logger import drain_stats_queue

    stats_queue: Queue = Queue()
    worker = worker_module.WorkerProcess({}, stats_queue, Event(), str(tmp_path / "worker.log"))
    monkeypatch.setattr(worker, "_setup_emulator", lambda *args: object())

    def _loop(_emulator, _jobs, logger) -> bool:
        on_loop(logger)
        worker_module.WorkerProcess._exit_on_signal(15, None)
        return True

    monkeypatch.setattr(worker, "_run_bot_loop", _loop)

    with pytest.raises(SystemExit) as excinfo:
        worker.run()

    assert excinfo.value.code == 143
    return drain_stats_queue(stats_queue)


def test_worker_early_sigterm_emits_no_battle_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = _run_worker_with_signal(monkeypatch, tmp_path, lambda _logger: None)
    out = capsys.readouterr().out
    assert "[battle-result]" not in out
    assert snapshot is not None
    assert snapshot["current_status"] == "Bot stopped"


def test_worker_sigterm_mid_fight_emits_result_not_observed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = _run_worker_with_signal(monkeypatch, tmp_path, lambda _logger: fight.mark_fight_started())
    out = capsys.readouterr().out
    assert '[battle-result] {"type": "battle_result", "outcome": "result_not_observed"}' in out
    assert snapshot is not None
    assert (snapshot["wins"], snapshot["losses"]) == (0, 0)


def test_worker_sigterm_after_settled_result_emits_win(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _settle(logger) -> None:
        fight.mark_fight_started()
        fight.record_battle_result(logger, True, crowns=(3, 1))

    snapshot = _run_worker_with_signal(monkeypatch, tmp_path, _settle)
    out = capsys.readouterr().out
    assert '[battle-result] {"type": "battle_result", "outcome": "win"}' in out
    assert snapshot is not None
    assert snapshot["wins"] == 1
    assert (snapshot["friendly_crowns"], snapshot["enemy_crowns"]) == (3, 1)
