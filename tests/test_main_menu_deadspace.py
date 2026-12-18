"""Offline regression tests for the clash-main deadspace click.

The live main menu moved promotional widgets onto the old left-side deadspace
point. These tests pin the relocated right-middle background coordinate and the
pre-click main-menu re-check that keeps a tap off the menu when it appears
between the loop-top check and the click. No emulator is required.
"""

from __future__ import annotations

import pytest

from pyclashbot.bot import nav
from pyclashbot.bot.coords import CLASH_MAIN_DEADSPACE_COORD
from pyclashbot.utils.logger import Logger

# Safe background region on the current live 419x633 main menu, measured by
# proportion from the 1156x1742 live screenshot: below "New Season!", right of
# the arena/"Catch Up" banner, above the Battle bar, left of the screen edge.
SAFE_DEADSPACE_LTRB = (300, 265, 415, 440)
# Approximate widget boxes on that screenshot; the click must stay outside them.
PROMO_WIDGET_LTRB = [
    (0, 0, 145, 45),  # Claim banner top-left
    (0, 45, 215, 165),  # profile/name plate
    (260, 40, 419, 165),  # top-right buttons + Pass Royale
    (0, 165, 70, 470),  # gift/chest/card-pack left rail
    (310, 170, 419, 260),  # New Season! banner
    (125, 385, 300, 445),  # Catch Up banner
    (60, 440, 385, 555),  # red Battle bar
    (0, 550, 419, 633),  # bottom nav bar
]


class _ClickRecordingEmulator:
    def __init__(self) -> None:
        self.clicks: list[tuple[int, int]] = []

    def click(self, x_coord: int, y_coord: int) -> None:
        self.clicks.append((x_coord, y_coord))


class _NopLogger(Logger):
    """Logger subclass that swallows status/log output for offline tests."""

    def __init__(self) -> None:
        super().__init__(stats=None, timed=False)

    def change_status(self, status: str) -> None:
        self.current_status = status

    def log(self, message: str) -> None:
        pass


def _assert_deadspace_is_safe(xy: tuple[int, int]) -> None:
    x, y = xy
    left, top, right, bottom = SAFE_DEADSPACE_LTRB
    assert left <= x <= right, f"deadspace x={x} outside safe bounds {SAFE_DEADSPACE_LTRB}"
    assert top <= y <= bottom, f"deadspace y={y} outside safe bounds {SAFE_DEADSPACE_LTRB}"
    for w_left, w_top, w_right, w_bottom in PROMO_WIDGET_LTRB:
        assert not (w_left <= x <= w_right and w_top <= y <= w_bottom), (
            f"deadspace {(x, y)} lands on promo widget {(w_left, w_top, w_right, w_bottom)}"
        )


def test_deadspace_constant_is_in_background_region() -> None:
    _assert_deadspace_is_safe(CLASH_MAIN_DEADSPACE_COORD)


def test_wait_for_main_menu_clicks_relocated_deadspace(monkeypatch: pytest.MonkeyPatch) -> None:
    emulator = _ClickRecordingEmulator()
    monkeypatch.setattr(nav.random, "randint", lambda _low, _high: 0)
    monkeypatch.setattr(nav, "check_if_on_clash_main_menu", lambda _emulator: bool(emulator.clicks))
    monkeypatch.setattr(nav, "check_for_trophy_reward_menu", lambda _emulator: False)
    monkeypatch.setattr(nav, "check_if_on_clan_voyage", lambda _emulator: False)
    monkeypatch.setattr(nav.time, "sleep", lambda _seconds: None)

    assert nav.wait_for_clash_main_menu(emulator, _NopLogger()) is True
    assert len(emulator.clicks) == 1
    _assert_deadspace_is_safe(emulator.clicks[0])


def test_wait_for_main_menu_skips_deadspace_when_menu_appears_before_click(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emulator = _ClickRecordingEmulator()
    menu_checks = {"count": 0}

    def _menu_appears_after_loop_top(_emulator: object) -> bool:
        menu_checks["count"] += 1
        return menu_checks["count"] >= 2

    monkeypatch.setattr(nav.random, "randint", lambda _low, _high: 0)
    monkeypatch.setattr(nav, "check_if_on_clash_main_menu", _menu_appears_after_loop_top)
    monkeypatch.setattr(nav, "check_for_trophy_reward_menu", lambda _emulator: False)
    monkeypatch.setattr(nav, "check_if_on_clan_voyage", lambda _emulator: False)
    monkeypatch.setattr(nav.time, "sleep", lambda _seconds: None)

    assert nav.wait_for_clash_main_menu(emulator, _NopLogger()) is True
    assert emulator.clicks == []


def test_get_to_main_after_fight_skips_deadspace_when_menu_appears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emulator = _ClickRecordingEmulator()
    menu_checks = {"count": 0}

    def _menu_appears_after_loop_top(_emulator: object) -> bool:
        menu_checks["count"] += 1
        return menu_checks["count"] >= 2

    monkeypatch.setattr(nav, "check_if_on_clash_main_menu", _menu_appears_after_loop_top)
    monkeypatch.setattr(nav, "check_for_trophy_reward_menu", lambda _emulator: False)
    monkeypatch.setattr(nav, "check_for_reward_choice_screen", lambda _emulator: False)
    monkeypatch.setattr(nav, "find_post_battle_button", lambda _emulator: None)
    monkeypatch.setattr(nav.time, "sleep", lambda _seconds: None)

    assert nav.get_to_main_after_fight(emulator, _NopLogger()) is True
    assert emulator.clicks == []
