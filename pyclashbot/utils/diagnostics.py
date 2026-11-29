"""Build a plain-text diagnostics report for support requests.

The report is meant to be pasted into a Discord message or support ticket: it
summarises the app/OS/paths and the tail of the current log. It never includes
credentials (there are none to include); it does include device serials,
settings, and local file paths, since those are what support needs to debug.

Heavy machinery (machine probes, PowerShell, psutil) is deliberately avoided so
building a report stays cheap and works even when the bot is half-broken.
"""

from __future__ import annotations

import os
import platform
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from pyclashbot.utils.platform import get_app_data_dir, get_log_dir, get_recordings_dir
from pyclashbot.utils.versioning import __version__

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

APP_NAME = "py-clash-bot"

_RULE = "-" * 60
# Cap how much of a log file is read while searching for the tail, so a huge or
# newline-free log can't stall the GUI thread.
_LOG_READ_CHUNK = 8192
_LOG_READ_MAX_BYTES = 512 * 1024

# Order matters: the first truthy toggle wins (they are mutually exclusive).
_EMULATOR_TOGGLES: tuple[tuple[str, str], ...] = (
    ("bluestacks_emulator_toggle", "BlueStacks"),
    ("google_play_emulator_toggle", "Google Play Games"),
    ("memu_emulator_toggle", "MEmu"),
    ("adb_toggle", "ADB device"),
)

# A short, support-relevant subset of the persisted settings.
_SETTING_KEYS: tuple[tuple[str, str], ...] = (
    ("theme_name", "theme"),
    ("adb_serial", "adb serial"),
    ("gp_device_serial", "google play device"),
    ("bs_device_serial", "bluestacks device"),
    ("deck_number_selection", "deck slot"),
    ("max_deck_selection", "decks"),
    ("max_account_selection", "accounts"),
    ("record_fights_toggle", "record fights"),
    ("recording_folder_path", "recordings folder"),
    ("discord_rpc_toggle", "discord rich presence"),
)


def _safe(getter: Callable[[], object]) -> str:
    """Run a path/OS getter, returning 'unknown' instead of raising."""
    try:
        return str(getter())
    except Exception:
        # Diagnostics must always build; an unavailable path is reported, not raised.
        return "unknown"


def _format_value(value: object) -> str:
    if value is None:
        return "unset"
    if isinstance(value, bool):
        return "yes" if value else "no"
    text = str(value).strip()
    return text or "unset"


def _selected_emulator(values: Mapping[str, object]) -> str:
    for key, label in _EMULATOR_TOGGLES:
        if bool(values.get(key)):
            return label
    return "none selected"


def _enabled_jobs(values: Mapping[str, object]) -> str:
    enabled = [
        key.removesuffix("_user_toggle") for key, value in values.items() if key.endswith("_user_toggle") and value
    ]
    return ", ".join(sorted(enabled)) if enabled else "none"


def _add_section(lines: list[str], title: str, entries: list[tuple[str, str]]) -> None:
    lines.append(_RULE)
    lines.append(title)
    for label, value in entries:
        lines.append(f"  {label:<18} {value}")


def _read_log_tail(path: str, max_lines: int) -> list[str] | None:
    """Return the last max_lines lines of path, or None if it can't be read."""
    if max_lines <= 0:
        return []
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            remaining = handle.tell()
            data = b""
            read_bytes = 0
            while remaining > 0 and read_bytes < _LOG_READ_MAX_BYTES:
                step = min(_LOG_READ_CHUNK, remaining, _LOG_READ_MAX_BYTES - read_bytes)
                remaining -= step
                handle.seek(remaining)
                data = handle.read(step) + data
                read_bytes += step
                if data.count(b"\n") > max_lines:
                    break
    except OSError:
        return None

    text = data.decode("utf-8", errors="replace")
    # A partial first line may be cut mid-line when the cap is hit; drop it if
    # more of the file was left unread.
    lines = text.splitlines()
    if remaining > 0 and lines:
        lines = lines[1:]
    return lines[-max_lines:]


def _current_log_path(log_path: str | None) -> str | None:
    if log_path:
        return log_path
    try:
        # Imported lazily: the logger module resolves the log directory and
        # current session filename at import time, which this module shouldn't
        # do just to be imported.
        from pyclashbot.utils.logger import log_name
    except Exception:
        # Diagnostics must always build; a missing log path is reported, not raised.
        return None
    return str(log_name)


def build_diagnostics_report(
    values: Mapping[str, object] | None = None,
    *,
    log_path: str | None = None,
    log_tail_lines: int = 80,
) -> str:
    """Build a plain-text diagnostics report.

    Args:
        values: Current UI settings keyed by ``UIField.value`` strings. Optional;
            missing keys are reported as unset.
        log_path: Log file to include a tail from. Defaults to the current
            session log (``logger.log_name``).
        log_tail_lines: How many trailing log lines to include.

    Returns:
        A multi-line plain-text report. Never raises for a missing/unreadable
        log or a missing settings value.
    """
    values = values or {}

    recording_folder = str(values.get("recording_folder_path") or "").strip() or None
    frozen = bool(getattr(sys, "frozen", False))
    executable = sys.executable or "unknown"
    install_dir = str(Path(executable).parent) if frozen else "(running from source checkout)"

    lines: list[str] = [
        "py-clash-bot diagnostics",
        f"generated: {time.strftime('%Y-%m-%d %H:%M:%S')}",
    ]

    _add_section(
        lines,
        "App",
        [
            ("version", __version__),
            ("python", platform.python_version()),
            ("platform", platform.platform()),
            ("frozen", "yes" if frozen else "no"),
            ("executable", executable),
            ("install dir", install_dir),
        ],
    )

    _add_section(
        lines,
        "Data folders",
        [
            ("app data", _safe(lambda: get_app_data_dir(APP_NAME))),
            ("logs", _safe(lambda: get_log_dir(APP_NAME))),
            ("recordings", _safe(lambda: get_recordings_dir(APP_NAME, recording_folder))),
        ],
    )

    settings: list[tuple[str, str]] = [("emulator", _selected_emulator(values))]
    for key, label in _SETTING_KEYS:
        if key in values:
            settings.append((label, _format_value(values.get(key))))
    settings.append(("enabled jobs", _enabled_jobs(values)))
    _add_section(lines, "Settings", settings)

    resolved_log = _current_log_path(log_path)
    tail = _read_log_tail(resolved_log, log_tail_lines) if resolved_log else None

    lines.append(_RULE)
    lines.append(f"Log tail (last {log_tail_lines} lines)")
    lines.append(f"  path {' ' * 14}{resolved_log or 'unknown'}")
    lines.append(_RULE)
    if tail is None:
        lines.append("(log file not found or unreadable)")
    elif not tail:
        lines.append("(log tail disabled)" if log_tail_lines <= 0 else "(log file is empty)")
    else:
        lines.extend(tail)

    return "\n".join(lines) + "\n"
