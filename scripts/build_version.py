"""Derive application and MSI build versions from a release tag or git commit.

Tagged releases pass their tag through unchanged (for example ``v3.4.0rc2``).
Non-tagged builds report ``v0.0.0+g<sha>`` so the commit appears in the app's
reported version and in the MSI/DMG filenames. cx_Freeze and the Windows
Installer require ``bdist_msi``'s ProductVersion to be numeric, so the SHA is
mapped to a valid MSI version separately.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from subprocess import TimeoutExpired
from typing import TYPE_CHECKING

from packaging.version import Version

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from pyclashbot.utils.subprocess import run as run_command

if TYPE_CHECKING:
    from collections.abc import Callable
    from subprocess import CompletedProcess
DEFAULT_VERSION = "v0.0.0"
DEV_VERSION_PREFIX = "v0.0.0"
_SHA_RE = re.compile(r"[0-9a-fA-F]{4,40}")


def git_short_sha(
    root: Path,
    runner: Callable[..., CompletedProcess] = run_command,
) -> str | None:
    """Return the short commit SHA for ``root``, or None outside a git checkout."""
    try:
        completed = runner(["git", "-C", str(root), "rev-parse", "--short=8", "HEAD"], timeout=10)
    except (OSError, TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    sha = str(completed.stdout).strip()
    return sha if _SHA_RE.fullmatch(sha) else None


def version_for_sha(sha: str | None) -> str:
    """Return the app/build version for a commit SHA, or the fallback version."""
    if not sha or not _SHA_RE.fullmatch(sha):
        return DEFAULT_VERSION
    return f"{DEV_VERSION_PREFIX}+g{sha}"


def resolve_version(target_version: str | None, sha: str | None = None) -> str:
    """Keep an explicit target version (release tag) unchanged, else derive one."""
    if target_version:
        return target_version
    return version_for_sha(sha)


def detect_version(
    root: Path,
    target_version: str | None = None,
    runner: Callable[..., CompletedProcess] = run_command,
) -> str:
    """Resolve the build version, querying git only when no target is supplied."""
    if target_version:
        return target_version
    return version_for_sha(git_short_sha(root, runner))


def msi_product_version(version: str) -> str:
    """Map an app version to a valid Windows Installer ProductVersion.

    MSI requires ``major.minor.build`` with major/minor <= 255 and build <= 65535.
    cx_Freeze additionally normalises the value with ``Version(...).base_version``.
    For non-tagged ``v0.0.0+g<sha>`` builds, the first 6 hex digits of the SHA are
    encoded as ``0.<top 8 bits>.<low 16 bits>`` (24 bits, ~1 in 16.7M collision
    per pair; filenames and artifacts carry the full short SHA). Keeping major at
    0 keeps dev builds older than release builds for the MSI upgrade table.
    """
    parsed = Version(version)
    local = parsed.local or ""
    if local.startswith("g"):
        sha = local[1:]
        if _SHA_RE.fullmatch(sha) and len(sha) >= 6:
            value = int(sha[:6], 16)
            return f"0.{(value >> 16) & 0xFF}.{value & 0xFFFF}"
    return parsed.base_version


def write_version_file(root: Path, version: str) -> Path:
    """Write the build version read at runtime by ``pyclashbot.utils.versioning``."""
    path = root / "pyclashbot" / "__version__"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(version, encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--target-version",
        default=None,
        help="explicit release tag/version; overrides git detection",
    )
    parser.add_argument("--msi", action="store_true", help="print the MSI ProductVersion instead")
    parser.add_argument(
        "--github-env",
        action="store_true",
        help="print version=, sha= and msi_version= lines for GITHUB_OUTPUT",
    )
    args = parser.parse_args(argv)

    sha = git_short_sha(ROOT_DIR) if not args.target_version else None
    version = resolve_version(args.target_version, sha)

    if args.github_env:
        print(f"version={version}")
        print(f"sha={sha or ''}")
        print(f"msi_version={msi_product_version(version)}")
    elif args.msi:
        print(msi_product_version(version))
    else:
        print(version)
    return 0


if __name__ == "__main__":
    sys.exit(main())
