"""CNP-backed remote play source.

:class:`RemotePlaySource` sends captured frames to a CNP v0.3 server and turns
its play messages into :class:`PlayAction` decisions, with an optional fallback
source when the connection fails.
"""

from __future__ import annotations

import importlib.util
import inspect
import logging
import re
import time
import traceback
import uuid
from typing import TYPE_CHECKING, Literal, Protocol, TypeGuard, cast

from pyclashbot.bot.coords import ARENA_PLAY_REGION_LTRB, clamp_to_playable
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
from pyclashbot.bot.play_sources.heuristic import HeuristicPlaySource
from pyclashbot.bot.play_sources.types import (
    PlayAction,
    RemotePlaySourceAuthError,
    RemotePlaySourceError,
    RemotePlaySourceUnavailableError,
    RemotePlaySourceUpstreamError,
)
from pyclashbot.utils.redaction import (
    REDACTED,
    endpoint_id,
    redact_secret,
    redaction_segments,
    redaction_values_for_url,
)
from pyclashbot.utils.versioning import __version__

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    import numpy as np
    from clashnet.decode import (
        DecodedErrorMessage,
        DecodedPlay,
        DecodedPlayMessage,
        ModelInfo,
        PlayableMask,
        QueuedServerMessage,
    )
    from clashnet.types import Capabilities, ImageFormat

    from pyclashbot.utils.logger import Logger

__all__ = [
    "DEFAULT_HZ",
    "DEFAULT_PLAY_REGION",
    "DEFAULT_RESPONSE_TIMEOUT_S",
    "DEFAULT_STALE_AFTER_S",
    "FRAME_H",
    "FRAME_W",
    "JPEG_QUALITY",
    "RemotePlaySource",
    "RemotePlaySourceError",
    "RemotePlaySourceUnavailableError",
    "clashnet_typed_api_available",
]

_log = logging.getLogger(__name__)

# How long step() waits for the server's reply before returning no action. At
# ~100 ms cloud RTT this absorbs the reply inside the current tick instead of
# leaving the action queued until the next one.
DEFAULT_REPLY_WAIT_S = 0.2
# Fallback poll for clients without ``wait_for_message`` (the pinned clash-net-lib
# predates it); the library's blocking wait is used whenever it is available.
_REPLY_POLL_INTERVAL_S = 0.001
# Slack on top of one frame plus the reply wait for previous-frame replies, so a
# reply that arrives just as the next tick starts is still inside the window.
_STALE_AFTER_MARGIN_S = 0.1

_MAX_CONNECT_ATTEMPTS = 3
_CONNECT_BACKOFF_S = (0.25, 0.5)
# Floor for a single handshake attempt once the shared budget is spent: a zero
# timeout would fail before the socket is even opened, so the last attempt gets
# a token slice and the handshake still ends within one connect timeout.
_MIN_CONNECT_BUDGET_S = 0.05
_MAX_CONSECUTIVE_TRANSIENT_ERRORS = 3
# Auth requires an explicit HTTP status context or an auth word; websockets'
# InvalidStatus covers every non-101 upgrade response, so it is never a marker.
_AUTH_WORD_MARKERS = ("unauthorized", "forbidden")
_TRANSIENT_WORD_MARKERS = ("upstream_error", "upstream", "no upstreams available", "inference failed")
_HTTP_STATUS_RE = re.compile(r"(?i)\b(?:http|status(?:\s+code)?)\D{0,3}([1-5]\d\d)\b")


def _failure_text(exc: Exception, last_error: str | None) -> str:
    return " ".join(part for part in (str(exc), last_error or "") if part)


def _matches_any(text: str, markers: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in markers)


def _http_status(text: str) -> int | None:
    match = _HTTP_STATUS_RE.search(text)
    return int(match.group(1)) if match is not None else None


def _is_transient_failure_text(text: str) -> bool:
    status = _http_status(text)
    if status is not None and 500 <= status <= 599:
        return True
    return _matches_any(text, _TRANSIENT_WORD_MARKERS)


def _is_auth_failure_text(text: str) -> bool:
    # An explicit 5xx means the credential was accepted and the upstream failed.
    if _is_transient_failure_text(text):
        return False
    if _http_status(text) in (401, 403):
        return True
    return _matches_any(text, _AUTH_WORD_MARKERS)


_REQUIRED_CONTRACT_VERSION = (0, 3)
_TYPED_CLIENT_REQUIREMENT = (
    "remote play requires clash-net-lib >= 0.3 with 'clashnet.decode' typed decoding. "
    "Install or upgrade the optional extra, e.g. pip install 'pyclashbot[remote]'."
)


def _contract_version() -> str | None:
    """Return the installed clash contract version without importing its transport."""
    try:
        from clashnet.version import CONTRACT_VERSION
    except ImportError:
        return None
    return CONTRACT_VERSION


def _contract_version_tuple(version: str) -> tuple[int, int] | None:
    parts = version.split(".")
    try:
        major = int(parts[0])
        minor = int(parts[1]) if len(parts) > 1 else 0
    except (IndexError, ValueError):
        return None
    return major, minor


def _has_typed_decode_module() -> bool:
    """Check for ``clashnet.decode``; safe even when the package is absent."""
    try:
        return importlib.util.find_spec("clashnet.decode") is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def clashnet_typed_api_available() -> bool:
    """Report whether the installed clashnet exposes the typed 0.3 API.

    Only ``clashnet.version`` is imported, so this is safe in a packaged build
    that does not ship the optional transport.
    """
    version = _contract_version()
    if version is None:
        return False
    parsed = _contract_version_tuple(version)
    if parsed is None or parsed < _REQUIRED_CONTRACT_VERSION:
        return False
    return _has_typed_decode_module()


class CnPClient(Protocol):
    """The parts of ``clashnet.client.Client`` this source uses."""

    @property
    def connected(self) -> bool: ...

    @property
    def dropped(self) -> int: ...

    @property
    def unknown_types(self) -> int: ...

    @property
    def last_drop_reason(self) -> str | None: ...

    @property
    def last_error(self) -> str | None: ...

    def connect(self) -> Capabilities | None: ...

    def send_frame(
        self,
        image: bytes,
        *,
        w: int,
        h: int,
        seq: int,
        image_format: ImageFormat,
        frame_ts: int,
        want: Sequence[Literal["state", "play"]],
        consent_training: bool | None,
    ) -> None: ...

    def drain(self) -> list[QueuedServerMessage]: ...

    def close(self) -> None: ...


def _action_messages(
    messages: list[QueuedServerMessage],
) -> list[DecodedPlayMessage | DecodedErrorMessage]:
    """Keep only the decoded messages this source maps to decisions."""
    return [
        cast("DecodedPlayMessage | DecodedErrorMessage", message)
        for message in messages
        if message.get("type") in ("play", "error")
    ]


def _is_error_message(
    message: DecodedPlayMessage | DecodedErrorMessage,
) -> TypeGuard[DecodedErrorMessage]:
    return message.get("type") == "error"


def _is_play_message(
    message: DecodedPlayMessage | DecodedErrorMessage,
) -> TypeGuard[DecodedPlayMessage]:
    return message.get("type") == "play"


class RemotePlaySource:
    """CNP client-backed play source with an optional fallback source.

    ``clashnet`` is optional: constructing this class is free, and the import only
    happens in :meth:`start`. If remote play is selected without the dependency, a
    :class:`RemotePlaySourceUnavailableError` explains how to install it.

    With ``binary_frames=True`` (default) frames use the additive binary raw-JPEG
    transport paired with ``compression=None`` (no permessage-deflate). Older
    ``clashnet`` builds without binary-frame support, or ``binary_frames=False``,
    fall back to JSON text frames with the library's deflate default.
    """

    id = "remote-policy"
    hz: float
    session_id: str | None
    consent_training: bool | None

    def __init__(
        self,
        url: str,
        *,
        session_id: str | None = None,
        consent_training: bool | None = False,
        auth_token: str | None = None,
        auth_header: str = "Authorization",
        hello_metadata: Mapping[str, object] | None = None,
        model_version: str | None = None,
        fallback: PlaySource | None = None,
        fallback_enabled: bool = False,
        stale_after_s: float = DEFAULT_STALE_AFTER_S,
        response_timeout_s: float = DEFAULT_RESPONSE_TIMEOUT_S,
        reply_wait_s: float = DEFAULT_REPLY_WAIT_S,
        hz: float = DEFAULT_HZ,
        jpeg_quality: int = JPEG_QUALITY,
        want: tuple[Literal["state", "play"], ...] = ("play",),
        client_name: str = "py-clash-bot",
        client_version: str = __version__,
        connect_timeout: float = 10.0,
        request_timeout: float = 10.0,
        binary_frames: bool = True,
        client_factory: Callable[..., CnPClient] | None = None,
    ) -> None:
        if not url:
            raise ValueError("url is required")
        if not 0 < hz <= 30:
            raise ValueError("hz must be between 0 and 30")
        if not 0 <= jpeg_quality <= 100:
            raise ValueError("jpeg_quality must be between 0 and 100")
        if stale_after_s < 0:
            raise ValueError("stale_after_s must be non-negative")
        if response_timeout_s <= 0:
            raise ValueError("response_timeout_s must be positive")
        if reply_wait_s < 0:
            raise ValueError("reply_wait_s must be non-negative")
        if "play" not in want:
            raise ValueError("want must include 'play'; this source has no decision to execute otherwise")

        # Clamp the wait to one frame before sizing the window: the window is
        # built from the values step() will actually use, so the ordering can
        # never leave a window narrower than the tick it has to cover.
        max_reply_wait_s = 1.0 / hz
        if reply_wait_s > max_reply_wait_s:
            _log.warning(
                "reply_wait_s=%.3fs is longer than one frame at %.1f Hz; clamping to %.3fs",
                reply_wait_s,
                hz,
                max_reply_wait_s,
            )
            reply_wait_s = max_reply_wait_s
        min_stale_after_s = 1.0 / hz + reply_wait_s + _STALE_AFTER_MARGIN_S
        if stale_after_s < min_stale_after_s:
            _log.warning(
                "stale_after_s=%.3fs cannot cover a %.1f Hz frame plus a %.3fs reply wait; clamping to %.3fs",
                stale_after_s,
                hz,
                reply_wait_s,
                min_stale_after_s,
            )
            stale_after_s = min_stale_after_s

        self.url = url
        self._redaction_values = redaction_values_for_url(url)
        self.session_id = session_id or uuid.uuid4().hex
        self.consent_training = consent_training
        self.auth_token = auth_token
        self.auth_header = auth_header
        self.hello_metadata = dict(hello_metadata or {})
        self.model_version = model_version
        if fallback is not None:
            self.fallback: PlaySource | None = fallback
        elif fallback_enabled:
            self.fallback = HeuristicPlaySource()
        else:
            self.fallback = None
        self.stale_after_s = stale_after_s
        self.response_timeout_s = response_timeout_s
        self.reply_wait_s = reply_wait_s
        self.hz = hz
        self.jpeg_quality = jpeg_quality
        self.want = want
        self.client_name = client_name
        self.client_version = client_version
        self.connect_timeout = connect_timeout
        self.request_timeout = request_timeout
        self.binary_frames = binary_frames
        self.client_factory = client_factory

        self._client: CnPClient | None = None
        self._capabilities: Capabilities | None = None
        self._using_fallback = False
        self._fallback_started = False
        self._latest_seq = -1
        self._last_action_seq = -1
        self._sent_at: dict[int, float] = {}
        self._observed_at: dict[int, float] = {}
        self._last_message_at = 0.0
        self._last_dropped = 0
        self._last_unknown_types = 0
        self._transient_error_count = 0
        self._reply_count = 0
        self._reply_late_count = 0
        self._logger: Logger | None = None
        self._start_emulator: EmulatorProtocol | None = None
        self._start_fight_mode = "Classic 1v1"

    @property
    def using_fallback(self) -> bool:
        """True when the source has handed decisions to its fallback."""
        return self._using_fallback

    @property
    def connected(self) -> bool:
        return self._client is not None and self._client.connected

    @property
    def capabilities(self) -> Capabilities | None:
        """Capabilities advertised in the server's ``hello_ack``, if any."""
        return self._capabilities

    @property
    def dropped(self) -> int:
        """Inbound messages the transport rejected as malformed."""
        client = self._client
        if client is None:
            return self._last_dropped
        return client.dropped

    @property
    def unknown_types(self) -> int:
        """Inbound messages the transport ignored because their type is unknown."""
        client = self._client
        if client is None:
            return self._last_unknown_types
        return client.unknown_types

    @property
    def reply_count(self) -> int:
        """Number of matched reply messages observed with a send timestamp."""
        return self._reply_count

    @property
    def reply_late_count(self) -> int:
        """Replies whose send-to-drain latency exceeded ``reply_wait_s``."""
        return self._reply_late_count

    @property
    def reply_late_rate(self) -> float | None:
        """Fraction of replies slower than ``reply_wait_s``, or ``None`` with no replies."""
        if self._reply_count == 0:
            return None
        return self._reply_late_count / self._reply_count

    def start(
        self,
        *,
        emulator: EmulatorProtocol | None = None,
        logger: Logger | None = None,
        fight_mode: str = "Classic 1v1",
        session_id: str | None = None,
        consent_training: bool | None = None,
    ) -> None:
        self._logger = logger
        self._start_emulator = emulator
        self._start_fight_mode = fight_mode
        if session_id:
            self.session_id = session_id
        if consent_training is not None:
            self.consent_training = consent_training
        self._latest_seq = -1
        self._last_action_seq = -1
        self._sent_at.clear()
        self._observed_at.clear()
        self._using_fallback = False
        self._capabilities = None
        self._last_dropped = 0
        self._last_unknown_types = 0
        self._transient_error_count = 0
        self._reply_count = 0
        self._reply_late_count = 0

        capabilities: Capabilities | None = None
        client: CnPClient | None = None
        caught: Exception | None = None
        failure_text = ""
        auth_failure = False
        upstream_failure = False
        # The handshake as a whole may not outlast one connect timeout, even when
        # the client itself keeps retrying: a user is waiting on a started match.
        connect_deadline = time.monotonic() + self.connect_timeout

        for attempt in range(1, _MAX_CONNECT_ATTEMPTS + 1):
            attempt_client: CnPClient | None = None
            try:
                # Every attempt and every backoff draws on the one budget above,
                # so a stalled handshake cannot spend a fresh timeout per retry.
                remaining_s = max(_MIN_CONNECT_BUDGET_S, connect_deadline - time.monotonic())
                attempt_client = self._build_client(connect_timeout=remaining_s)
                capabilities = attempt_client.connect()
                if capabilities is not None and not capabilities["play"]:
                    raise RemotePlaySourceError("remote server does not advertise play support")
                client = attempt_client
                caught = None
                break
            except Exception as exc:
                caught = exc
                last_error = attempt_client.last_error if attempt_client is not None else None
                failure_text = _failure_text(exc, last_error)
                if attempt_client is not None:
                    self._close_client_handle(attempt_client)
                if _is_auth_failure_text(failure_text):
                    auth_failure = True
                    break
                if not _is_transient_failure_text(failure_text):
                    break
                if attempt >= _MAX_CONNECT_ATTEMPTS:
                    upstream_failure = True
                    break
                backoff_s = _CONNECT_BACKOFF_S[attempt - 1]
                if time.monotonic() + backoff_s >= connect_deadline:
                    upstream_failure = True
                    break
                time.sleep(backoff_s)

        # Re-raise outside the except block on purpose: Python would otherwise
        # chain the original exception, whose message may embed the URL or token.
        if caught is not None:
            if self.fallback is not None:
                self._enter_fallback(caught)
                return
            if isinstance(caught, RemotePlaySourceUnavailableError):
                raise caught
            if auth_failure:
                raise RemotePlaySourceAuthError(self._auth_failure_message(_http_status(failure_text)))
            if upstream_failure:
                raise RemotePlaySourceUpstreamError(self._upstream_failure_message())
            raise RemotePlaySourceError(
                f"could not connect to remote play source {self._safe_url()!r}: {self._redact(str(caught))}",
            )

        assert client is not None
        self._client = client
        self._capabilities = capabilities
        self._last_message_at = time.monotonic()
        self._log(f"Remote play source connected to {self._safe_url()}")

    def step(self, frame_bgr: np.ndarray, seq: int, game_s: float) -> PlayAction | None:
        if self._using_fallback:
            return self.fallback.step(frame_bgr, seq, game_s) if self.fallback is not None else None
        if self._client is None:
            return self._handle_failure(
                RemotePlaySourceError("remote play source is not started"),
                frame_bgr,
                seq,
                game_s,
            )

        caught: Exception | None = None
        try:
            image = encode_frame_bgr(frame_bgr, quality=self.jpeg_quality)
            sent_at = time.monotonic()
            self._sent_at[int(seq)] = sent_at
            self._prune_sent_at()

            self._client.send_frame(
                image,
                w=FRAME_W,
                h=FRAME_H,
                seq=int(seq),
                image_format="jpeg",
                frame_ts=int(time.time() * 1000),
                want=self.want,
                consent_training=self.consent_training,
            )
            messages = self._drain_until_reply(int(seq))
            self._observe_decoder_counters()
            now = time.monotonic()
            # Keep the pre-send latest_seq for every decision this tick: the
            # selector, liveness and the drain must judge the same seq window.
            latest_seq = self._latest_seq
            latest_sent_seq = max(latest_seq, int(seq))
            # Evaluate liveness before selection updates _last_action_seq: a
            # reply that _select_action is about to act on is still a usable
            # reply for the response-timeout clock.
            had_usable_reply = self._has_recent_message(
                messages,
                now,
                latest_seq=latest_seq,
                latest_sent_seq=latest_sent_seq,
                observed_at=self._observed_at,
            )
            action = self._select_action(
                messages,
                latest_seq=latest_seq,
                latest_sent_seq=latest_sent_seq,
                now=now,
                observed_at=self._observed_at,
            )
            self._latest_seq = latest_sent_seq
            if action is not None:
                self._transient_error_count = 0
            elif self._transient_error_count >= _MAX_CONSECUTIVE_TRANSIENT_ERRORS:
                raise RemotePlaySourceUpstreamError(self._upstream_failure_message())
            if had_usable_reply:
                self._last_message_at = now
            elif now - self._last_message_at > self.response_timeout_s:
                raise TimeoutError(
                    f"no usable remote message for {now - self._last_message_at:.1f}s",
                )

            if self._client is None or not self._client.connected:
                raise ConnectionError("remote play source disconnected")
            return action
        except Exception as exc:
            caught = exc

        assert caught is not None
        return self._handle_failure(caught, frame_bgr, seq, game_s)

    def close(self, outcome: str | None = None) -> None:
        if self.reply_wait_s > 0 and self._reply_count and self._reply_late_count:
            rate = self._reply_late_count / self._reply_count
            self._log(
                f"remote play reply-late rate: {self._reply_late_count}/{self._reply_count} "
                f"({rate:.1%}) slower than reply_wait_s={self.reply_wait_s:.3f}s",
            )
        self._close_client()
        if self.fallback is not None and self._fallback_started:
            self.fallback.close(outcome)
            self._fallback_started = False
        self._using_fallback = False
        self._latest_seq = -1
        self._last_action_seq = -1
        self._sent_at.clear()
        self._observed_at.clear()
        self._transient_error_count = 0

    # ---- internals -----------------------------------------------------

    def _safe_url(self) -> str:
        return endpoint_id(self.url)

    def _redact(self, text: str) -> str:
        try:
            redacted: list[str] = []
            for segment in redaction_segments(text):
                if segment.is_url:
                    redacted.append(segment.text)
                    continue
                literal = redact_secret(segment.text, self.auth_token)
                redacted.append(self._redaction_values.redact(literal))
            return "".join(redacted)
        except Exception:
            return REDACTED

    def _format_exception(self, exc: Exception) -> str:
        formatted = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip()
        return self._redact(formatted)

    def _build_client(self, *, connect_timeout: float | None = None) -> CnPClient:
        """Build a client that may spend at most ``connect_timeout`` seconds connecting.

        ``connect_timeout`` is what remains of the handshake budget; the source's
        configured timeout is only the default for a client built outside a
        handshake.
        """
        if connect_timeout is None:
            connect_timeout = self.connect_timeout
        kwargs: dict[str, object] = {
            "session_id": self.session_id,
            "consent_training": self.consent_training,
            "client_name": self.client_name,
            "client_version": self.client_version,
            "connect_timeout": connect_timeout,
            "request_timeout": self.request_timeout,
        }
        extras: dict[str, object] = {
            "headers": self._auth_headers(),
            "hello_metadata": dict(self.hello_metadata),
            "model_version": self.model_version,
        }
        if self.client_factory is not None:
            if self.binary_frames:
                extras["binary_frames"] = True
                extras["compression"] = None
            return self.client_factory(self.url, **kwargs, **extras)

        try:
            from clashnet.client import Client
        except ImportError as exc:
            raise RemotePlaySourceUnavailableError(
                f"remote play requires the optional 'clashnet' package. {_TYPED_CLIENT_REQUIREMENT}",
            ) from exc

        self._ensure_websockets_available()
        self._ensure_typed_client_api(Client)
        # Binary frames and no-deflate are one paired transport choice: only pass
        # both when the installed client supports them; otherwise stay on JSON.
        if self.binary_frames and self._client_supports_binary_frames(Client):
            return Client(
                self.url,
                session_id=self.session_id,
                consent_training=self.consent_training,
                client_name=self.client_name,
                client_version=self.client_version,
                connect_timeout=connect_timeout,
                request_timeout=self.request_timeout,
                # A live battle must not sit inside a handshake retry loop: a dropped
                # connection should surface to step() instead of reconnecting blind.
                reconnect=False,
                headers=self._auth_headers(),
                hello_metadata=dict(self.hello_metadata),
                model_version=self.model_version,
                binary_frames=True,
                compression=None,
            )
        if self.binary_frames:
            _log.debug("installed clashnet lacks binary frame support; using JSON frames")
        return Client(
            self.url,
            session_id=self.session_id,
            consent_training=self.consent_training,
            client_name=self.client_name,
            client_version=self.client_version,
            connect_timeout=connect_timeout,
            request_timeout=self.request_timeout,
            # A live battle must not sit inside a handshake retry loop: a dropped
            # connection should surface to step() instead of reconnecting blind.
            reconnect=False,
            headers=self._auth_headers(),
            hello_metadata=dict(self.hello_metadata),
            model_version=self.model_version,
        )

    @staticmethod
    def _ensure_websockets_available() -> None:
        """Fail clearly before spawning a client thread that would retry forever."""
        try:
            import websockets  # noqa: F401
        except ImportError as exc:
            raise RemotePlaySourceUnavailableError(
                "remote play requires 'websockets'; install 'clash-net-lib[client]', "
                "e.g. pip install 'pyclashbot[remote]'",
            ) from exc

    @staticmethod
    def _client_supports_binary_frames(client_type: type[object]) -> bool:
        """Whether the installed ``Client`` accepts the paired binary/no-deflate options."""
        try:
            parameters = inspect.signature(client_type.__init__).parameters
        except (TypeError, ValueError):
            return False
        return {"binary_frames", "compression"} <= parameters.keys()

    @staticmethod
    def _ensure_typed_client_api(client_type: type[object]) -> None:
        """Fail clearly when the installed ``clashnet`` predates typed decoding.

        The contract version is the primary check; structural checks catch a
        same-version build whose client surface drifted. The message never
        suggests downgrading and stays free of URLs/tokens.
        """
        version = _contract_version()
        parsed = _contract_version_tuple(version) if version is not None else None
        if version is None or parsed is None or parsed < _REQUIRED_CONTRACT_VERSION:
            installed = version or "not installed"
            raise RemotePlaySourceUnavailableError(
                f"{_TYPED_CLIENT_REQUIREMENT} (installed contract version: {installed})",
            )
        if not _has_typed_decode_module():
            raise RemotePlaySourceUnavailableError(_TYPED_CLIENT_REQUIREMENT)
        parameters = inspect.signature(client_type.__init__).parameters
        missing = sorted({"headers", "hello_metadata", "model_version", "reconnect"} - parameters.keys())
        missing.extend(name for name in ("dropped", "unknown_types") if not hasattr(client_type, name))
        if missing:
            raise RemotePlaySourceUnavailableError(
                f"{_TYPED_CLIENT_REQUIREMENT} (installed contract version: {version}; "
                f"Client is missing {', '.join(missing)})",
            )

    @staticmethod
    def _auth_failure_message(status: int | None) -> str:
        detail = f" (HTTP {status})" if status in (401, 403) else ""
        return f"the server rejected the remote play credentials{detail}; check the API key"

    @staticmethod
    def _upstream_failure_message() -> str:
        return "remote inference is unavailable right now (upstream 503); retry shortly"

    def _auth_headers(self) -> dict[str, str]:
        if not self.auth_token:
            return {}
        token = self.auth_token.strip()
        value = token if " " in token else f"Bearer {token}"
        return {self.auth_header: value}

    def _drain_until_reply(self, seq: int) -> list[DecodedPlayMessage | DecodedErrorMessage]:
        """Collect decoded messages, waiting briefly for the reply to ``seq``.

        Returns as soon as the selector can accept a queued reply: a reply for
        the newest frame already answered, or a fresh previous-frame reply.
        Waiting longer for a reply that arrives after ``reply_wait_s`` only costs
        latency; a late reply for the newest frame is picked up on the next tick
        as long as it is still inside ``response_timeout_s``.

        Uses the transport's blocking ``wait_for_message(timeout)`` when present
        (event-driven, no sleep loop); older clients fall back to a <=1 ms poll.
        Returns ``reply_wait_s=0`` non-blocking drain behaviour, and stops waiting
        as soon as the client reports a disconnect (``step`` then raises).
        """
        client = self._client
        if client is None:
            return []

        wait_s = self.reply_wait_s
        latest_seq = self._latest_seq
        latest_sent_seq = max(latest_seq, seq)
        deadline = time.monotonic() + wait_s
        messages: list[DecodedPlayMessage | DecodedErrorMessage] = []
        pending: list[QueuedServerMessage] = []
        wait_for_message = cast(
            "Callable[[float | None], QueuedServerMessage | None] | None",
            getattr(client, "wait_for_message", None),
        )
        while True:
            observed_at = time.monotonic()
            raw = [*pending, *client.drain()]
            pending.clear()
            batch = _action_messages(raw)
            for message in batch:
                self._remember_observed_at(message, observed_at)
                self._record_reply_latency(message, observed_at)
            messages.extend(batch)
            if wait_s <= 0:
                return messages
            if self._has_actionable_reply(
                messages,
                latest_seq=latest_seq,
                latest_sent_seq=latest_sent_seq,
                now=observed_at,
                observed_at=self._observed_at,
            ):
                return messages
            if not client.connected:
                return messages
            remaining = deadline - observed_at
            if remaining <= 0:
                return messages
            if wait_for_message is not None:
                waited = wait_for_message(remaining)
                if waited is not None:
                    pending.append(waited)
            else:
                time.sleep(min(_REPLY_POLL_INTERVAL_S, remaining))

    def _record_reply_latency(
        self,
        message: DecodedPlayMessage | DecodedErrorMessage,
        observed_at: float,
    ) -> None:
        """Count send-to-drain reply latency and flag replies past ``reply_wait_s``."""
        seq = message.get("seq")
        if not isinstance(seq, int):
            return
        sent = self._sent_at.get(seq)
        if sent is None:
            return
        self._reply_count += 1
        if observed_at - sent > self.reply_wait_s:
            self._reply_late_count += 1

    def _has_actionable_reply(
        self,
        messages: list[DecodedPlayMessage | DecodedErrorMessage],
        *,
        latest_seq: int,
        latest_sent_seq: int,
        now: float,
        observed_at: Mapping[int, float] | None = None,
    ) -> bool:
        """True when the queued messages already answer the current frame.

        Uses the same acceptance rule as ``_select_action``, so the wait can only
        be cut short by a message the selector will actually act on (or whose
        error it will surface).
        """
        return self._has_usable_reply(
            messages,
            latest_seq=latest_seq,
            latest_sent_seq=latest_sent_seq,
            now=now,
            observed_at=observed_at,
        )

    def _has_usable_reply(
        self,
        messages: list[DecodedPlayMessage | DecodedErrorMessage],
        *,
        latest_seq: int,
        latest_sent_seq: int,
        now: float,
        observed_at: Mapping[int, float] | None = None,
    ) -> bool:
        newest_sent = max(latest_seq, latest_sent_seq)
        newest_reply_seq = self._newest_reply_seq(
            messages,
            latest_seq=latest_seq,
            newest_sent=newest_sent,
        )
        return any(
            self._is_usable_reply(
                message,
                latest_seq=latest_seq,
                newest_sent=newest_sent,
                now=now,
                observed_at=observed_at,
                newest_reply_seq=newest_reply_seq,
            )
            for message in messages
        )

    def _newest_reply_seq(
        self,
        messages: list[DecodedPlayMessage | DecodedErrorMessage],
        *,
        latest_seq: int,
        newest_sent: int,
    ) -> int | None:
        """Highest reply seq in the batch that is not superseded, future or replayed."""
        newest: int | None = None
        for message in messages:
            seq = message.get("seq")
            if not isinstance(seq, int):
                continue
            if _is_error_message(message):
                # Only an error for the current frame is a usable error reply;
                # it still makes any lower-seq play a previous-frame reply.
                if seq != newest_sent:
                    continue
            elif _is_play_message(message):
                if seq < latest_seq or seq > newest_sent or seq <= self._last_action_seq:
                    continue
            else:
                continue
            if newest is None or seq > newest:
                newest = seq
        return newest

    def _is_usable_reply(
        self,
        message: DecodedPlayMessage | DecodedErrorMessage,
        *,
        latest_seq: int,
        newest_sent: int,
        now: float,
        observed_at: Mapping[int, float] | None = None,
        newest_reply_seq: int | None = None,
    ) -> bool:
        """The single acceptance rule for draining, liveness and selection.

        Play replies must answer a frame in ``[latest_seq, newest_sent]``
        (never superseded by the newest completed frame and never a future seq),
        must not replay an already-actioned seq, and must arrive within
        ``response_timeout_s`` of their send. The newest frame's reply (the
        highest-seq usable reply in the batch, typically the newest completed
        frame from the previous tick) is accepted regardless of ``stale_after_s``
        so a sustained slow link keeps playing instead of skipping every tick;
        ``stale_after_s`` only bounds older previous-frame replies in the same
        batch. Errors are fatal only for the current/newest frame.
        """
        if _is_error_message(message):
            # Only errors for the current/newest frame are fatal; a late error
            # for a frame we already moved past or a future error is not.
            error_seq = message.get("seq")
            return error_seq is None or error_seq == newest_sent
        if not _is_play_message(message):
            return False
        seq = message.get("seq")
        if not isinstance(seq, int):
            return False
        if seq < latest_seq or seq > newest_sent:
            return False
        if seq <= self._last_action_seq:
            return False
        sent = self._sent_at.get(seq)
        if sent is None:
            return True
        reference = now if observed_at is None else observed_at.get(seq, now)
        age = reference - sent
        if age > self.response_timeout_s:
            return False
        if newest_reply_seq is not None and seq < newest_reply_seq:
            return age <= self.stale_after_s
        return True

    def _remember_observed_at(
        self,
        message: DecodedPlayMessage | DecodedErrorMessage,
        observed_at: float,
    ) -> None:
        """Record when each play frame was first drained, for freshness checks."""
        if not _is_play_message(message):
            return
        message_seq = message.get("seq")
        if isinstance(message_seq, int):
            self._observed_at.setdefault(message_seq, observed_at)

    def _select_action(
        self,
        messages: list[DecodedPlayMessage | DecodedErrorMessage],
        *,
        latest_seq: int,
        now: float,
        latest_sent_seq: int | None = None,
        observed_at: Mapping[int, float] | None = None,
    ) -> PlayAction | None:
        selected: PlayAction | None = None
        newest_sent = latest_seq if latest_sent_seq is None else max(latest_seq, latest_sent_seq)
        newest_reply_seq = self._newest_reply_seq(
            messages,
            latest_seq=latest_seq,
            newest_sent=newest_sent,
        )
        for message in messages:
            if _is_error_message(message):
                if not self._is_usable_reply(
                    message,
                    latest_seq=latest_seq,
                    newest_sent=newest_sent,
                    now=now,
                    observed_at=observed_at,
                    newest_reply_seq=newest_reply_seq,
                ):
                    continue
                error = message.get("error")
                code = error.get("code", "error")
                detail = error.get("message", "")
                error_text = f"{code}: {detail}"
                if _is_transient_failure_text(error_text):
                    # Cold upstream: skip the tick with zero added latency and let
                    # step() decide when the consecutive count trips.
                    self._transient_error_count += 1
                    continue
                raise RemotePlaySourceError(self._redact(f"remote error {code}: {detail}"))

            if _is_play_message(message):
                # Same acceptance rule as the drain and the liveness check: a frame
                # outside [latest_seq, newest_sent], already actioned, past the
                # response timeout, or an older reply beyond stale_after_s is
                # dropped here and must not count elsewhere.
                if not self._is_usable_reply(
                    message,
                    latest_seq=latest_seq,
                    newest_sent=newest_sent,
                    now=now,
                    observed_at=observed_at,
                    newest_reply_seq=newest_reply_seq,
                ):
                    continue
                seq = message.get("seq")
                if not isinstance(seq, int):
                    continue
                play = message.get("play")
                if play is None:
                    continue
                action = self._action_from_play(
                    play,
                    seq,
                    playable=message.get("playable"),
                    envelope_model=message.get("model"),
                )
                # Keep the freshest accepted action regardless of arrival order.
                if action is not None and (selected is None or seq > selected.seq):
                    selected = action
        if selected is not None:
            self._last_action_seq = max(self._last_action_seq, selected.seq)
        return selected

    def _action_from_play(
        self,
        play: DecodedPlay,
        seq: int,
        *,
        playable: PlayableMask | None = None,
        envelope_model: ModelInfo | None = None,
    ) -> PlayAction | None:
        kind = play["type"]
        source = play.get("source") or self.id
        # The documented envelope form puts model identity on the play message;
        # an in-play model (older servers) wins when both are present.
        model = play.get("model") or envelope_model
        card = play.get("card")

        if kind == "none":
            return PlayAction.none(seq, source=source)

        if kind == "deploy":
            coords = self._coords(play, deploy=True)
            slot = play.get("slot")
            if slot is None or not 0 <= slot <= 3 or coords is None:
                return None
            if not self._slot_is_playable(slot, playable):
                return PlayAction.none(seq, source=source)
            return PlayAction(
                kind="deploy",
                slot=slot,
                x=coords[0],
                y=coords[1],
                seq=seq,
                card=card,
                source=source,
                model=model,
            )
        if kind == "ability":
            # The fight loop triggers the ability without coordinates; computing
            # and discarding them only invited inconsistent clamping.
            return PlayAction(
                kind="ability",
                x=None,
                y=None,
                seq=seq,
                card=card,
                source=source,
                model=model,
            )
        return None

    @staticmethod
    def _slot_is_playable(slot: int, playable: PlayableMask | None) -> bool:
        """Validate a deploy slot against the canonical 4-slot ``playable`` mask.

        The decoder emits a 4-bool tuple (or omits the field); callers validate
        ``0 <= slot <= 3`` first. ``None`` means the server did not send the
        field, so the client falls back to its own check.
        """
        if playable is None:
            return True
        return playable[slot]

    @staticmethod
    def _coords(play: DecodedPlay, *, deploy: bool = False) -> tuple[int, int] | None:
        xy_px = play.get("xy_px")
        if xy_px is not None:
            x, y = round(xy_px[0]), round(xy_px[1])
            if deploy:
                # Never let a bad/mock server deploy onto menu/UI controls.
                return clamp_to_playable((x, y))
            return min(max(x, 0), FRAME_W - 1), min(max(y, 0), FRAME_H - 1)

        xy_norm = play.get("xy_norm")
        if xy_norm is not None:
            xn, yn = xy_norm
            x0, y0, x1, y1 = ARENA_PLAY_REGION_LTRB
            x = round(x0 + min(max(xn, 0.0), 1.0) * (x1 - x0))
            y = round(y0 + min(max(yn, 0.0), 1.0) * (y1 - y0))
            # Normalized coordinates span the arena rect, but only the playable
            # sub-rectangle is safe to click.
            return clamp_to_playable((x, y))
        return None

    def _has_recent_message(
        self,
        messages: list[DecodedPlayMessage | DecodedErrorMessage],
        now: float,
        *,
        latest_seq: int,
        latest_sent_seq: int,
        observed_at: Mapping[int, float] | None = None,
    ) -> bool:
        """True when the server sent a reply the selector can still accept.

        Uses the same acceptance rule as ``_select_action``: superseded, future,
        replayed, or timed-out replies must not keep the response timeout from
        firing forever.
        """
        return self._has_usable_reply(
            messages,
            latest_seq=latest_seq,
            latest_sent_seq=latest_sent_seq,
            now=now,
            observed_at=observed_at,
        )

    def _prune_sent_at(self) -> None:
        if len(self._sent_at) <= 64:
            return
        cutoff = self._latest_seq - 16
        self._sent_at = {seq: sent for seq, sent in self._sent_at.items() if seq >= cutoff}
        self._observed_at = {seq: seen for seq, seen in self._observed_at.items() if seq >= cutoff}

    def _handle_failure(
        self,
        exc: Exception,
        frame_bgr: np.ndarray,
        seq: int,
        game_s: float,
    ) -> PlayAction | None:
        if self.fallback is None:
            # Called outside the except block on purpose: raising here attaches no
            # __context__/__cause__, so an original exception that embeds the URL
            # or token is never chained onto the user-visible error.
            if isinstance(exc, RemotePlaySourceAuthError | RemotePlaySourceUpstreamError):
                raise exc
            raise RemotePlaySourceError(f"remote play failed: {self._redact(str(exc))}")
        self._enter_fallback(exc)
        return self.fallback.step(frame_bgr, seq, game_s)

    def _observe_decoder_counters(self) -> None:
        """Log decoder counters once per increase; messages are redacted."""
        client = self._client
        if client is None:
            return
        dropped = int(client.dropped)
        if dropped > self._last_dropped:
            reason = client.last_drop_reason
            detail = f" ({reason})" if reason else ""
            self._log(
                f"the server sent {dropped - self._last_dropped} undecodable messages{detail}",
                level=logging.WARNING,
            )
            self._last_dropped = dropped
        unknown = int(client.unknown_types)
        if unknown > self._last_unknown_types:
            self._log(
                f"the server sent {unknown - self._last_unknown_types} messages of unknown type",
                level=logging.DEBUG,
            )
            self._last_unknown_types = unknown

    def _enter_fallback(self, exc: Exception) -> None:
        if self._using_fallback:
            return
        self._close_client()
        self._using_fallback = True
        if self.fallback is not None and not self._fallback_started:
            self.fallback.start(
                emulator=self._start_emulator,
                logger=self._logger,
                fight_mode=self._start_fight_mode,
                session_id=self.session_id,
                consent_training=self.consent_training,
            )
            self._fallback_started = True
        detail = self._redact(str(exc))
        self._log(
            f"Remote play unavailable ({detail}); falling back to {self.fallback.id if self.fallback else 'none'}"
        )

    def _close_client_handle(self, client: CnPClient) -> None:
        try:
            client.close()
        except Exception as exc:
            _log.debug("error closing remote play client:\n%s", self._format_exception(exc))

    def _close_client(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            self._close_client_handle(client)

    def _log(self, message: str, *, level: int = logging.INFO) -> None:
        message = self._redact(message)
        _log.log(level, message)
        logger = self._logger
        if logger is None:
            return
        try:
            logger.log(message)
        except Exception as exc:
            _log.debug("error writing to bot logger:\n%s", self._format_exception(exc))
