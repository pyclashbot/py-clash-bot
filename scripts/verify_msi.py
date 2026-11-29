"""Cross-platform shim for scripts/verify_msi.ps1, which does the real checks via the
Windows Installer COM object (Python's msilib is unavailable in uv's Windows Python)."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"
POWERSHELL_CANDIDATES = ("pwsh", "powershell")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=("Verify the py-clash-bot MSI installer contract. Delegates to scripts/verify_msi.ps1 on Windows."),
    )
    parser.add_argument(
        "--dist-dir",
        default="./dist",
        help="directory containing exactly one pyclashbot*.msi (default: ./dist)",
    )
    parser.add_argument(
        "--version",
        default="0.0.0",
        help="expected release version; leading 'v' and rc suffix are ignored",
    )
    parser.add_argument(
        "--msi",
        default=None,
        help="verify this MSI file directly instead of searching --dist-dir",
    )
    return parser


def find_powershell() -> str | None:
    for candidate in POWERSHELL_CANDIDATES:
        executable = shutil.which(candidate)
        if executable:
            return executable
    return None


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if not IS_WINDOWS:
        print(
            "verify_msi: skipped: Windows-only MSI verification (runs in CI on windows-latest).",
        )
        return 0

    powershell = find_powershell()
    if powershell is None:
        print(
            "ERROR: PowerShell (pwsh or powershell.exe) was not found, so the "
            "MSI verifier scripts/verify_msi.ps1 cannot run. Windows-based CI "
            "runners ship PowerShell; fail rather than silently skipping.",
            file=sys.stderr,
        )
        return 1

    verifier = Path(__file__).with_name("verify_msi.ps1")
    if not verifier.is_file():
        print(f"ERROR: verifier script not found: {verifier}", file=sys.stderr)
        return 1

    command = [
        powershell,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(verifier),
        "-DistDir",
        args.dist_dir,
        "-Version",
        args.version,
    ]
    if args.msi:
        command.extend(["-Msi", args.msi])

    # Deliberately not capturing output: the verifier's PASS/FAIL lines should
    # stream straight into the CI log. Fire-and-forget launchers and
    # non-capturing child processes are exempt from the project's run() rule.
    completed = subprocess.run(command, check=False)
    return completed.returncode


if __name__ == "__main__":
    sys.exit(main())
