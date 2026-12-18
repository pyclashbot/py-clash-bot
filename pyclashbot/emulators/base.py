from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import contextmanager
from typing import TYPE_CHECKING

import numpy as np

from pyclashbot.utils.platform import CURRENT_PLATFORM, Platform

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pyclashbot.utils.logger import Logger

CLASH_ROYALE_PACKAGE = "com.supercell.clashroyale"

# One absolute device-pixel tap: the transport primitive a card play is built
# from. Adapters with a faster touch path yield their own via ``card_play``.
CardTap = Callable[[int, int], None]

# Delay between selecting a hand card and tapping its placement point. Long
# enough for the game to register the drag start, short enough that the deploy
# is not visibly late.
CARD_TO_PLACEMENT_GAP_S = 0.06

# Optional caller-supplied readiness predicate. The bot passes its main-menu
# detector; adapters may use it in place of their built-in readiness check.
ReadyCheck = Callable[["BaseEmulatorController"], bool]


class EmulatorNotReadyError(RuntimeError):
    """The emulator can't be made ready (app missing, signed out, no main menu) —
    raised by `restart()` instead of waiting forever. Callers either stop the bot
    (first boot) or fold it into the bounded mid-run restart net."""


class BaseEmulatorController:
    """
    Base class for emulator controllers.
    This class is used to define the interface for all emulator controllers.

    All concrete subclasses must accept logger as the first positional argument
    and may accept additional keyword arguments (render_settings, device_serial,
    render_mode, etc.) depending on their needs.
    """

    supported_platforms: list[Platform] = []

    @classmethod
    def is_supported_on_current_platform(cls) -> bool:
        """Check if this emulator is supported on the current platform."""
        return CURRENT_PLATFORM in cls.supported_platforms

    def __init__(self, logger: Logger, *args: object, **kwargs: object) -> None:
        """Initialize emulator controller.

        Args:
            logger: Project Logger for status updates (subclasses take it first).
            *args, **kwargs: Subclass-specific extras (render_settings,
                device_serial, render_mode, ...).

        Raises:
            NotImplementedError: Always raised; this base class must be subclassed.
        """
        raise NotImplementedError

    def __del__(self):
        # Avoid raising in destructor, subclasses may optionally implement cleanup.
        # Allow controllers to opt out by setting "_auto_stop_on_del = False".
        try:
            if getattr(self, "_auto_stop_on_del", True):  # type: ignore[attr-defined]
                self.stop()  # type: ignore[attr-defined]
        except Exception:
            pass

    def create(self):
        """
        This method is used to create the emulator.
        """
        raise NotImplementedError

    def configure(self):
        """
        This method is used to configure the emulator.
        """
        raise NotImplementedError

    def restart(self, *, ready: ReadyCheck | None = None) -> bool:
        """
        Full boot -> configure -> launch Clash -> reach main menu.

        The single boot primitive, called explicitly after construction (and again
        for mid-run recovery). One attempt: it returns True once Clash Royale is
        left on a main menu detectable by check_if_on_clash_main_menu(self), and
        raises EmulatorNotReadyError on any not-ready failure — it never returns
        False.

        Args:
            ready: Optional caller-supplied readiness predicate (the bot passes
                ``check_if_on_clash_main_menu``). Adapters should prefer it over
                their built-in check when provided.
        """
        raise NotImplementedError

    def abort(self) -> None:
        """Best-effort cleanup after a setup/restart failure.

        Default no-op: adapters that may leave device or vendor state behind
        (wm overrides, transport handles, partial VMs) override this. It must be
        safe after a partial setup and must not raise — the caller is already
        handling the original failure.
        """

    def is_reachable(self) -> tuple[bool, str]:
        """Return (ok, reason). Default: a screenshot decodes to a non-empty array."""
        try:
            screenshot = self.screenshot()
        except Exception as e:
            return (False, f"screenshot raised {type(e).__name__}: {e}")
        if screenshot is None or getattr(screenshot, "size", 0) == 0:
            return (False, "screenshot returned empty")
        return (True, "")

    def is_app_installed(self, package: str) -> bool:
        """Return whether the given package is installed on the emulator."""
        raise NotImplementedError

    def start(self):
        """
        This method is used to start the emulator.
        """
        raise NotImplementedError

    def stop(self):
        """
        This method is used to stop the emulator.
        """
        raise NotImplementedError

    def click(
        self,
        x_coord: int,
        y_coord: int,
        clicks: int = 1,
        interval: float = 0.0,
    ):
        """
        This method is used to click on the emulator screen.
        """
        raise NotImplementedError

    @contextmanager
    def card_play(self) -> Iterator[CardTap]:
        """Yield the tap primitive used by one card play.

        The default is a plain ``click()``. An adapter with a faster touch path
        (the emuctl fast session) overrides this context to yield its tap; the
        card-select -> placement sequencing stays in ``play_card`` below, so
        adapters never need to know what a card play means.
        """
        yield self._tap

    def _tap(self, x_coord: int, y_coord: int) -> None:
        """One absolute tap for a card play; overridable transport seam."""
        self.click(x_coord, y_coord)

    def play_card(self, hand: tuple[int, int], play: tuple[int, int]) -> None:
        """Select a hand card, then place it on the arena.

        Fight plays go through this instead of two bare ``click()`` calls so the
        card-select -> placement gap is explicit (and tunable in one place).
        Menus keep using ``click()``.
        """
        with self.card_play() as tap:
            tap(*hand)
            time.sleep(CARD_TO_PLACEMENT_GAP_S)
            tap(*play)

    def swipe(
        self,
        x_coord1: int,
        y_coord1: int,
        x_coord2: int,
        y_coord2: int,
    ):
        """
        This method is used to swipe on the emulator screen.
        """
        raise NotImplementedError

    def screenshot(self) -> np.ndarray:
        """
        This method is used to take a screenshot of the emulator screen.
        """
        raise NotImplementedError

    def install_apk(self, apk_path: str):
        """
        This method is used to install an APK on the emulator.
        """
        raise NotImplementedError

    def start_app(self, package_name: str):
        """
        This method is used to start an app on the emulator.
        """
        raise NotImplementedError
