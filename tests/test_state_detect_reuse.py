"""Tests for frame reuse in battle/main-menu state detection."""

from __future__ import annotations

import numpy as np

from pyclashbot.bot.state_detect import check_if_in_battle, check_if_on_clash_main_menu


class _CountingEmulator:
    def __init__(self, frame: np.ndarray) -> None:
        self._frame = frame
        self.calls = 0

    def screenshot(self) -> np.ndarray:
        self.calls += 1
        return self._frame


def test_check_if_in_battle_captures_once_internally() -> None:
    emu = _CountingEmulator(np.zeros((633, 419, 3), dtype=np.uint8))
    assert check_if_in_battle(emu) is False
    assert emu.calls == 1


def test_check_if_in_battle_reuses_supplied_frame() -> None:
    frame = np.zeros((633, 419, 3), dtype=np.uint8)
    emu = _CountingEmulator(frame)
    assert check_if_in_battle(emu, image=frame) is False
    assert emu.calls == 0


def test_check_if_on_clash_main_menu_reuses_supplied_frame() -> None:
    frame = np.zeros((633, 419, 3), dtype=np.uint8)
    emu = _CountingEmulator(frame)
    assert check_if_on_clash_main_menu(emu, image=frame) is False
    assert emu.calls == 0
