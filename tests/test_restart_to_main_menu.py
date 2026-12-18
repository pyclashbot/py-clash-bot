"""Offline tests for bot-owned main-menu waiting after an emulator restart."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from pyclashbot.bot import nav
from pyclashbot.emulators.base import EmulatorNotReadyError

EMULATOR_DIR = Path(__file__).resolve().parents[1] / "pyclashbot" / "emulators"


class _FakeEmulator:
    def __init__(self) -> None:
        self.restarts = 0

    def restart(self) -> bool:
        self.restarts += 1
        return True


def test_restart_helper_restarts_then_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, object, object]] = []
    emulator = _FakeEmulator()
    logger = object()

    def _wait(emu: object, log: object) -> bool:
        events.append(("wait", emu, log))
        return True

    monkeypatch.setattr(nav, "wait_for_clash_main_menu", _wait)

    assert nav.restart_emulator_to_main_menu(emulator, logger) is None  # ty: ignore[invalid-argument-type]
    assert emulator.restarts == 1
    assert events == [("wait", emulator, logger)]


def test_restart_helper_raises_when_main_menu_wait_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    emulator = _FakeEmulator()
    monkeypatch.setattr(nav, "wait_for_clash_main_menu", lambda _emu, _log: False)

    with pytest.raises(EmulatorNotReadyError, match="timed out waiting for the Clash Royale main menu after restart"):
        nav.restart_emulator_to_main_menu(emulator, object())  # ty: ignore[invalid-argument-type]

    assert emulator.restarts == 1


def test_emulators_do_not_own_main_menu_deadspace() -> None:
    offenders: list[str] = []
    for path in sorted(EMULATOR_DIR.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        if re.search(r"click\(\s*35\s*,\s*405\s*\)", source):
            offenders.append(f"{path.name}: click(35, 405)")
        if "CLASH_MAIN_DEADSPACE_COORD" in source:
            offenders.append(f"{path.name}: references CLASH_MAIN_DEADSPACE_COORD")

    assert not offenders, "emulators must not own bot deadspace/popup handling:\n" + "\n".join(offenders)
