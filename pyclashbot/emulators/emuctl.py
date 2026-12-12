"""emuctl-backed emulator controller.

Drives an ``adb:<serial>`` target through the emuctl sync facade instead of the
built-in ADB layer.

Install the optional headless extra (which carries the emuctl dependency)::

    pip install -e ".[headless]"
    uv sync --extra headless

emuctl is imported lazily, so the GUI and the normal test suite run without it;
the adapter tests inject a fake facade. emuctl is a pre-release git dependency
(not on PyPI), so installing the headless extra currently requires access to its
source repository.

The adapter does not call emuctl's BOOT-gated ``restart()``. App restart here is
``start_app`` plus a bounded caller-supplied readiness predicate (falling back to
transport liveness).

A fast ADB session (``emuctl.fast``) is opened lazily on top of the facade for
lower-latency raw screenshots and direct taps. It is strictly optional: any
import/negotiation/runtime failure logs once, drops the session, and keeps the
portable facade working. Only fight card plays use it — menus and navigation
stay on ``click()``.
"""

from __future__ import annotations

import contextlib
import os
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Protocol

import cv2
import numpy as np

from pyclashbot.emulators.adb_base import validate_device_serial
from pyclashbot.emulators.base import (
    CLASH_ROYALE_PACKAGE,
    BaseEmulatorController,
    CardTap,
    EmulatorNotReadyError,
    ReadyCheck,
)
from pyclashbot.utils.platform import Platform

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

    from pyclashbot.utils.logger import Logger

DEFAULT_ADB_SERIAL = "127.0.0.1:5555"
DEFAULT_ADB_SERVER_PORT = 5037
DEFAULT_READY_TIMEOUT_SECONDS = 240.0
REQUIRED_WIDTH = 419
REQUIRED_HEIGHT = 633
REQUIRED_DENSITY = 160


def _env_adb_server_port() -> int | None:
    """``ADB_SERVER_PORT`` as the adb client reads it, or ``None`` when unset/invalid."""
    raw = os.environ.get("ADB_SERVER_PORT")
    if not raw:
        return None
    try:
        port = int(raw)
    except ValueError:
        return None
    return port if 1 <= port <= 65535 else None


def _default_adb_server_port() -> int:
    """The server port both halves use when the caller did not pass one."""
    return _env_adb_server_port() or DEFAULT_ADB_SERVER_PORT


def _is_device_state_error(exc: BaseException) -> bool:
    """True for emuctl's ``DeviceStateError`` (lazy import; fakes may omit it)."""
    try:
        from emuctl.errors import DeviceStateError
    except ImportError:
        return False
    return isinstance(exc, DeviceStateError)


def _resolve_transport(
    serial: str,
    adb_path: str | None,
    adb_server_port: int | None,
) -> tuple[str | None, int | None]:
    """Resolve the vendor adb client/server through emuctl.

    emuctl owns vendor-binary discovery and its stdlib parsing; the server port
    is never inferred from a device serial. This adapter only forwards explicit
    caller values (which win) and receives the resolved pair. An older emuctl
    without the helper keeps the caller values.
    """
    try:
        from emuctl import resolve_vendor_adb
    except ImportError:
        return adb_path, adb_server_port
    transport = resolve_vendor_adb(serial, path=adb_path, server_port=adb_server_port)
    return transport.path, transport.server_port


class _Probe(Protocol):
    """Structural view of emuctl's ``ProbeResult`` (never truth-test the NamedTuple)."""

    @property
    def ok(self) -> bool: ...

    @property
    def reason(self) -> str: ...


class _Facade(Protocol):
    """The subset of emuctl's sync ``EmulatorController`` this adapter drives."""

    @property
    def features(self) -> Iterable[object]: ...

    def has_feature(self, flag: Any) -> bool: ...

    def configure(self, spec: Mapping[str, str | int | float | None] | None = None) -> object: ...

    def screenshot(self) -> bytes: ...

    def click(self, x: int, y: int, *, count: int = 1, interval: float = 0.0) -> None: ...

    def swipe(self, x1: int, y1: int, x2: int, y2: int, *, duration_ms: int = 300) -> None: ...

    def key(self, code: str | int) -> None: ...

    def text(self, value: str) -> None: ...

    def install_apk(self, apk_path: str) -> None: ...

    def start_app(self, package: str) -> None: ...

    def is_app_installed(self, package: str) -> bool: ...

    def is_reachable(self) -> _Probe: ...

    def close(self) -> None: ...


class _FastSession(Protocol):
    """The subset of emuctl's sync ``FastAdbSessionSync`` this adapter uses.

    Duck-typed so tests can inject a fake without importing emuctl.
    """

    @property
    def capabilities(self) -> Iterable[object]: ...

    def open(self) -> None: ...

    def screenshot(self) -> Any: ...  # emuctl Frame (data, width, height, format)

    def tap(self, x: int, y: int) -> None: ...

    def close(self) -> None: ...


def _connect_default(
    target: str,
    *,
    adb_path: str | None = None,
    adb_server_port: int | None = None,
) -> _Facade:
    """Connect through emuctl's sync facade and apply the required display geometry."""
    from emuctl import AdbConfig, DisplayConfig, EmuctlConfig, connect_sync

    config = EmuctlConfig(
        adb=AdbConfig(
            path=adb_path,
            port=adb_server_port if adb_server_port is not None else _default_adb_server_port(),
        ),
        display=DisplayConfig(width=REQUIRED_WIDTH, height=REQUIRED_HEIGHT, dpi=REQUIRED_DENSITY),
    )
    facade = connect_sync(target, config=config)
    facade.configure()
    return facade


class EmuctlController(BaseEmulatorController):
    """Drive an Android target through emuctl's sync facade.

    Subclasses ``BaseEmulatorController`` directly: emuctl owns the ADB transport,
    so none of ``AdbBasedController``'s mechanics apply. Construction is cheap
    discovery/connect plus the display-geometry gate; ``restart()`` is the boot
    primitive and leaves Clash on a detectable main menu.
    """

    supported_platforms = [Platform.WINDOWS, Platform.MACOS, Platform.LINUX]

    @classmethod
    def is_supported_on_current_platform(cls) -> bool:
        # TODO(emuctl): hide the picker until the real UIField round-trip exists.
        # get_all_values() does not map a fifth combobox value yet, so listing it
        # would silently fall back to MEmu (Windows) or refuse (Linux). Construct
        # this controller programmatically until interface/enums.py + config.py +
        # ui.py are wired together.
        return False

    def __init__(
        self,
        logger: Logger,
        device_serial: str | None = None,
        *,
        facade: _Facade | None = None,
        fast_session: _FastSession | None = None,
        use_fast_session: bool = True,
        adb_path: str | None = None,
        adb_server_port: int | None = None,
        ready_timeout: float = DEFAULT_READY_TIMEOUT_SECONDS,
    ) -> None:
        self.logger = logger
        self._auto_stop_on_del = False
        self._ready_timeout = ready_timeout
        self._stopped = False
        self._frame_size_checked = False
        self._fast: _FastSession | None = None

        self.target = self._resolve_target(device_serial)
        self._serial = self.target.removeprefix("adb:")
        self._connected_via_emuctl = facade is None

        # Resolve the transport once and share it with the facade and the fast
        # session. A vendor binary is only resolved from the serial when the
        # caller (or ADB_SERVER_PORT) did not pin a server port; an explicit port
        # keeps the caller's binary choice and never pulls an older vendor client.
        if facade is None:
            configured_port = adb_server_port if adb_server_port is not None else _env_adb_server_port()
            adb_path, adb_server_port = _resolve_transport(self._serial, adb_path, configured_port)
            if adb_server_port is None:
                adb_server_port = DEFAULT_ADB_SERVER_PORT

        self.logger.change_status(f"Connecting to emuctl target {self.target}...")
        self._facade = (
            _connect_default(
                self.target,
                adb_path=adb_path,
                adb_server_port=adb_server_port,
            )
            if facade is None
            else facade
        )
        self.logger.log(f"Connected to emuctl target {self.target}.")

        if fast_session is not None:
            self._fast = fast_session
        elif use_fast_session:
            self._fast = self._open_fast_session(adb_path, adb_server_port)

    @staticmethod
    def _resolve_target(device_serial: str | None) -> str:
        serial = (device_serial or DEFAULT_ADB_SERIAL).strip()
        if not validate_device_serial(serial):
            raise ValueError(f"Invalid device serial format: {serial!r}")
        return f"adb:{serial}"

    # ── optional fast session ──

    def _open_fast_session(self, adb_path: str | None, adb_server_port: int | None) -> _FastSession | None:
        """Open emuctl's optional fast session; any failure leaves the facade only.

        The fast path is an optimization: importing or negotiating it may fail on
        a bare install, an old emuctl, or a device that refuses the shell. That
        is never fatal — log once and keep the portable facade.
        """
        try:
            from emuctl.errors import EmuctlError
            from emuctl.fast import open_session_sync
        except ImportError as exc:
            self.logger.log(f"Fast ADB session unavailable ({exc}); using the emuctl facade.")
            return None

        session: _FastSession | None = None
        try:
            session = open_session_sync(
                self._serial,
                adb_path=adb_path,
                adb_server_port=adb_server_port,
            )
            session.open()
        except (EmuctlError, OSError, AttributeError, ImportError) as exc:
            self.logger.log(f"Fast ADB session unusable ({exc}); using the emuctl facade.")
            if session is not None:
                with contextlib.suppress(Exception):
                    session.close()
            return None
        return session

    @property
    def fast_capabilities(self) -> frozenset[str]:
        """Negotiated fast-session capabilities; empty when the fast path is off."""
        session = self._fast
        if session is None:
            return frozenset()
        return frozenset(str(getattr(cap, "value", cap)) for cap in session.capabilities)

    def _disable_fast(self, reason: str) -> None:
        """Drop the fast session after a failure; the facade carries on."""
        session, self._fast = self._fast, None
        if session is None:
            return
        self.logger.log(f"Fast ADB session disabled ({reason}); falling back to the emuctl facade.")
        with contextlib.suppress(Exception):
            session.close()

    # ── lifecycle ──

    def create(self) -> None:
        """emuctl owns provisioning; not wired in this pass."""
        self.logger.log("Create is not supported by the emuctl adb backend.")

    def configure(self) -> None:
        """Display geometry is applied through emuctl CONFIGURE at construction."""
        self.logger.log("Configure is not supported by the emuctl adb backend.")

    def start(self) -> None:
        """The container/emulator lifecycle stays with docker compose."""
        self.logger.log("Start is not supported by the emuctl adb backend; manage the device externally.")

    def restart(self, *, ready: ReadyCheck | None = None) -> bool:
        """Launch Clash and wait for readiness."""
        start = time.monotonic()
        self.logger.change_status("Launching Clash Royale via emuctl...")
        self.start_app(CLASH_ROYALE_PACKAGE)

        is_ready = ready if ready is not None else self._transport_ready
        deadline = start + self._ready_timeout
        while time.monotonic() < deadline:
            if is_ready(self):
                self.logger.change_status("Clash Royale is ready.")
                self.logger.log(f"emuctl restart completed in {time.monotonic() - start:.1f}s")
                return True
            time.sleep(2)

        raise EmulatorNotReadyError("emuctl restart() timed out waiting for the Clash Royale main menu")

    def _transport_ready(self, _emulator: BaseEmulatorController) -> bool:
        """Cheap default readiness: the adb transport answers a probe."""
        return self.is_reachable()[0]

    def abort(self) -> None:
        """Release the facade after a failed setup."""
        self.stop()

    def stop(self) -> None:
        """Close the fast session then the facade (idempotent).

        Dedicated guests keep 419x633 at density 160.
        """
        if self._stopped:
            return
        self._stopped = True
        fast, self._fast = self._fast, None
        if fast is not None:
            with contextlib.suppress(Exception):
                fast.close()
        self._facade.close()

    # ── screen ──

    def screenshot(self) -> np.ndarray:
        """Fast raw frame when available, else PNG bytes -> one cv2 decode -> BGR."""
        session = self._fast
        if session is not None:
            try:
                return self._frame_to_bgr(session.screenshot())
            except Exception as exc:
                self._disable_fast(f"screenshot raised {type(exc).__name__}: {exc}")
        return self._facade_screenshot()

    def _facade_screenshot(self) -> np.ndarray:
        """PNG bytes -> one cv2 decode -> BGR ndarray (no re-encode, no scaling)."""
        png = self._facade.screenshot()
        if not png:
            raise ValueError("emuctl screenshot() returned no PNG bytes")

        image = cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError("Failed to decode emuctl screenshot PNG")

        width, height = image.shape[1], image.shape[0]
        if self._connected_via_emuctl:
            from emuctl import png_dimensions  # optional dependency, same lazy seam

            width, height = png_dimensions(png)
        self._warn_if_unexpected_frame_size(width, height)
        return image

    def _frame_to_bgr(self, frame: Any) -> np.ndarray:
        """Convert an emuctl ``Frame`` to BGR; raw formats skip the PNG decoder."""
        fmt = str(getattr(frame.format, "value", frame.format)).lower()
        if fmt in ("bgra", "bgr"):
            channels = 4 if fmt == "bgra" else 3
            pixels = np.frombuffer(frame.data, dtype=np.uint8).reshape(frame.height, frame.width, channels)
            image = pixels[:, :, :3]
            if not image.flags.c_contiguous:
                image = np.ascontiguousarray(image)
            self._warn_if_unexpected_frame_size(frame.width, frame.height)
            return image
        if fmt == "png":
            image = cv2.imdecode(np.frombuffer(frame.data, dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                raise ValueError("Failed to decode emuctl fast-session PNG")
            width, height = image.shape[1], image.shape[0]
            if self._connected_via_emuctl:
                from emuctl import png_dimensions  # optional dependency, same lazy seam

                width, height = png_dimensions(frame.data)
            self._warn_if_unexpected_frame_size(width, height)
            return image
        raise ValueError(f"Unsupported fast-session frame format: {fmt!r}")

    def _warn_if_unexpected_frame_size(self, width: int, height: int) -> None:
        """Warn once about a non-419x633 frame; never fail (the POC needs the numbers)."""
        if self._frame_size_checked:
            return
        self._frame_size_checked = True

        if (width, height) != (REQUIRED_WIDTH, REQUIRED_HEIGHT):
            self.logger.log(
                f"emuctl screenshot is {width}x{height}, expected {REQUIRED_WIDTH}x{REQUIRED_HEIGHT}; "
                "coordinates are likely wrong."
            )

    def click(self, x_coord: int, y_coord: int, clicks: int = 1, interval: float = 0.0) -> None:
        """Absolute device pixels; ``clicks``/``interval`` map to emuctl's ``count``/``interval``.

        Menus and navigation stay on the facade even when a fast session is open;
        only ``play_card`` uses fast taps.
        """
        self._facade.click(x_coord, y_coord, count=max(1, clicks), interval=interval)

    @contextmanager
    def card_play(self) -> Iterator[CardTap]:
        """Yield the fast-session tap, falling back to the facade.

        emuctl knows taps, not card-play semantics: ``BaseEmulatorController``
        owns the select -> gap -> place sequence and calls this context for the
        transport. A tap failure drops the fast session and completes on the
        facade so the play is never lost.
        """
        session = self._fast
        if session is None:
            yield self._facade_tap
            return

        def tap(x_coord: int, y_coord: int) -> None:
            if self._fast is not session:
                self._facade_tap(x_coord, y_coord)
                return
            try:
                session.tap(x_coord, y_coord)
            except Exception as exc:
                self._disable_fast(f"card play raised {type(exc).__name__}: {exc}")
                if _is_device_state_error(exc):
                    # The tap may have left the finger down; retrying on the
                    # facade could double-tap the arena. Surface the failure.
                    raise
                self._facade_tap(x_coord, y_coord)

        yield tap

    def _facade_tap(self, x_coord: int, y_coord: int) -> None:
        """One facade click with the adapter's default count/interval."""
        self._facade.click(x_coord, y_coord)

    def swipe(self, x_coord1: int, y_coord1: int, x_coord2: int, y_coord2: int) -> None:
        self._facade.swipe(x_coord1, y_coord1, x_coord2, y_coord2)

    def key(self, code: str | int) -> None:
        self._facade.key(code)

    def text(self, value: str) -> None:
        self._facade.text(value)

    # ── apps / health ──

    def install_apk(self, apk_path: str) -> None:
        self._facade.install_apk(apk_path)

    def start_app(self, package_name: str) -> None:
        if not self._facade.is_app_installed(package_name):
            raise EmulatorNotReadyError(f"{package_name} is not installed on the emulator")
        self._facade.start_app(package_name)

    def is_app_installed(self, package: str) -> bool:
        return self._facade.is_app_installed(package)

    def is_reachable(self) -> tuple[bool, str]:
        probe = self._facade.is_reachable()
        if probe.ok:
            return True, ""
        return False, probe.reason
