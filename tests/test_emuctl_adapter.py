"""Offline unit tests for the emuctl-backed controller (fake facade, no hardware).

The real ``emuctl`` package is optional and lazily imported; every test here
injects a fake facade so the suite runs on a bare checkout.
"""

from __future__ import annotations

import base64
import enum
import os
import subprocess
import sys
import time
import types
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import cv2
import numpy as np
import pytest

from pyclashbot.emulators import base
from pyclashbot.emulators import emuctl as emuctl_adapter
from pyclashbot.emulators.base import CLASH_ROYALE_PACKAGE, EmulatorNotReadyError
from pyclashbot.utils.logger import Logger

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

FRAME_WIDTH = 419
FRAME_HEIGHT = 633


class _RecordingLogger(Logger):
    """Real Logger that records the lines the adapter emits."""

    def __init__(self) -> None:
        super().__init__(stats=None, timed=False)
        self.statuses: list[str] = []
        self.lines: list[str] = []

    def change_status(self, status: str) -> None:
        self.statuses.append(status)
        super().change_status(status)

    def log(self, message: str) -> None:
        self.lines.append(message)
        super().log(message)


class _FakeProbe:
    def __init__(self, ok: bool, reason: str) -> None:
        self.ok = ok
        self.reason = reason


def _png(bgr: tuple[int, int, int] = (10, 20, 30), size: tuple[int, int] = (FRAME_WIDTH, FRAME_HEIGHT)) -> bytes:
    width, height = size
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[:, :] = bgr
    ok, encoded = cv2.imencode(".png", frame)
    assert ok
    return encoded.tobytes()


class _FakeFrameFormat(enum.StrEnum):
    """Stand-in for emuctl's FrameFormat (StrEnum, value-carrying)."""

    BGRA = "bgra"
    BGR = "bgr"
    PNG = "png"


class _FakeCapability(enum.StrEnum):
    RAW_SCREENSHOT = "raw_screenshot"
    DIRECT_TOUCH = "direct_touch"


@dataclass
class _FakeFrame:
    data: bytes
    width: int
    height: int
    format: _FakeFrameFormat


def _bgra_frame(
    bgra: tuple[int, int, int, int] = (10, 20, 30, 255),
    size: tuple[int, int] = (FRAME_WIDTH, FRAME_HEIGHT),
) -> _FakeFrame:
    width, height = size
    return _FakeFrame(bytes(bgra) * (width * height), width, height, _FakeFrameFormat.BGRA)


def _png_frame(
    bgr: tuple[int, int, int] = (10, 20, 30),
    size: tuple[int, int] = (FRAME_WIDTH, FRAME_HEIGHT),
) -> _FakeFrame:
    width, height = size
    return _FakeFrame(_png(bgr, size), width, height, _FakeFrameFormat.PNG)


class _FakeFastSession:
    """Duck-typed emuctl fast session: serves canned frames, records taps."""

    def __init__(
        self,
        *,
        frames: list[_FakeFrame] | None = None,
        screenshot_error: Exception | None = None,
        tap_error: Exception | None = None,
        capabilities: tuple[_FakeCapability, ...] = (_FakeCapability.RAW_SCREENSHOT,),
        events: list[Any] | None = None,
    ) -> None:
        self.frames = list(frames or [])
        self.screenshot_error = screenshot_error
        self.tap_error = tap_error
        self.capabilities = frozenset(capabilities)
        self.events = events if events is not None else []
        self.calls: list[tuple] = []
        self.close_calls = 0

    def open(self) -> None:
        self.calls.append(("open",))

    def screenshot(self) -> _FakeFrame:
        self.calls.append(("screenshot",))
        if self.screenshot_error is not None:
            raise self.screenshot_error
        assert self.frames, "no fast frames configured"
        return self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]

    def tap(self, x: int, y: int) -> None:
        self.calls.append(("tap", x, y))
        self.events.append(("tap", x, y))
        if self.tap_error is not None:
            raise self.tap_error

    def close(self) -> None:
        self.close_calls += 1
        self.events.append("fast-close")


class _FakeFacade:
    """Duck-typed emuctl sync facade: records calls, serves a PNG screenshot."""

    def __init__(
        self,
        *,
        png: bytes | None = None,
        reachable: bool = True,
        app_installed: bool = True,
    ) -> None:
        self._png = png if png is not None else _png()
        self._reachable = reachable
        self._app_installed = app_installed
        self.calls: list[tuple] = []
        self.close_calls = 0

    @property
    def features(self) -> frozenset[object]:
        return frozenset()

    def has_feature(self, flag: object) -> bool:
        return False

    def configure(self, spec: Mapping[str, str | int | float | None] | None = None) -> None:
        self.calls.append(("configure", spec))

    def screenshot(self) -> bytes:
        self.calls.append(("screenshot",))
        return self._png

    def click(self, x: int, y: int, *, count: int = 1, interval: float = 0.0) -> None:
        self.calls.append(("click", x, y, count, interval))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, *, duration_ms: int = 300) -> None:
        self.calls.append(("swipe", x1, y1, x2, y2, duration_ms))

    def key(self, code: str | int) -> None:
        self.calls.append(("key", code))

    def text(self, value: str) -> None:
        self.calls.append(("text", value))

    def install_apk(self, apk_path: str) -> None:
        self.calls.append(("install_apk", apk_path))

    def start_app(self, package: str) -> None:
        self.calls.append(("start_app", package))

    def is_app_installed(self, package: str) -> bool:
        self.calls.append(("is_app_installed", package))
        return self._app_installed

    def is_reachable(self) -> _FakeProbe:
        return _FakeProbe(self._reachable, "ok" if self._reachable else "no-adb")

    def close(self) -> None:
        self.close_calls += 1
        self.calls.append(("close",))


def _controller(
    monkeypatch: pytest.MonkeyPatch,
    facade: _FakeFacade | None = None,
    *,
    fast_session: _FakeFastSession | None = None,
    ready_timeout: float = emuctl_adapter.DEFAULT_READY_TIMEOUT_SECONDS,
) -> tuple[emuctl_adapter.EmuctlController, _FakeFacade]:
    fake = facade if facade is not None else _FakeFacade()
    controller = emuctl_adapter.EmuctlController(
        _RecordingLogger(),
        facade=fake,
        fast_session=fast_session,
        # Keep the fast path off unless a test injects a session: the real
        # constructor would otherwise open (or try to open) a live one.
        use_fast_session=fast_session is not None,
        ready_timeout=ready_timeout,
    )
    return controller, fake


# ── lazy import ───────────────────────────────────────────────────────────────


def test_facade_injection_never_imports_emuctl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "emuctl", raising=False)
    _controller(monkeypatch)
    assert "emuctl" not in sys.modules


# ── screenshot ────────────────────────────────────────────────────────────────


def test_screenshot_decodes_png_to_bgr(monkeypatch: pytest.MonkeyPatch) -> None:
    controller, facade = _controller(monkeypatch, _FakeFacade(png=_png((10, 20, 30))))

    image = controller.screenshot()

    assert image.shape == (FRAME_HEIGHT, FRAME_WIDTH, 3)
    assert image[0, 0].tolist() == [10, 20, 30]  # BGR preserved, no channel swap
    assert facade.calls.count(("screenshot",)) == 1


def test_wrong_frame_size_warns_once(monkeypatch: pytest.MonkeyPatch) -> None:
    controller, _ = _controller(monkeypatch, _FakeFacade(png=_png(size=(100, 100))))
    logger = controller.logger
    assert isinstance(logger, _RecordingLogger)

    controller.screenshot()
    controller.screenshot()

    warnings = [line for line in logger.lines if "expected 419x633" in line]
    assert len(warnings) == 1
    assert "100x100" in warnings[0]


# ── optional fast session ─────────────────────────────────────────────────────


def test_fast_bgra_frame_skips_cv2_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    fast = _FakeFastSession(frames=[_bgra_frame((10, 20, 30, 255))])
    controller, facade = _controller(monkeypatch, fast_session=fast)

    def _no_decode(*args: object, **kwargs: object) -> object:
        raise AssertionError("raw BGRA frames must not be decoded")

    monkeypatch.setattr(emuctl_adapter.cv2, "imdecode", _no_decode)

    image = controller.screenshot()

    assert image.shape == (FRAME_HEIGHT, FRAME_WIDTH, 3)
    assert image[0, 0].tolist() == [10, 20, 30]  # BGR, alpha dropped
    assert image.flags["C_CONTIGUOUS"]
    assert ("screenshot",) not in facade.calls


def test_fast_png_frame_decodes_like_the_facade(monkeypatch: pytest.MonkeyPatch) -> None:
    fast = _FakeFastSession(frames=[_png_frame((11, 22, 33))])
    controller, facade = _controller(monkeypatch, fast_session=fast)

    image = controller.screenshot()

    assert image.shape == (FRAME_HEIGHT, FRAME_WIDTH, 3)
    assert image[0, 0].tolist() == [11, 22, 33]
    assert ("screenshot",) not in facade.calls


def test_fast_screenshot_failure_falls_back_and_stays_on_the_facade(monkeypatch: pytest.MonkeyPatch) -> None:
    fast = _FakeFastSession(screenshot_error=RuntimeError("shell died"))
    controller, facade = _controller(monkeypatch, fast_session=fast)
    logger = controller.logger
    assert isinstance(logger, _RecordingLogger)

    first = controller.screenshot()
    second = controller.screenshot()

    assert first.shape == (FRAME_HEIGHT, FRAME_WIDTH, 3)
    assert second.shape == (FRAME_HEIGHT, FRAME_WIDTH, 3)
    assert facade.calls.count(("screenshot",)) == 2
    assert fast.calls.count(("screenshot",)) == 1
    assert fast.close_calls == 1
    assert controller.fast_capabilities == frozenset()
    dropped = [line for line in logger.lines if "Fast ADB session disabled" in line]
    assert len(dropped) == 1


def test_frame_to_bgr_accepts_real_emuctl_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    fast_lib = pytest.importorskip("emuctl.fast")
    controller, _ = _controller(monkeypatch)

    bgra = fast_lib.Frame(
        data=bytes((10, 20, 30, 255)) * (FRAME_WIDTH * FRAME_HEIGHT),
        width=FRAME_WIDTH,
        height=FRAME_HEIGHT,
        format=fast_lib.FrameFormat.BGRA,
    )
    image = controller._frame_to_bgr(bgra)
    assert image.shape == (FRAME_HEIGHT, FRAME_WIDTH, 3)
    assert image[0, 0].tolist() == [10, 20, 30]

    bgr = fast_lib.Frame(
        data=bytes((40, 50, 60)) * (FRAME_WIDTH * FRAME_HEIGHT),
        width=FRAME_WIDTH,
        height=FRAME_HEIGHT,
        format=fast_lib.FrameFormat.BGR,
    )
    image = controller._frame_to_bgr(bgr)
    assert image.shape == (FRAME_HEIGHT, FRAME_WIDTH, 3)
    assert image[0, 0].tolist() == [40, 50, 60]


def test_fast_capabilities_surface_negotiated_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    fast = _FakeFastSession(
        frames=[_bgra_frame()],
        capabilities=(_FakeCapability.RAW_SCREENSHOT, _FakeCapability.DIRECT_TOUCH),
    )
    controller, _ = _controller(monkeypatch, fast_session=fast)

    assert controller.fast_capabilities == frozenset({"raw_screenshot", "direct_touch"})


def test_play_card_uses_two_fast_taps_with_the_placement_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[object] = []
    fast = _FakeFastSession(frames=[_bgra_frame()], events=events)
    controller, facade = _controller(monkeypatch, fast_session=fast)
    monkeypatch.setattr(base.time, "sleep", lambda seconds: events.append(("sleep", seconds)))

    controller.play_card((100, 200), (150, 320))

    assert events == [("tap", 100, 200), ("sleep", base.CARD_TO_PLACEMENT_GAP_S), ("tap", 150, 320)]
    assert base.CARD_TO_PLACEMENT_GAP_S == 0.06
    assert facade.calls == []


def test_play_card_falls_back_to_the_facade_when_a_fast_tap_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[object] = []
    fast = _FakeFastSession(frames=[_bgra_frame()], tap_error=RuntimeError("writer closed"), events=events)
    controller, facade = _controller(monkeypatch, fast_session=fast)
    monkeypatch.setattr(base.time, "sleep", lambda seconds: events.append(("sleep", seconds)))

    controller.play_card((100, 200), (150, 320))

    assert facade.calls.count(("click", 100, 200, 1, 0.0)) == 1
    assert facade.calls.count(("click", 150, 320, 1, 0.0)) == 1
    assert events == [("tap", 100, 200), "fast-close", ("sleep", base.CARD_TO_PLACEMENT_GAP_S)]
    assert controller.fast_capabilities == frozenset()

    # Once dropped, later plays go straight to the facade.
    controller.play_card((1, 2), (3, 4))
    assert fast.calls.count(("tap", 1, 2)) == 0
    assert facade.calls.count(("click", 1, 2, 1, 0.0)) == 1


def test_click_still_uses_the_facade_with_a_fast_session(monkeypatch: pytest.MonkeyPatch) -> None:
    fast = _FakeFastSession(frames=[_bgra_frame()])
    controller, facade = _controller(monkeypatch, fast_session=fast)

    controller.click(12, 34)

    assert ("click", 12, 34, 1, 0.0) in facade.calls
    assert fast.calls == []


def test_stop_closes_the_fast_session_before_the_facade(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    fast = _FakeFastSession(frames=[_bgra_frame()], events=order)
    controller, facade = _controller(monkeypatch, fast_session=fast)

    original_close = facade.close

    def _closing_facade() -> None:
        order.append("facade-close")
        original_close()

    monkeypatch.setattr(facade, "close", _closing_facade)
    controller.stop()
    controller.stop()

    assert order == ["fast-close", "facade-close"]
    assert facade.close_calls == 1
    assert controller._fast is None


def test_injected_fast_session_never_imports_emuctl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "emuctl", raising=False)
    _controller(monkeypatch, fast_session=_FakeFastSession(frames=[_bgra_frame()]))
    assert "emuctl" not in sys.modules


def test_fast_open_failure_keeps_the_facade(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeEmuctlError(Exception):
        pass

    opened: list[tuple[str, dict[str, object]]] = []

    def failing_open(serial: str, **kwargs: object) -> object:
        opened.append((serial, kwargs))
        raise _FakeEmuctlError("no shell")

    emuctl_module = types.ModuleType("emuctl")
    errors_module = types.ModuleType("emuctl.errors")
    setattr(errors_module, "EmuctlError", _FakeEmuctlError)
    fast_module = types.ModuleType("emuctl.fast")
    setattr(fast_module, "open_session_sync", failing_open)
    monkeypatch.setitem(sys.modules, "emuctl", emuctl_module)
    monkeypatch.setitem(sys.modules, "emuctl.errors", errors_module)
    monkeypatch.setitem(sys.modules, "emuctl.fast", fast_module)

    facade = _FakeFacade()
    logger = _RecordingLogger()
    controller = emuctl_adapter.EmuctlController(
        logger,
        device_serial="127.0.0.1:5582",
        facade=facade,
        use_fast_session=True,
    )

    assert controller.fast_capabilities == frozenset()
    assert opened == [("127.0.0.1:5582", {"adb_path": None, "adb_server_port": None})]
    assert any("Fast ADB session unusable" in line for line in logger.lines)
    assert controller.screenshot().shape == (FRAME_HEIGHT, FRAME_WIDTH, 3)


def test_fast_session_is_opened_for_the_target_serial(monkeypatch: pytest.MonkeyPatch) -> None:
    fast = _FakeFastSession(frames=[_bgra_frame()])
    opened: list[tuple[str, dict[str, object]]] = []

    def fake_open(serial: str, **kwargs: object) -> _FakeFastSession:
        opened.append((serial, kwargs))
        return fast

    fast_module = types.ModuleType("emuctl.fast")
    setattr(fast_module, "open_session_sync", fake_open)
    errors_module = types.ModuleType("emuctl.errors")
    setattr(errors_module, "EmuctlError", RuntimeError)
    monkeypatch.setitem(sys.modules, "emuctl", types.ModuleType("emuctl"))
    monkeypatch.setitem(sys.modules, "emuctl.errors", errors_module)
    monkeypatch.setitem(sys.modules, "emuctl.fast", fast_module)

    controller = emuctl_adapter.EmuctlController(
        _RecordingLogger(),
        device_serial="127.0.0.1:5582",
        facade=_FakeFacade(),
        adb_path="/custom/adb",
        adb_server_port=5037,
    )

    assert opened == [("127.0.0.1:5582", {"adb_path": "/custom/adb", "adb_server_port": 5037})]
    assert ("open",) in fast.calls
    assert controller.fast_capabilities == frozenset({"raw_screenshot"})
    assert controller.screenshot()[0, 0].tolist() == [10, 20, 30]

    controller.stop()
    assert fast.close_calls == 1


# ── transport resolution ──────────────────────────────────────────────────────


def test_transport_resolution_is_delegated_to_emuctl(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str | None, int | None]] = []

    class _Transport:
        path = "/vendor/adb"
        server_port = 21503

    def fake_resolve(serial: str, *, path: str | None = None, server_port: int | None = None) -> _Transport:
        calls.append((serial, path, server_port))
        return _Transport()

    module = types.ModuleType("emuctl")
    setattr(module, "resolve_vendor_adb", fake_resolve)
    monkeypatch.setitem(sys.modules, "emuctl", module)

    assert emuctl_adapter._resolve_transport("127.0.0.1:21503", None, None) == ("/vendor/adb", 21503)
    assert calls == [("127.0.0.1:21503", None, None)]


def test_transport_resolution_without_the_emuctl_helper_keeps_caller_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "emuctl", types.ModuleType("emuctl"))

    assert emuctl_adapter._resolve_transport("127.0.0.1:21503", "/custom/adb", 5037) == (
        "/custom/adb",
        5037,
    )


def _install_fake_emuctl(
    monkeypatch: pytest.MonkeyPatch,
    facade: _FakeFacade,
    *,
    resolved_path: str | None = None,
    resolved_port: int | None = None,
) -> dict[str, Any]:
    """Install a fake emuctl package that records facade/fast transport values."""
    captured: dict[str, Any] = {"resolve": [], "facade": None, "fast": None}

    def fake_resolve(
        serial: str,
        *,
        path: str | None = None,
        server_port: int | None = None,
    ) -> types.SimpleNamespace:
        captured["resolve"].append((serial, path, server_port))
        # Mirror emuctl: explicit values pass through; the resolved binary is
        # only substituted when the caller did not pass a path.
        return types.SimpleNamespace(
            path=path if path is not None else resolved_path,
            server_port=server_port if server_port is not None else resolved_port,
        )

    def fake_connect_sync(target: str, *, config: object = None) -> _FakeFacade:
        captured["facade"] = (target, config)
        return facade

    def fake_open(serial: str, **kwargs: object) -> _FakeFastSession:
        captured["fast"] = (serial, kwargs)
        return _FakeFastSession(frames=[_bgra_frame()])

    module = types.ModuleType("emuctl")
    setattr(module, "resolve_vendor_adb", fake_resolve)
    setattr(module, "AdbConfig", lambda **kwargs: ("adb", kwargs))
    setattr(module, "DisplayConfig", lambda **kwargs: ("display", kwargs))
    setattr(module, "EmuctlConfig", lambda **kwargs: ("config", kwargs))
    setattr(module, "connect_sync", fake_connect_sync)
    errors = types.ModuleType("emuctl.errors")
    setattr(errors, "EmuctlError", RuntimeError)
    setattr(errors, "DeviceStateError", _FakeDeviceStateError)
    fast_module = types.ModuleType("emuctl.fast")
    setattr(fast_module, "open_session_sync", fake_open)
    monkeypatch.setitem(sys.modules, "emuctl", module)
    monkeypatch.setitem(sys.modules, "emuctl.errors", errors)
    monkeypatch.setitem(sys.modules, "emuctl.fast", fast_module)
    return captured


def test_adb_server_port_env_is_shared_by_facade_and_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADB_SERVER_PORT", "5041")
    facade = _FakeFacade()
    captured = _install_fake_emuctl(monkeypatch, facade)

    controller = emuctl_adapter.EmuctlController(_RecordingLogger(), device_serial="127.0.0.1:5555")

    adb_config = captured["facade"][1][1]["adb"][1]
    assert adb_config == {"path": None, "port": 5041}
    # The env port is explicit transport input: no vendor binary is resolved.
    assert captured["resolve"] == [("127.0.0.1:5555", None, 5041)]
    assert captured["fast"] == ("127.0.0.1:5555", {"adb_path": None, "adb_server_port": 5041})
    controller.stop()


def test_resolved_vendor_binary_and_port_are_shared_by_facade_and_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ADB_SERVER_PORT", raising=False)
    facade = _FakeFacade()
    captured = _install_fake_emuctl(monkeypatch, facade, resolved_path="/vendor/adb")

    controller = emuctl_adapter.EmuctlController(_RecordingLogger(), device_serial="127.0.0.1:21503")

    adb_config = captured["facade"][1][1]["adb"][1]
    assert adb_config == {"path": "/vendor/adb", "port": 5037}
    # The fast session gets the same resolved transport, not an env-dependent one.
    assert captured["fast"] == ("127.0.0.1:21503", {"adb_path": "/vendor/adb", "adb_server_port": 5037})
    controller.stop()


def test_default_port_is_shared_without_the_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ADB_SERVER_PORT", raising=False)
    facade = _FakeFacade()
    captured = _install_fake_emuctl(monkeypatch, facade)

    controller = emuctl_adapter.EmuctlController(_RecordingLogger(), device_serial="127.0.0.1:5555")

    assert captured["facade"][1][1]["adb"][1]["port"] == 5037
    assert captured["fast"][1]["adb_server_port"] == 5037
    controller.stop()


class _FakeDeviceStateError(Exception):
    """Stand-in for emuctl.errors.DeviceStateError."""


def test_card_play_surfaces_device_state_error_without_a_facade_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[object] = []
    fast = _FakeFastSession(
        frames=[_bgra_frame()],
        tap_error=_FakeDeviceStateError("stuck finger"),
        events=events,
    )
    controller, facade = _controller(monkeypatch, fast_session=fast)
    monkeypatch.setattr(base.time, "sleep", lambda seconds: events.append(("sleep", seconds)))
    _install_fake_emuctl(monkeypatch, facade)

    with pytest.raises(_FakeDeviceStateError):
        controller.play_card((100, 200), (150, 320))

    assert facade.calls.count(("click", 100, 200, 1, 0.0)) == 0
    assert facade.calls.count(("click", 150, 320, 1, 0.0)) == 0
    assert fast.close_calls == 1
    assert controller.fast_capabilities == frozenset()


def test_emuctl_controller_does_not_own_play_card_semantics() -> None:
    assert "play_card" not in emuctl_adapter.EmuctlController.__dict__
    assert "card_play" in emuctl_adapter.EmuctlController.__dict__


# ── input mapping ─────────────────────────────────────────────────────────────


def test_click_maps_clicks_and_keyword_coordinates(monkeypatch: pytest.MonkeyPatch) -> None:
    controller, facade = _controller(monkeypatch)

    controller.click(x_coord=12, y_coord=34, clicks=3, interval=0.25)
    controller.click(1, 2)

    assert ("click", 12, 34, 3, 0.25) in facade.calls
    assert ("click", 1, 2, 1, 0.0) in facade.calls  # emuctl default interval, not MEmu's 0.1


def test_swipe_key_text_and_install_map(monkeypatch: pytest.MonkeyPatch) -> None:
    controller, facade = _controller(monkeypatch)

    controller.swipe(1, 2, 3, 4)
    controller.key("KEYCODE_BACK")
    controller.text("hello")
    controller.install_apk("/tmp/clash.apk")

    assert ("swipe", 1, 2, 3, 4, 300) in facade.calls
    assert ("key", "KEYCODE_BACK") in facade.calls
    assert ("text", "hello") in facade.calls
    assert ("install_apk", "/tmp/clash.apk") in facade.calls


# ── restart ───────────────────────────────────────────────────────────────────


def test_restart_launches_clash_and_returns_on_main_menu(monkeypatch: pytest.MonkeyPatch) -> None:
    controller, facade = _controller(monkeypatch)

    assert controller.restart(ready=lambda _emulator: True) is True
    assert ("start_app", CLASH_ROYALE_PACKAGE) in facade.calls


def test_restart_without_ready_falls_back_to_transport_liveness(monkeypatch: pytest.MonkeyPatch) -> None:
    controller, facade = _controller(monkeypatch)

    assert controller.restart() is True
    assert ("start_app", CLASH_ROYALE_PACKAGE) in facade.calls


def test_restart_timeout_raises_bot_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    controller, facade = _controller(monkeypatch, ready_timeout=0)

    with pytest.raises(EmulatorNotReadyError) as excinfo:
        controller.restart(ready=lambda _emulator: False)

    assert type(excinfo.value) is EmulatorNotReadyError  # the bot's class, not emuctl's
    assert ("start_app", CLASH_ROYALE_PACKAGE) in facade.calls


def test_start_app_missing_raises_bot_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    controller, facade = _controller(monkeypatch, _FakeFacade(app_installed=False))

    with pytest.raises(EmulatorNotReadyError):
        controller.start_app(CLASH_ROYALE_PACKAGE)

    assert ("start_app", CLASH_ROYALE_PACKAGE) not in facade.calls


# ── display geometry ─────────────────────────────────────────────────────────


def test_connect_default_passes_display_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ADB_SERVER_PORT", raising=False)
    facade = _FakeFacade()
    captured: dict[str, object] = {}

    def fake_connect_sync(target: str, *, config: object = None) -> _FakeFacade:
        captured["target"] = target
        captured["config"] = config
        return facade

    fake_module = types.SimpleNamespace(
        AdbConfig=lambda **kwargs: ("adb", kwargs),
        DisplayConfig=lambda **kwargs: ("display", kwargs),
        EmuctlConfig=lambda **kwargs: ("config", kwargs),
        connect_sync=fake_connect_sync,
    )
    monkeypatch.setitem(sys.modules, "emuctl", fake_module)

    connected = emuctl_adapter._connect_default("adb:127.0.0.1:5555")

    assert connected is facade
    assert captured["config"] == (
        "config",
        {
            "adb": ("adb", {"path": None, "port": 5037}),
            "display": ("display", {"width": 419, "height": 633, "dpi": 160}),
        },
    )
    assert ("configure", None) in facade.calls


def test_stop_closes_facade_without_adb(monkeypatch: pytest.MonkeyPatch) -> None:
    controller, facade = _controller(monkeypatch)

    def _fail(*args: object, **kwargs: object) -> object:
        raise AssertionError("stop must not shell out to adb")

    monkeypatch.setattr(subprocess, "run", _fail)
    controller.stop()
    controller.stop()

    assert facade.close_calls == 1
    assert not hasattr(emuctl_adapter, "_WmGeometry")
    assert not hasattr(emuctl_adapter, "_run_adb")


def test_abort_delegates_to_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    controller, facade = _controller(monkeypatch)

    controller.abort()

    assert facade.close_calls == 1


# ── health / registration ─────────────────────────────────────────────────────


def test_is_reachable_maps_probe_result(monkeypatch: pytest.MonkeyPatch) -> None:
    reachable, _ = _controller(monkeypatch, _FakeFacade(reachable=True))
    unreachable, _ = _controller(monkeypatch, _FakeFacade(reachable=False))

    assert reachable.is_reachable() == (True, "")
    assert unreachable.is_reachable() == (False, "no-adb")


def test_registration_contains_emuctl_last_but_hides_it_from_picker(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyclashbot.emulators import EmulatorType, get_available_emulators, get_emulator_registry

    registry = get_emulator_registry()
    assert registry[EmulatorType.EMUCTL] is emuctl_adapter.EmuctlController
    assert list(registry)[-1] is EmulatorType.EMUCTL  # existing default order preserved
    assert emuctl_adapter.EmuctlController.is_supported_on_current_platform() is False

    # The picker stays hidden unconditionally: the old env var must have no effect.
    for env_value in (None, "0", "1"):
        if env_value is None:
            monkeypatch.delenv("PYCLASHBOT_EMUCTL", raising=False)
        else:
            monkeypatch.setenv("PYCLASHBOT_EMUCTL", env_value)
        assert EmulatorType.EMUCTL not in get_available_emulators()


_ADB_SHIM = """#!{python}
import base64
import sys

PNG = base64.b64decode("{png}")
LOG = {log!r}


def device_argv(argv):
    index = 0
    while index < len(argv) and argv[index] in ("-H", "-P", "-s"):
        index += 2
    return argv[index:]


args = device_argv(sys.argv[1:])
with open(LOG, "a", encoding="utf-8") as handle:
    handle.write(" ".join(args) + "\\n")

if args[:1] == ["connect"]:
    print("connected")
elif args == ["get-state"]:
    print("device")
elif args == ["shell", "wm", "size"]:
    print("Physical size: 1080x2400")
elif args == ["shell", "wm", "density"]:
    print("Physical density: 420")
elif args[:3] == ["shell", "wm", "size"]:
    pass
elif args[:3] == ["shell", "wm", "density"]:
    pass
elif args == ["exec-out", "screencap", "-p"]:
    sys.stdout.buffer.write(PNG)
elif args[:3] == ["shell", "pm", "list"]:
    print("package:" + args[4])
elif args[:3] == ["shell", "am", "force-stop"]:
    pass
elif args[:2] in (["shell", "pidof"], ["shell", "monkey"]):
    print("1234" if args[1] == "pidof" else "Events injected: 1")
else:
    sys.stderr.write("unexpected adb args: " + " ".join(args) + "\\n")
    raise SystemExit(3)
"""


@pytest.mark.skipif(os.name == "nt", reason="the fake adb shim is a POSIX executable")
def test_real_facade_against_fake_adb_shim(tmp_path: Path) -> None:
    pytest.importorskip("emuctl")
    shim = tmp_path / "fake-adb"
    adb_log = tmp_path / "adb.log"
    shim.write_text(
        _ADB_SHIM.format(
            python=sys.executable,
            png=base64.b64encode(_png((10, 20, 30))).decode("ascii"),
            log=str(adb_log),
        ),
        encoding="utf-8",
    )
    shim.chmod(0o755)

    started = time.monotonic()
    controller = emuctl_adapter.EmuctlController(
        _RecordingLogger(),
        device_serial="127.0.0.1:5555",
        adb_path=str(shim),
        use_fast_session=False,  # this test pins the facade's adb traffic
        ready_timeout=5.0,
    )

    try:
        image = controller.screenshot()
        assert image.shape == (FRAME_HEIGHT, FRAME_WIDTH, 3)
        assert image[0, 0].tolist() == [10, 20, 30]
        assert controller.restart(ready=lambda _emulator: True) is True

        lines = adb_log.read_text(encoding="utf-8").splitlines()
        force_stop = lines.index(f"shell am force-stop {CLASH_ROYALE_PACKAGE}")
        launch = next(index for index, line in enumerate(lines) if line.startswith("shell monkey -p "))
        assert force_stop < launch
        assert time.monotonic() - started < 5.0

        before_stop = len(lines)
        controller.stop()
        assert len(adb_log.read_text(encoding="utf-8").splitlines()) == before_stop
    finally:
        controller.stop()
