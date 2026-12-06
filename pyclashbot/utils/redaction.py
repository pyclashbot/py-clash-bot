"""Stable, non-reversible redaction helpers for logs and errors."""

from __future__ import annotations

import hashlib
import re
from typing import NamedTuple
from urllib.parse import urlsplit

__all__ = [
    "MIN_REDACTABLE_SECRET_LENGTH",
    "REDACTED",
    "RedactionSegment",
    "endpoint_id",
    "redact_secret",
    "redact_urls",
    "redaction_segments",
]

REDACTED = "<redacted>"
# Replacing one- or two-character values globally corrupts unrelated text (for
# example a username of "u" would rewrite "authorization"). Shorter secrets
# are still protected when they appear inside a configured URL or a bearer
# header, which have their own structured redaction paths.
MIN_REDACTABLE_SECRET_LENGTH = 4
_REDACTED_URL = "<redacted-url>"
_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}
_BEARER_PATTERN = re.compile(r"(?i)(Bearer\s+)\S+")
_TOKEN_PATTERN = re.compile(
    r"(?i)(?P<endpoint_id>\b(?:ws|wss|http|https)://<redacted:[0-9a-f]{12}>)"
    r"|(?P<url>\b(?:ws|wss|http|https)://[^\s<>\"']+)",
)
_URL_TRAILING = ".,;!?)}"


class RedactionSegment(NamedTuple):
    """A literal text span or an already-redacted URL span."""

    is_url: bool
    text: str


def endpoint_id(url: str) -> str:
    """Return a stable scheme-prefixed fingerprint without exposing the endpoint."""
    try:
        parsed = urlsplit(url.strip())
        host = parsed.hostname
        port = parsed.port
        scheme = parsed.scheme.lower()
        if scheme not in _DEFAULT_PORTS or not host:
            return _REDACTED_URL
        effective_port = port if port is not None else _DEFAULT_PORTS[scheme]
        path = parsed.path or "/"
        identity = f"{scheme}://{host.lower()}:{effective_port}{path}"
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
    except (ValueError, UnicodeError):
        return _REDACTED_URL
    return f"{scheme}://<redacted:{digest}>"


def redaction_segments(text: str) -> list[RedactionSegment]:
    """Split text into literal spans and already-redacted URL spans."""
    segments: list[RedactionSegment] = []
    position = 0
    for match in _TOKEN_PATTERN.finditer(text):
        if match.start() > position:
            segments.append(RedactionSegment(False, text[position : match.start()]))
        if match.lastgroup == "endpoint_id":
            segments.append(RedactionSegment(True, match.group(0)))
        else:
            raw = match.group(0)
            trimmed = raw.rstrip(_URL_TRAILING)
            segments.append(RedactionSegment(True, endpoint_id(trimmed)))
            suffix = raw[len(trimmed) :]
            if suffix:
                segments.append(RedactionSegment(False, suffix))
        position = match.end()
    if position < len(text):
        segments.append(RedactionSegment(False, text[position:]))
    return segments


def redact_urls(text: str) -> str:
    """Replace every ws/wss/http/https URL in text with its stable endpoint ID."""
    return "".join(segment.text for segment in redaction_segments(text))


def redact_secret(text: str, secret: str | None) -> str:
    """Remove a configured secret and generic bearer credentials from text."""
    redacted = text
    if secret:
        candidates = {secret, secret.strip()}
        for candidate in sorted((value for value in candidates if value), key=len, reverse=True):
            if len(candidate) < MIN_REDACTABLE_SECRET_LENGTH:
                continue
            redacted = redacted.replace(candidate, REDACTED)
    return _BEARER_PATTERN.sub(rf"\1{REDACTED}", redacted)
