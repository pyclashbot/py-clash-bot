"""Offline coverage for AdbBasedController.start_app launch order and fallback.

No hardware: a fake controller records the ADB commands and their shrinking
timeout slices, and a stepping clock makes the shared deadline deterministic.
"""

from __future__ import annotations

import subprocess
import types

import pytest

from pyclashbot.emulators import adb_base
from pyclashbot.emulators.adb_base import AdbBasedController
from pyclashbot.emulators.base import EmulatorNotReadyError

PKG = "com.supercell.clashroyale"
MONKEY = f"shell monkey -p {PKG} -c android.intent.category.LAUNCHER --pct-syskeys 0 1"
AM_START = f"shell am start -W -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -p {PKG}"
PIDOF = f"shell pidof {PKG}"


def _result(command: str, rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(command, rc, stdout, stderr)


class _FakeAdb(AdbBasedController):
    _auto_stop_on_del = False

    def __init__(self, responder):
        self.device_serial = None
        self.calls: list[tuple[str, float]] = []
        self._responder = responder

    def _check_app_installed(self, package_name: str) -> bool:
        return True

    def adb(self, command: str, binary_output: bool = False, timeout: float = 30.0):
        self.calls.append((command, timeout))
        return self._responder(command, len(self.calls))

    @property
    def commands(self) -> list[str]:
        return [command for command, _ in self.calls]


class _SteppingClock:
    """Deterministic monotonic clock: every read advances by 0.5 s."""

    def __init__(self, start: float = 100.0) -> None:
        self._now = start

    def monotonic(self) -> float:
        current = self._now
        self._now += 0.5
        return current


def _install_clock(monkeypatch: pytest.MonkeyPatch) -> _SteppingClock:
    clock = _SteppingClock()
    monkeypatch.setattr(adb_base, "time", types.SimpleNamespace(monotonic=clock.monotonic, sleep=lambda _s: None))
    return clock


def test_start_app_primary_success_never_starts_twice():
    def respond(command: str, _n: int):
        if command == MONKEY:
            return _result(command, stdout="Events injected: 1")
        if command == PIDOF:
            return _result(command, stdout="1234\n")
        raise AssertionError(f"unexpected command: {command}")

    controller = _FakeAdb(respond)
    assert controller.start_app(PKG) is True
    assert controller.commands == [MONKEY, PIDOF]


def test_start_app_monkey_251_falls_back_to_one_am_start_then_pidof():
    def respond(command: str, _n: int):
        if command == MONKEY:
            return _result(command, rc=251, stderr="monkey aborted")
        if command == AM_START:
            return _result(command, stdout="Status: ok\n")
        if command == PIDOF:
            return _result(command, stdout="1234\n")
        raise AssertionError(f"unexpected command: {command}")

    controller = _FakeAdb(respond)
    assert controller.start_app(PKG) is True
    assert controller.commands == [MONKEY, AM_START, PIDOF]


def test_start_app_non_251_monkey_failure_does_not_fall_back():
    def respond(command: str, _n: int):
        return _result(command, rc=1, stderr="boom")

    controller = _FakeAdb(respond)
    with pytest.raises(EmulatorNotReadyError) as excinfo:
        controller.start_app(PKG)
    assert "rc=1" in str(excinfo.value)
    assert controller.commands == [MONKEY]


def test_start_app_both_launch_mechanisms_fail_raises_one_typed_error():
    def respond(command: str, _n: int):
        if command == MONKEY:
            return _result(command, rc=251, stderr="monkey aborted")
        if command == AM_START:
            return _result(command, rc=97, stderr="Error: activity not started")
        raise AssertionError(f"unexpected command: {command}")

    controller = _FakeAdb(respond)
    with pytest.raises(EmulatorNotReadyError) as excinfo:
        controller.start_app(PKG)

    message = str(excinfo.value)
    assert "rc=251" in message
    assert "rc=97" in message
    assert "monkey aborted" in message
    assert "Error: activity not started" in message
    assert controller.commands == [MONKEY, AM_START]


def test_start_app_rc0_without_process_does_not_fall_back(monkeypatch: pytest.MonkeyPatch):
    _install_clock(monkeypatch)

    def respond(command: str, _n: int):
        if command == MONKEY:
            return _result(command, stdout="Events injected: 1")
        if command == PIDOF:
            return _result(command, rc=1)
        raise AssertionError(f"unexpected command: {command}")

    controller = _FakeAdb(respond)
    with pytest.raises(EmulatorNotReadyError, match="pidof found no process"):
        controller.start_app(PKG, timeout=5.0)
    assert MONKEY in controller.commands
    assert AM_START not in controller.commands
    assert controller.commands.count(PIDOF) >= 1


def test_start_app_fallback_success_but_missing_process_never_retries_am_start(
    monkeypatch: pytest.MonkeyPatch,
):
    _install_clock(monkeypatch)

    def respond(command: str, _n: int):
        if command == MONKEY:
            return _result(command, rc=251, stderr="monkey aborted")
        if command == AM_START:
            return _result(command, stdout="Status: ok\n")
        if command == PIDOF:
            return _result(command, rc=1)
        raise AssertionError(f"unexpected command: {command}")

    controller = _FakeAdb(respond)
    with pytest.raises(EmulatorNotReadyError, match="pidof found no process"):
        controller.start_app(PKG, timeout=5.0)
    assert controller.commands.count(AM_START) == 1
    assert controller.commands.count(MONKEY) == 1


def test_start_app_polls_pidof_until_process_appears(monkeypatch: pytest.MonkeyPatch):
    _install_clock(monkeypatch)
    pidof_calls = {"n": 0}

    def respond(command: str, _n: int):
        if command == MONKEY:
            return _result(command, stdout="Events injected: 1")
        if command == PIDOF:
            pidof_calls["n"] += 1
            if pidof_calls["n"] == 1:
                return _result(command, rc=1)
            return _result(command, stdout="1234\n")
        raise AssertionError(f"unexpected command: {command}")

    controller = _FakeAdb(respond)
    assert controller.start_app(PKG, timeout=5.0) is True
    assert pidof_calls["n"] == 2


def test_start_app_shrinks_one_shared_deadline(monkeypatch: pytest.MonkeyPatch):
    _install_clock(monkeypatch)

    def respond(command: str, _n: int):
        if command == MONKEY:
            return _result(command, rc=251, stderr="monkey aborted")
        if command == AM_START:
            return _result(command, stdout="Status: ok\n")
        if command == PIDOF:
            return _result(command, stdout="1234\n")
        raise AssertionError(f"unexpected command: {command}")

    controller = _FakeAdb(respond)
    assert controller.start_app(PKG, timeout=5.0) is True

    timeouts = [timeout for _, timeout in controller.calls]
    assert controller.commands == [MONKEY, AM_START, PIDOF]
    assert timeouts == [4.5, 4.0, 3.0]
    assert all(0 < timeout <= 5.0 for timeout in timeouts)
    assert all(timeouts[i] < timeouts[i - 1] for i in range(1, len(timeouts)))
