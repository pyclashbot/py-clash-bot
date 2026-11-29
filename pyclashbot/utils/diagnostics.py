"""Build a plain-text diagnostics report for support requests."""

from __future__ import annotations

import platform
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from pyclashbot.emulators import EmulatorType
from pyclashbot.interface.enums import UIField
from pyclashbot.utils.constants import APP_NAME
from pyclashbot.utils.logger import log_name, read_log_tail
from pyclashbot.utils.platform import get_app_data_dir, get_log_dir, get_recordings_dir
from pyclashbot.utils.versioning import __version__

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

_RULE = "-" * 60

# Order matters: the first truthy toggle wins (they are mutually exclusive).
_EMULATOR_TOGGLES: tuple[tuple[str, str], ...] = (
    (UIField.BLUESTACKS_EMULATOR_TOGGLE.value, EmulatorType.BLUESTACKS.value),
    (UIField.GOOGLE_PLAY_EMULATOR_TOGGLE.value, EmulatorType.GOOGLE_PLAY.value),
    (UIField.MEMU_EMULATOR_TOGGLE.value, EmulatorType.MEMU.value),
    (UIField.ADB_TOGGLE.value, EmulatorType.ADB.value),
)

# A short, support-relevant subset of the persisted settings.
_SETTING_KEYS: tuple[tuple[str, str], ...] = (
    (UIField.THEME_NAME.value, "theme"),
    (UIField.ADB_SERIAL.value, "adb serial"),
    (UIField.GP_DEVICE_SERIAL.value, "google play device"),
    (UIField.BS_DEVICE_SERIAL.value, "bluestacks device"),
    (UIField.DECK_NUMBER_SELECTION.value, "deck slot"),
    (UIField.MAX_DECK_SELECTION.value, "decks"),
    (UIField.MAX_ACCOUNT_SELECTION.value, "accounts"),
    (UIField.RECORD_FIGHTS_TOGGLE.value, "record fights"),
    (UIField.RECORDING_FOLDER_PATH.value, "recordings folder"),
    (UIField.DISCORD_RPC_TOGGLE.value, "discord rich presence"),
)


def _safe(getter: Callable[[], object]) -> str:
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


def build_diagnostics_report(
    values: Mapping[str, object] | None = None,
    *,
    log_path: str | None = None,
    log_tail_lines: int = 80,
) -> str:
    """Build a multi-line plain-text diagnostics report; never raises for a bad log."""
    values = values or {}

    recording_folder = str(values.get(UIField.RECORDING_FOLDER_PATH.value) or "").strip() or None
    frozen = bool(getattr(sys, "frozen", False))
    executable = sys.executable or "unknown"
    install_dir = str(Path(executable).parent) if frozen else "(running from source checkout)"

    lines: list[str] = [
        f"{APP_NAME} diagnostics",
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

    resolved_log = log_path or str(log_name)
    tail = read_log_tail(resolved_log, log_tail_lines) if resolved_log else None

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
