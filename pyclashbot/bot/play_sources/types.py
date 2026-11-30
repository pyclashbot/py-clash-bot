"""Shared data types for the fight-loop play sources.

``PlayAction`` is the decision exchanged with :class:`PlaySource`. The
``TypedDict``s are the normalized CNP v0.2 wire objects used by the remote
source after parsing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypedDict

type PlayKind = Literal["deploy", "none", "ability"]
type PlayableMask = list[bool] | list[int]


class ModelInfo(TypedDict, total=False):
    """Model identity attached to a remote play."""

    id: str
    name: str
    version: str


class PlayPayload(TypedDict, total=False):
    """The normalized ``play`` object inside a CNP ``play`` envelope."""

    type: PlayKind
    slot: int
    card: str
    xy_px: tuple[float, float]
    xy_norm: tuple[float, float]
    game_s: float
    source: str
    model: ModelInfo


class PlayEnvelope(TypedDict, total=False):
    """A normalized CNP ``play`` message."""

    type: Literal["play"]
    seq: int
    play: PlayPayload
    playable: PlayableMask


class ErrorInfo(TypedDict, total=False):
    """The ``error`` object inside a CNP ``error`` envelope."""

    code: str
    message: str


class ErrorEnvelope(TypedDict, total=False):
    """A normalized CNP ``error`` message."""

    type: Literal["error"]
    seq: int
    error: ErrorInfo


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


class RemotePlaySourceUnavailableError(RemotePlaySourceError):
    """The optional ``clashnet`` client is not installed."""
