"""Play sources for the fight loop.

``HeuristicPlaySource`` is the built-in in-process heuristic and the default
decision source. ``RemotePlaySource`` sends frames to a CNP v0.2 server and
executes its decisions, with optional fallback to another source.
"""

from __future__ import annotations

from pyclashbot.bot.play_sources.base import (
    DEFAULT_HZ,
    DEFAULT_PLAY_REGION,
    DEFAULT_RESPONSE_TIMEOUT_S,
    DEFAULT_STALE_AFTER_S,
    FRAME_H,
    FRAME_W,
    JPEG_QUALITY,
    EmulatorProtocol,
    PlaySource,
    encode_frame_bgr,
)
from pyclashbot.bot.play_sources.config import (
    PlaySourceConfig,
    PlaySourceConfigError,
    create_play_source,
    validate_play_source_config,
    validate_remote_url,
)
from pyclashbot.bot.play_sources.heuristic import HeuristicPlaySource
from pyclashbot.bot.play_sources.remote import RemotePlaySource
from pyclashbot.bot.play_sources.types import (
    ErrorEnvelope,
    ErrorInfo,
    HeuristicPlaySourceError,
    ModelInfo,
    PlayableMask,
    PlayAction,
    PlayEnvelope,
    PlayKind,
    PlayPayload,
    PlaySourceError,
    RemotePlaySourceError,
    RemotePlaySourceUnavailableError,
)

__all__ = [
    "DEFAULT_HZ",
    "DEFAULT_PLAY_REGION",
    "DEFAULT_RESPONSE_TIMEOUT_S",
    "DEFAULT_STALE_AFTER_S",
    "FRAME_H",
    "FRAME_W",
    "JPEG_QUALITY",
    "EmulatorProtocol",
    "ErrorEnvelope",
    "ErrorInfo",
    "HeuristicPlaySource",
    "HeuristicPlaySourceError",
    "ModelInfo",
    "PlayAction",
    "PlayEnvelope",
    "PlayKind",
    "PlayPayload",
    "PlaySource",
    "PlaySourceConfig",
    "PlaySourceConfigError",
    "PlaySourceError",
    "PlayableMask",
    "RemotePlaySource",
    "RemotePlaySourceError",
    "RemotePlaySourceUnavailableError",
    "create_play_source",
    "default_play_source",
    "encode_frame_bgr",
    "validate_play_source_config",
    "validate_remote_url",
]


def default_play_source() -> PlaySource:
    """Return the default in-process decision source for a fight."""
    return HeuristicPlaySource()
