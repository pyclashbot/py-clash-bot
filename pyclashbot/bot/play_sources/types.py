"""Shared data types for the fight-loop play sources.

``PlayAction`` is the decision exchanged with :class:`PlaySource`. Decoded CNP
wire messages live upstream in ``clashnet.decode``; this module only imports
their types for annotations, so ``clashnet`` stays an optional dependency.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from clashnet.decode import ModelInfo, PlayKind


@dataclass(frozen=True, slots=True)
class PlayAction:
    """One decision returned by a :class:`PlaySource`.

    ``slot`` is the hand slot (0-3). ``x``/``y`` are absolute pixels in the
    419x633 fight capture. ``seq`` matches the frame sequence the decision
    belongs to.
    """

    kind: PlayKind
    slot: int | None = None
    x: int | None = None
    y: int | None = None
    seq: int = 0
    card: str | None = None
    source: str | None = None
    model: ModelInfo | None = None

    @classmethod
    def none(cls, seq: int, *, source: str | None = None) -> PlayAction:
        """Build an explicit no-op decision."""
        return cls(kind="none", seq=seq, source=source)


class PlaySourceError(RuntimeError):
    """A play source could not produce a decision for the fight loop."""


class HeuristicPlaySourceError(PlaySourceError):
    """The heuristic source cannot continue (for example, elixir never arrived)."""


class RemotePlaySourceError(PlaySourceError):
    """Remote decisions failed and no fallback is configured."""


class RemotePlaySourceAuthError(RemotePlaySourceError):
    """The server rejected the remote play credentials (HTTP 401/403)."""


class RemotePlaySourceUpstreamError(RemotePlaySourceError):
    """Remote inference is temporarily unavailable upstream (502/503/504)."""


class RemotePlaySourceUnavailableError(RemotePlaySourceError):
    """The optional ``clashnet`` client is not installed."""
