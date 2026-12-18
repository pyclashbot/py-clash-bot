"""Offline coverage for BlueStacks Air's process scoping (ROY-217).

Air boots its one configured instance from a bare app launch (``open -a``) as
well as from our ``--instance <internal>`` launch. The live process must count
as this instance for both liveness and stop; the old ``pgrep -fl BlueStacks``
stdout substring and ``pkill -f "BlueStacks.*<internal>"`` matched neither.
No emulator and no real BlueStacks.app: subprocess seams are faked.
"""

from __future__ import annotations

import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

from pyclashbot.emulators import bluestacks
from pyclashbot.emulators.base import EmulatorNotReadyError

PLAYER = "/Applications/BlueStacks.app/Contents/MacOS/BlueStacks"
PATTERN = bluestacks.BlueStacksEmulatorController._instance_process_pattern(PLAYER, "Tiramisu64")


class _Logger:
    def __init__(self) -> None:
        self.statuses: list[str] = []

    def change_status(self, status: str) -> None:
        self.statuses.append(status)


def _controller() -> bluestacks.BlueStacksEmulatorController:
    controller = object.__new__(bluestacks.BlueStacksEmulatorController)
    controller._auto_stop_on_del = False  # real __init__ sets this; GC must not re-stop
    controller.logger = _Logger()
    controller.internal_name = "Tiramisu64"
    controller.emulator_executable_path = PLAYER
    return controller


def test_process_pattern_accepts_bare_and_instance_launches_only() -> None:
    def matches(cmdline: str) -> bool:
        return re.search(PATTERN, cmdline) is not None

    assert matches(PLAYER)
    assert matches(f"{PLAYER} --instance Tiramisu64")
    assert matches(f"{PLAYER} --instance Tiramisu64 --restarted")
    assert not matches(f"{PLAYER} --instance Tiramisu642")
    assert not matches(f"{PLAYER} --instance Pie64")
    assert not matches("/Applications/BlueStacks Desktop.app/Contents/MacOS/BlueStacks")
    assert not matches("/Library/Application Support/BlueStacks_polar/bin/player --guest")
    assert not matches("/Library/Application Support/BlueStacks_polar_updater/HD-Updater --service")


def test_process_pattern_without_a_known_internal_matches_any_player_launch() -> None:
    pattern = bluestacks.BlueStacksEmulatorController._instance_process_pattern(PLAYER, None)

    def matches(cmdline: str) -> bool:
        return re.search(pattern, cmdline) is not None

    assert matches(PLAYER)
    assert matches(f"{PLAYER} --instance Tiramisu64")  # MIM launch during adoption
    assert not matches("/Applications/BlueStacks Desktop.app/Contents/MacOS/BlueStacks")
    assert not matches("/Library/Application Support/BlueStacks_polar/bin/player --guest")


@pytest.mark.skipif(sys.platform != "darwin", reason="pgrep uses macOS BSD regcomp here")
def test_process_pattern_compiles_under_the_real_pgrep() -> None:
    """The production consumer is pgrep's ERE, not Python's re: a bad pattern is
    rc=2 and would silently read as 'stopped' (the defect class being fixed)."""
    result = subprocess.run(["pgrep", "-f", PATTERN], capture_output=True, text=True, check=False)

    assert result.returncode in (0, 1), result.stderr
    assert result.stderr == ""


def test_liveness_uses_pgrep_exit_status_with_the_scoped_pattern(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(argv, timeout):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="any stdout is ignored")

    monkeypatch.setattr(bluestacks, "is_macos", lambda: True)
    monkeypatch.setattr(bluestacks, "run_command", fake_run)

    assert _controller()._is_this_instance_running() is True
    assert calls == [["pgrep", "-f", PATTERN]]


def test_liveness_no_match_is_false(monkeypatch) -> None:
    monkeypatch.setattr(bluestacks, "is_macos", lambda: True)
    monkeypatch.setattr(
        bluestacks,
        "run_command",
        lambda argv, timeout: SimpleNamespace(returncode=1, stdout=""),
    )

    assert _controller()._is_this_instance_running() is False


def test_pgrep_error_is_unknown_not_stopped(monkeypatch) -> None:
    monkeypatch.setattr(bluestacks, "is_macos", lambda: True)
    monkeypatch.setattr(
        bluestacks,
        "run_command",
        lambda argv, timeout: SimpleNamespace(returncode=2, stdout="", stderr="Cannot compile"),
    )

    with pytest.raises(EmulatorNotReadyError, match="could not determine"):
        _controller()._is_this_instance_running()


def test_stop_kills_only_the_scoped_player(monkeypatch) -> None:
    calls: list[list[str]] = []

    monkeypatch.setattr(bluestacks, "is_macos", lambda: True)
    monkeypatch.setattr(
        bluestacks.subprocess,
        "run",
        lambda argv, check=False: calls.append(argv),
    )

    _controller().stop()

    assert calls == [["pkill", "-f", PATTERN]]
