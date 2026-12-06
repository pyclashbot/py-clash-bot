"""CNP-backed remote play source.

:class:`RemotePlaySource` sends captured frames to a CNP v0.2 server and turns
its play messages into :class:`PlayAction` decisions, with an optional fallback
source when the connection fails.
"""

from __future__ import annotations

import logging
import time
import traceback
import uuid
from typing import TYPE_CHECKING, Literal, Protocol, cast
from urllib.parse import unquote, urlsplit

import numpy as np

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
    ErrorEnvelope,
    ErrorInfo,
    ModelInfo,
    PlayableMask,
    PlayAction,
    PlayEnvelope,
    PlayPayload,
    RemotePlaySourceError,
    RemotePlaySourceUnavailableError,
)
from pyclashbot.utils.redaction import (
    MIN_REDACTABLE_SECRET_LENGTH,
    REDACTED,
    endpoint_id,
    redact_secret,
    redaction_segments,
)
from pyclashbot.utils.versioning import __version__

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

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
    "safe_display_url",
]

_log = logging.getLogger(__name__)

# How long step() waits for the server's reply before returning no action. At
# ~100 ms cloud RTT this absorbs the reply inside the current tick instead of
# leaving the action queued until the next one.
DEFAULT_REPLY_WAIT_S = 0.2
_REPLY_POLL_INTERVAL_S = 0.01
_DEFAULT_URL_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}


def _case_variants(value: str) -> set[str]:
    return {value, value.lower(), value.upper(), value.capitalize()}


def safe_display_url(url: str) -> str:
    """Return a stable redacted endpoint ID without exposing any URL component."""
    return endpoint_id(url)


def _sensitive_url_values(url: str) -> set[str]:
    """Collect the configured URL and its credential-bearing components."""
    values = {url, url.rstrip("/")}
    try:
        parsed = urlsplit(url)
    except (ValueError, UnicodeError):
        return {value for value in values if value}
    if parsed.username is not None or parsed.password is not None:
        userinfo = parsed.netloc.rsplit("@", 1)[0]
        values.update({userinfo, unquote(userinfo)})
    for component in (parsed.username, parsed.password):
        if component is not None:
            values.update({component, unquote(component)})

    host = parsed.hostname
    if host:
        raw_host = parsed.netloc.rsplit("@", 1)[-1]
        if raw_host.startswith("["):
            bracket_end = raw_host.find("]")
            raw_host = raw_host[: bracket_end + 1] if bracket_end != -1 else raw_host
        elif ":" in raw_host:
            raw_host = raw_host.rsplit(":", 1)[0]
        try:
            parsed_port = parsed.port
        except ValueError:
            parsed_port = None
        port = parsed_port if parsed_port is not None else _DEFAULT_URL_PORTS.get(parsed.scheme.lower())
        hostish = {parsed.netloc, host, raw_host}
        if port is not None:
            for candidate in (host, raw_host):
                if ":" in candidate and not candidate.startswith("["):
                    hostish.add(f"[{candidate}]:{port}")
                else:
                    hostish.add(f"{candidate}:{port}")
        for candidate in hostish:
            values.update(_case_variants(candidate))

    if parsed.query:
        values.add(parsed.query)
        values.add(unquote(parsed.query))
        for part in parsed.query.split("&"):
            values.add(part)
            if "=" in part:
                query_value = part.split("=", 1)[1]
                values.update({query_value, unquote(query_value)})
    if parsed.fragment:
        values.update({parsed.fragment, unquote(parsed.fragment)})
    if parsed.path and parsed.path != "/":
        values.update({parsed.path, unquote(parsed.path)})
    return {value for value in values if value}


class _Connection(Protocol):
    """Opaque transport connection handle."""


class CnPClient(Protocol):
    """The parts of ``clashnet.client.Client`` this source uses."""

    connected: bool

    def connect(self) -> Mapping[str, object] | None: ...

    def send_frame(
        self,
        image: bytes,
        *,
        w: int,
        h: int,
        seq: int,
        image_format: str,
        frame_ts: int,
        want: tuple[Literal["state", "play"], ...],
        consent_training: bool | None,
    ) -> None: ...

    def drain(self) -> list[Mapping[str, object]]: ...

    def close(self) -> None: ...


class _ClientBase(Protocol):
    """Subclassable surface of the reference client used by ``_extended_client``."""

    def _open(self) -> _Connection: ...

    def _send(self, connection: _Connection, message: Mapping[str, object]) -> None: ...


def _parse_coord_pair(raw: Mapping[str, object], key: str) -> tuple[float, float] | None:
    value = raw.get(key)
    if not isinstance(value, list | tuple) or len(value) != 2:
        return None
    first, second = value[0], value[1]
    if isinstance(first, bool) or not isinstance(first, int | float):
        return None
    if isinstance(second, bool) or not isinstance(second, int | float):
        return None
    return float(first), float(second)


def _parse_model(raw: Mapping[str, object]) -> ModelInfo | None:
    info: ModelInfo = {}
    model_id = raw.get("id")
    if isinstance(model_id, str):
        info["id"] = model_id
    name = raw.get("name")
    if isinstance(name, str):
        info["name"] = name
    version = raw.get("version")
    if isinstance(version, str):
        info["version"] = version
    return info or None


def _parse_play(raw: Mapping[str, object]) -> PlayPayload | None:
    play: PlayPayload = {}
    kind = raw.get("type")
    if kind == "deploy":
        play["type"] = "deploy"
    elif kind == "none":
        play["type"] = "none"
    elif kind == "ability":
        play["type"] = "ability"
    else:
        return None

    slot = raw.get("slot")
    if isinstance(slot, int) and not isinstance(slot, bool):
        play["slot"] = slot
    card = raw.get("card")
    if isinstance(card, str):
        play["card"] = card
    source = raw.get("source")
    if isinstance(source, str):
        play["source"] = source
    game_s = raw.get("game_s")
    if isinstance(game_s, int | float) and not isinstance(game_s, bool):
        play["game_s"] = float(game_s)
    xy_px = _parse_coord_pair(raw, "xy_px")
    if xy_px is not None:
        play["xy_px"] = xy_px
    xy_norm = _parse_coord_pair(raw, "xy_norm")
    if xy_norm is not None:
        play["xy_norm"] = xy_norm
    model_raw = raw.get("model")
    if isinstance(model_raw, dict):
        model = _parse_model(cast("Mapping[str, object]", model_raw))
        if model is not None:
            play["model"] = model
    return play


def _parse_playable(raw: Mapping[str, object]) -> PlayableMask | None:
    value = raw.get("playable")
    if not isinstance(value, list):
        return None
    if all(isinstance(entry, bool) for entry in value):
        return [entry for entry in value if isinstance(entry, bool)]
    allowed = [entry for entry in value if isinstance(entry, int) and not isinstance(entry, bool)]
    if len(allowed) != len(value):
        return None
    return allowed


def _parse_message(raw: Mapping[str, object]) -> PlayEnvelope | ErrorEnvelope | None:
    kind = raw.get("type")
    if kind == "error":
        error: ErrorInfo = {}
        error_raw = raw.get("error")
        if isinstance(error_raw, dict):
            error_map = cast("Mapping[str, object]", error_raw)
            code = error_map.get("code")
            if isinstance(code, str):
                error["code"] = code
            message = error_map.get("message")
            if isinstance(message, str):
                error["message"] = message
        envelope: ErrorEnvelope = {"type": "error", "error": error}
        seq = raw.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool):
            envelope["seq"] = seq
        return envelope

    if kind != "play":
        return None
    seq = raw.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool):
        return None
    play_raw = raw.get("play")
    if not isinstance(play_raw, dict):
        return None
    play = _parse_play(cast("Mapping[str, object]", play_raw))
    if play is None:
        return None
    play_envelope: PlayEnvelope = {"type": "play", "seq": seq, "play": play}
    playable = _parse_playable(raw)
    if playable is not None:
        play_envelope["playable"] = playable
    return play_envelope


class RemotePlaySource:
    """CNP client-backed play source with an optional fallback source.

    ``clashnet`` is optional: constructing this class is free, and the import only
    happens in :meth:`start`. If remote play is selected without the dependency, a
    :class:`RemotePlaySourceUnavailableError` explains how to install it.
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

        min_stale_after_s = 1.0 / hz
        if stale_after_s < min_stale_after_s:
            _log.warning(
                "stale_after_s=%.3fs is shorter than one frame at %.1f Hz; clamping to %.3fs",
                stale_after_s,
                hz,
                min_stale_after_s,
            )
            stale_after_s = min_stale_after_s

        self.url = url
        self._redaction_values = _sensitive_url_values(url)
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
        self.client_factory = client_factory

        self._client: CnPClient | None = None
        self._using_fallback = False
        self._fallback_started = False
        self._latest_seq = -1
        self._last_action_seq = -1
        self._sent_at: dict[int, float] = {}
        self._last_message_at = 0.0
        self._logger: Logger | None = None
        self._start_emulator: EmulatorProtocol | None = None
        self._start_fight_mode = "Classic 1v1"

    @property
    def using_fallback(self) -> bool:
        """True when the source has handed decisions to its fallback."""
        return self._using_fallback

    @property
    def connected(self) -> bool:
        return self._client is not None and bool(getattr(self._client, "connected", False))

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
        self._using_fallback = False

        caught: Exception | None = None
        try:
            client = self._build_client()
            client.connect()
        except Exception as exc:
            self._client = None
            caught = exc

        if caught is not None:
            if self.fallback is not None:
                self._enter_fallback(caught)
                return
            if isinstance(caught, RemotePlaySourceUnavailableError):
                raise caught
            raise RemotePlaySourceError(
                f"could not connect to remote play source {self._safe_url()!r}: {self._redact(str(caught))}",
            )

        self._client = client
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
            now = time.monotonic()
            # Actions for the frame just sent (or the previous one) are still
            # fresh; anything older than the last completed frame is stale.
            action = self._select_action(
                messages,
                latest_seq=self._latest_seq,
                latest_sent_seq=max(self._latest_seq, int(seq)),
                now=now,
            )
            self._latest_seq = max(self._latest_seq, int(seq))
            if messages:
                self._last_message_at = now
            elif now - self._last_message_at > self.response_timeout_s:
                raise TimeoutError(
                    f"no remote message for {now - self._last_message_at:.1f}s",
                )

            if not bool(getattr(self._client, "connected", False)):
                raise ConnectionError("remote play source disconnected")
            return action
        except Exception as exc:
            caught = exc

        assert caught is not None
        return self._handle_failure(caught, frame_bgr, seq, game_s)

    def close(self, outcome: str | None = None) -> None:
        self._close_client()
        if self.fallback is not None and self._fallback_started:
            self.fallback.close(outcome)
            self._fallback_started = False
        self._using_fallback = False
        self._latest_seq = -1
        self._last_action_seq = -1
        self._sent_at.clear()

    # ---- internals -----------------------------------------------------

    def _safe_url(self) -> str:
        return safe_display_url(self.url)

    def _redact(self, text: str) -> str:
        try:
            redacted: list[str] = []
            for segment in redaction_segments(text):
                if segment.is_url:
                    redacted.append(segment.text)
                    continue
                literal = redact_secret(segment.text, self.auth_token)
                for value in sorted(self._redaction_values, key=len, reverse=True):
                    if len(value) < MIN_REDACTABLE_SECRET_LENGTH:
                        continue
                    literal = literal.replace(value, REDACTED)
                redacted.append(literal)
            return "".join(redacted)
        except Exception:
            return REDACTED

    def _format_exception(self, exc: Exception) -> str:
        formatted = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip()
        return self._redact(formatted)

    def _build_client(self) -> CnPClient:
        kwargs: dict[str, object] = {
            "session_id": self.session_id,
            "consent_training": self.consent_training,
            "client_name": self.client_name,
            "client_version": self.client_version,
            "connect_timeout": self.connect_timeout,
            "request_timeout": self.request_timeout,
        }
        extras: dict[str, object] = {
            "headers": self._auth_headers(),
            "hello_metadata": dict(self.hello_metadata),
            "model_version": self.model_version,
        }
        if self.client_factory is not None:
            return self.client_factory(self.url, **kwargs, **extras)

        try:
            from clashnet.client import Client
        except ImportError as exc:
            raise RemotePlaySourceUnavailableError(
                "remote play requires the optional 'clashnet' package; "
                "install the remote extra, e.g. pip install 'pyclashbot[remote]'",
            ) from exc

        if not self.auth_token and not self.hello_metadata and not self.model_version:
            return cast(
                "CnPClient",
                Client(
                    self.url,
                    session_id=self.session_id,
                    consent_training=self.consent_training,
                    client_name=self.client_name,
                    client_version=self.client_version,
                    connect_timeout=self.connect_timeout,
                    request_timeout=self.request_timeout,
                ),
            )
        self._ensure_websockets_available()
        return self._extended_client(Client)(self.url, **kwargs)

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

    def _extended_client(self, base: type[_ClientBase]) -> Callable[..., CnPClient]:
        """Subclass the reference client to add an auth header / hello metadata."""
        headers = self._auth_headers()
        hello_metadata = {
            key: value for key, value in self.hello_metadata.items() if key not in {"v", "type", "session_id", "client"}
        }
        model_version = self.model_version

        class _ExtendedClient(base):
            def _open(self) -> _Connection:
                try:
                    from websockets.sync.client import connect
                except ImportError as exc:
                    raise RemotePlaySourceUnavailableError(
                        "remote play requires 'websockets'; install clash-net-lib[client]",
                    ) from exc
                if headers:
                    return cast(
                        "_Connection",
                        connect(
                            self.url,
                            max_size=1 << 20,
                            open_timeout=self.connect_timeout,
                            additional_headers=headers,
                        ),
                    )
                return cast(
                    "_Connection",
                    connect(
                        self.url,
                        max_size=1 << 20,
                        open_timeout=self.connect_timeout,
                    ),
                )

            def _send(self, connection: _Connection, message: Mapping[str, object]) -> None:
                outbound = dict(message)
                if outbound.get("type") == "hello":
                    outbound.update(hello_metadata)
                    client_raw = outbound.get("client")
                    client_info = dict(client_raw) if isinstance(client_raw, dict) else {}
                    if model_version:
                        client_info["model_version"] = model_version
                    outbound["client"] = client_info
                super()._send(connection, outbound)

        return cast("Callable[..., CnPClient]", _ExtendedClient)

    def _auth_headers(self) -> dict[str, str]:
        if not self.auth_token:
            return {}
        token = self.auth_token.strip()
        value = token if " " in token else f"Bearer {token}"
        return {self.auth_header: value}

    def _drain_until_reply(self, seq: int) -> list[PlayEnvelope | ErrorEnvelope]:
        """Collect messages, waiting briefly for the reply to ``seq``.

        Returns as soon as a play (or fatal error) for ``seq`` arrives, so a
        ~100 ms cloud round trip no longer costs a full fight-loop tick.
        ``reply_wait_s=0`` keeps the old non-blocking drain behaviour.
        """
        client = self._client
        if client is None:
            return []

        wait_s = self.reply_wait_s
        deadline = time.monotonic() + wait_s
        messages: list[PlayEnvelope | ErrorEnvelope] = []
        while True:
            messages.extend(message for raw in client.drain() if (message := _parse_message(raw)) is not None)
            if wait_s <= 0 or any(self._is_reply_for(message, seq) for message in messages):
                return messages
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return messages
            time.sleep(min(_REPLY_POLL_INTERVAL_S, remaining))

    @staticmethod
    def _is_reply_for(message: PlayEnvelope | ErrorEnvelope, seq: int) -> bool:
        if message.get("type") == "error":
            error_seq = message.get("seq")
            return error_seq is None or error_seq == seq
        return message.get("type") == "play" and message.get("seq") == seq

    def _select_action(
        self,
        messages: list[PlayEnvelope | ErrorEnvelope],
        *,
        latest_seq: int,
        now: float,
        latest_sent_seq: int | None = None,
    ) -> PlayAction | None:
        selected: PlayAction | None = None
        newest_sent = latest_seq if latest_sent_seq is None else max(latest_seq, latest_sent_seq)
        for message in messages:
            if message.get("type") == "error":
                # Only errors for the current/newest frame are fatal; a late error
                # for a frame we already moved past must not abort the fight.
                error_seq = message.get("seq")
                if error_seq is not None and error_seq < newest_sent:
                    continue
                error = message.get("error")
                code = error.get("code", "error") if error is not None else "error"
                detail = error.get("message", "") if error is not None else ""
                raise RemotePlaySourceError(f"remote error {code}: {self._redact(detail)}")

            seq = message.get("seq")
            if seq is None:
                continue
            # A malformed server can report a seq we have not sent yet. Accepting
            # it would poison _last_action_seq and suppress every real action.
            if seq > newest_sent:
                continue
            # Drop actions for a frame older than the newest completed frame, and
            # never replay an action we already returned.
            if seq < latest_seq or seq <= self._last_action_seq:
                continue
            sent = self._sent_at.get(seq)
            if sent is not None and now - sent > self.stale_after_s:
                continue
            play = message.get("play")
            if play is None:
                continue
            action = self._action_from_play(play, seq, playable=message.get("playable"))
            if action is not None:
                selected = action
        if selected is not None:
            self._last_action_seq = max(self._last_action_seq, selected.seq)
        return selected

    def _action_from_play(
        self,
        play: PlayPayload,
        seq: int,
        *,
        playable: PlayableMask | None = None,
    ) -> PlayAction | None:
        kind = play.get("type")
        source = play.get("source") or self.id
        model = play.get("model")
        card = play.get("card")

        if kind == "none":
            return PlayAction.none(seq, source=source)

        coords = self._coords(play, deploy=kind == "deploy")
        if kind == "deploy":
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
            return PlayAction(
                kind="ability",
                x=coords[0] if coords else None,
                y=coords[1] if coords else None,
                seq=seq,
                card=card,
                source=source,
                model=model,
            )
        return None

    @staticmethod
    def _slot_is_playable(slot: int, playable: PlayableMask | None) -> bool:
        """Validate a deploy slot against the envelope's ``playable`` field.

        ``playable`` may be a boolean mask (``[true, false, true, false]``) or a
        list of slot indices (``[0, 1, 3]``). ``None`` means the server did not
        send the field, so the client falls back to its own check.
        """
        if playable is None:
            return True
        if all(isinstance(entry, bool) for entry in playable):
            return slot < len(playable) and bool(playable[slot])
        return slot in [entry for entry in playable if isinstance(entry, int) and not isinstance(entry, bool)]

    @staticmethod
    def _coords(play: PlayPayload, *, deploy: bool = False) -> tuple[int, int] | None:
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

    def _prune_sent_at(self) -> None:
        if len(self._sent_at) <= 64:
            return
        cutoff = self._latest_seq - 16
        self._sent_at = {seq: sent for seq, sent in self._sent_at.items() if seq >= cutoff}

    def _handle_failure(
        self,
        exc: Exception,
        frame_bgr: np.ndarray,
        seq: int,
        game_s: float,
    ) -> PlayAction | None:
        if self.fallback is None:
            raise RemotePlaySourceError(f"remote play failed: {self._redact(str(exc))}")
        self._enter_fallback(exc)
        return self.fallback.step(frame_bgr, seq, game_s)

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

    def _close_client(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            try:
                client.close()
            except Exception as exc:
                _log.debug("error closing remote play client:\n%s", self._format_exception(exc))

    def _log(self, message: str) -> None:
        message = self._redact(message)
        _log.info(message)
        logger = self._logger
        if logger is None:
            return
        try:
            logger.log(message)
        except Exception as exc:
            _log.debug("error writing to bot logger:\n%s", self._format_exception(exc))
