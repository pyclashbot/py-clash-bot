"""Stable, non-reversible redaction helpers for logs and errors.

Two layers exist and guarantee different things:

* :func:`redact_urls` / :func:`redact_secret` back the global logging filter. They
  only replace scheme-prefixed (``ws``/``wss``/``http``/``https``) URLs and the
  ``Bearer <token>`` pattern. Bare hosts, URL paths and query strings without a
  scheme are **not** matched by that filter.
* :class:`RedactionValues` (built by :func:`redaction_values_for_url`) also
  redacts bare hosts, ``host:port`` pairs and path/query values for exactly the
  configured endpoint. ``RemotePlaySource`` applies it to every log line and
  error it emits, so remote log lines get the stronger treatment.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import NamedTuple
from urllib.parse import SplitResult, unquote, urlsplit

__all__ = [
    "MIN_REDACTABLE_SECRET_LENGTH",
    "REDACTED",
    "RedactionSegment",
    "RedactionValues",
    "endpoint_id",
    "redact_secret",
    "redact_urls",
    "redaction_segments",
    "redaction_values_for_url",
]

REDACTED = "<redacted>"
# Replacing one- or two-character values globally corrupts unrelated text (for
# example a username of "u" would rewrite "authorization"). Shorter secrets are
# protected only through structured paths: a configured URL or the bearer-header
# pattern, never as bare values.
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


def _sorted_terms(values: set[str]) -> tuple[str, ...]:
    return tuple(sorted((value for value in values if value), key=len, reverse=True))


@dataclass(frozen=True, slots=True)
class RedactionValues:
    """URL-derived redaction terms split by matching semantics.

    ``exact`` values are case-sensitive (URLs, paths, query values, userinfo).
    ``case_insensitive`` values are host names and ``host:port`` pairs, which
    DNS treats case-insensitively. Keeping the two sets separate avoids both
    the old four-spelling case hack and accidental case-insensitive redaction
    of URL paths or query values.
    """

    exact: tuple[str, ...]
    case_insensitive: tuple[str, ...]

    def redact(self, text: str) -> str:
        for value in self.exact:
            if len(value) >= MIN_REDACTABLE_SECRET_LENGTH:
                text = text.replace(value, REDACTED)
        for value in self.case_insensitive:
            if len(value) >= MIN_REDACTABLE_SECRET_LENGTH:
                text = re.sub(re.escape(value), REDACTED, text, flags=re.IGNORECASE)
        return text


def _host_terms(parsed: SplitResult) -> set[str]:
    host = parsed.hostname
    if not host:
        return set()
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
    port = parsed_port if parsed_port is not None else _DEFAULT_PORTS.get(parsed.scheme.lower())
    hostish = {parsed.netloc, host, raw_host}
    if port is not None:
        for candidate in (host, raw_host):
            if ":" in candidate and not candidate.startswith("["):
                hostish.add(f"[{candidate}]:{port}")
            else:
                hostish.add(f"{candidate}:{port}")
    return hostish


def _query_terms(parsed: SplitResult) -> set[str]:
    if not parsed.query:
        return set()
    values = {parsed.query, unquote(parsed.query)}
    for part in parsed.query.split("&"):
        values.add(part)
        if "=" in part:
            query_value = part.split("=", 1)[1]
            values.update({query_value, unquote(query_value)})
    return values


def redaction_values_for_url(url: str) -> RedactionValues:
    """Collect URL-derived redaction terms without exposing any component."""
    exact = {url, url.rstrip("/")}
    try:
        parsed = urlsplit(url)
    except (ValueError, UnicodeError):
        return RedactionValues(_sorted_terms(exact), ())

    if parsed.username is not None or parsed.password is not None:
        userinfo = parsed.netloc.rsplit("@", 1)[0]
        exact.update({userinfo, unquote(userinfo)})
    for component in (parsed.username, parsed.password):
        if component is not None:
            exact.update({component, unquote(component)})

    exact.update(_query_terms(parsed))
    if parsed.fragment:
        exact.update({parsed.fragment, unquote(parsed.fragment)})
    if parsed.path and parsed.path != "/":
        exact.update({parsed.path, unquote(parsed.path)})
    return RedactionValues(_sorted_terms(exact), _sorted_terms(_host_terms(parsed)))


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
        redacted = _redact_secret_variants(redacted, secret)
    return _BEARER_PATTERN.sub(rf"\1{REDACTED}", redacted)


def _secret_variants(secret: str) -> set[str]:
    """Every spelling a configured key may appear as, including its token.

    A user can paste a full header value (``Bearer sk_live_...`` or
    ``Token sk_live_...``); servers and tracebacks then echo either the whole
    value or only the bare token, so both must be redactable.
    """
    variants = {secret, secret.strip()}
    parts = secret.split()
    if len(parts) > 1:
        variants.update(parts[1:])
        variants.add(" ".join(parts[1:]))
    return variants


def _redact_secret_variants(text: str, secret: str) -> str:
    for candidate in sorted((value for value in _secret_variants(secret) if value), key=len, reverse=True):
        if len(candidate) < MIN_REDACTABLE_SECRET_LENGTH:
            continue
        text = text.replace(candidate, REDACTED)
    return text
