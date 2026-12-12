"""Typed play-source configuration, validation, and construction.

The interface persists user choices as :class:`UIField` values. ``jobs.py`` maps
them into the worker job dictionary, and :class:`PlaySourceConfig` turns that
dictionary into a typed configuration. The fight loop only ever receives the
resulting :class:`PlaySource`.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from pyclashbot.bot.play_sources.heuristic import HeuristicPlaySource
from pyclashbot.bot.play_sources.remote import RemotePlaySource, clashnet_typed_api_available
from pyclashbot.interface.enums import UIField
from pyclashbot.utils.redaction import MIN_REDACTABLE_SECRET_LENGTH

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pyclashbot.bot.play_sources.base import PlaySource

__all__ = [
    "PlaySourceConfig",
    "PlaySourceConfigError",
    "create_play_source",
    "validate_play_source_config",
    "validate_remote_url",
]

_REMOTE_SCHEMES = frozenset({"ws", "wss"})


class PlaySourceConfigError(ValueError):
    """A user-facing problem with the selected play source configuration."""


@dataclass(frozen=True)
class PlaySourceConfig:
    """Typed play-source settings shared by the GUI, worker, and fight loop.

    Remote play is opt-in. When disabled, :func:`create_play_source` returns the
    local heuristic, so the default behaviour is unchanged. The API key is only
    ever passed to the remote source as its bearer token; it is not included in
    logs, statuses, errors, or stats.

    ``remote_fallback_enabled`` opts into the in-process heuristic when the
    remote source cannot connect or fails mid-fight. The Remote tab exposes it as
    a checkbox; the default stays ``False``.
    """

    remote_enabled: bool = False
    remote_url: str = field(default="", repr=False)
    remote_api_key: str = field(default="", repr=False)
    remote_fallback_enabled: bool = False
    random_plays_enabled: bool = False

    @classmethod
    def from_job_dictionary(cls, jobs: Mapping[str, object]) -> PlaySourceConfig:
        """Read a typed configuration from the worker job dictionary."""
        return cls(
            remote_enabled=bool(jobs.get(UIField.REMOTE_PLAY_USER_TOGGLE.value, False)),
            remote_url=_as_str(jobs.get(UIField.REMOTE_PLAY_URL.value)),
            remote_api_key=_as_str(jobs.get(UIField.REMOTE_PLAY_API_KEY.value)),
            # The fallback toggle has no dedicated UI widget wiring beyond the tab
            # checkbox; the key value is shared with UIField.REMOTE_FALLBACK_USER_TOGGLE.
            remote_fallback_enabled=bool(jobs.get(UIField.REMOTE_FALLBACK_USER_TOGGLE.value, False)),
            random_plays_enabled=bool(jobs.get(UIField.RANDOM_PLAYS_USER_TOGGLE.value, False)),
        )


def _as_str(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def validate_remote_url(url: str) -> str:
    """Return the normalized URL or raise a clear user-facing error."""
    candidate = url.strip()
    if not candidate:
        raise PlaySourceConfigError("Remote play is enabled but the WebSocket URL is empty.")
    if any(character.isspace() for character in candidate):
        raise PlaySourceConfigError("Remote play URL must not contain whitespace.")
    try:
        parsed = urlparse(candidate)
        _ = parsed.port  # Accessing the port validates it is a real number in range.
    except ValueError:
        raise PlaySourceConfigError("Remote play URL is malformed.") from None
    host = parsed.hostname
    if parsed.scheme not in _REMOTE_SCHEMES or not parsed.netloc or not host or any(c.isspace() for c in host):
        raise PlaySourceConfigError("Remote play URL must start with ws:// or wss:// and include a host.")
    if parsed.netloc.rsplit("@", 1)[-1].endswith(":"):
        raise PlaySourceConfigError("Remote play URL has an empty port.")
    return candidate


def _is_loopback_host(host: str) -> bool:
    normalized = host.strip("[]").lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def validate_play_source_config(config: PlaySourceConfig) -> None:
    """Validate configuration without connecting to anything."""
    if not config.remote_enabled:
        return
    if config.random_plays_enabled:
        raise PlaySourceConfigError(
            "Remote play cannot be combined with 'Random card plays'. Turn off one of them to start.",
        )
    url = validate_remote_url(config.remote_url)
    api_key = config.remote_api_key.strip()
    if api_key and len(api_key) < MIN_REDACTABLE_SECRET_LENGTH:
        raise PlaySourceConfigError(
            f"Remote play API keys must be at least {MIN_REDACTABLE_SECRET_LENGTH} characters: "
            "shorter keys cannot be redacted from logs.",
        )
    parsed = urlparse(url)
    if api_key and parsed.scheme == "ws" and not _is_loopback_host(parsed.hostname or ""):
        raise PlaySourceConfigError(
            "Remote play sends the API key as a bearer token, so a non-local ws:// URL is insecure. "
            "Use wss:// or remove the API key.",
        )
    if not clashnet_typed_api_available():
        # Packaged builds do not ship the optional transport. Fail before the
        # emulator boots instead of losing battles to a restart loop.
        raise PlaySourceConfigError(
            "Remote play requires clash-net-lib 0.3 or newer with typed decoding. "
            "This build does not ship that dependency: turn remote play off, or install "
            "the 'remote' extra and run from source.",
        )


def create_play_source(config: PlaySourceConfig) -> PlaySource:
    """Build the configured play source; does not connect until ``start()``."""
    validate_play_source_config(config)
    if not config.remote_enabled:
        return HeuristicPlaySource()

    url = config.remote_url.strip()
    api_key = config.remote_api_key.strip() or None
    return RemotePlaySource(
        url,
        auth_token=api_key,
        fallback_enabled=config.remote_fallback_enabled,
    )
