"""Play-source seam and frame encoding for the fight loop.

A :class:`PlaySource` owns the decision half of a fight: it receives the
captured frame and returns a :class:`PlayAction` for the loop to execute.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

import cv2
import numpy as np

from pyclashbot.bot.coords import ARENA_PLAY_REGION_LTRB

if TYPE_CHECKING:
    from pyclashbot.bot.play_sources.types import PlayAction
    from pyclashbot.utils.logger import Logger

__all__ = [
    "FRAME_H",
    "FRAME_W",
    "EmulatorProtocol",
    "PlaySource",
    "encode_frame_bgr",
]

# Fixed capture geometry used by the bot and by CNP frame messages.
FRAME_W = 419
FRAME_H = 633
# q75 at 4:4:4 chroma keeps the purple hand-card "ready" glow and stays well
# under the CNP 128 KiB frame cap.
JPEG_QUALITY = 75
# CNP arena normalization rect (LTRB), re-exported for callers that only need
# the normalization bounds. Clicks are clamped to PLAYABLE_PLAY_REGION_LTRB.
DEFAULT_PLAY_REGION = ARENA_PLAY_REGION_LTRB
DEFAULT_HZ = 3.0
# Previous-frame replies are bounded by stale_after_s; the newest frame's reply
# is accepted up to response_timeout_s so sustained slowness stays slow-but-playing.
# The clamp still covers one frame plus the wait inside step() (see remote.py):
# 0.75 s is comfortably above the 0.63 s minimum at the 3 Hz / 200 ms defaults.
DEFAULT_STALE_AFTER_S = 0.75
DEFAULT_RESPONSE_TIMEOUT_S = 30.0


class EmulatorProtocol(Protocol):
    """The emulator methods the play sources call."""

    def screenshot(self) -> np.ndarray: ...

    def click(self, x: int, y: int) -> None: ...


class PlaySource(Protocol):
    """A decision source plugged into the fight loop."""

    id: str
    hz: float
    session_id: str | None
    consent_training: bool | None

    def start(
        self,
        *,
        emulator: EmulatorProtocol | None = None,
        logger: Logger | None = None,
        fight_mode: str = "Classic 1v1",
        session_id: str | None = None,
        consent_training: bool | None = None,
    ) -> None: ...

    def step(self, frame_bgr: np.ndarray, seq: int, game_s: float) -> PlayAction | None: ...

    def close(self, outcome: str | None = None) -> None: ...


def encode_frame_bgr(frame_bgr: np.ndarray, *, quality: int = JPEG_QUALITY) -> bytes:
    """Encode a 419x633 BGR frame as JPEG bytes for a CNP ``frame`` message."""
    if frame_bgr is None:
        raise ValueError("frame is required")
    if not isinstance(frame_bgr, np.ndarray) or frame_bgr.ndim != 3 or frame_bgr.shape[2] != 3:
        raise ValueError("frame must be an HxWx3 BGR numpy array")
    if frame_bgr.shape[0] != FRAME_H or frame_bgr.shape[1] != FRAME_W:
        raise ValueError(
            f"frame must be {FRAME_W}x{FRAME_H} (WxH), got {frame_bgr.shape[1]}x{frame_bgr.shape[0]}",
        )
    # Full 4:4:4 chroma: the default 4:2:0 subsampling destroys the saturated
    # purple/pink "card ready" glow the policy uses to spot playable cards.
    params = [
        int(cv2.IMWRITE_JPEG_QUALITY),
        int(quality),
        int(cv2.IMWRITE_JPEG_SAMPLING_FACTOR),
        int(cv2.IMWRITE_JPEG_SAMPLING_FACTOR_444),
    ]
    ok, buffer = cv2.imencode(".jpg", frame_bgr, params)
    if not ok:
        raise ValueError("could not JPEG-encode frame")
    return buffer.tobytes()
