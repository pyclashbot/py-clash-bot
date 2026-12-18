"""Derive the app version for tagged releases and SHA-stamped dev builds."""

from __future__ import annotations

import argparse
import re
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

DEFAULT_VERSION = "v0.0.0"
DEV_VERSION_PREFIX = "v0.0.0"
_SHA_RE = re.compile(r"[0-9a-fA-F]{7,40}")


def _short_sha(sha: str) -> str:
    if not _SHA_RE.fullmatch(sha):
        msg = f"invalid commit SHA {sha!r}: expected 7-40 hexadecimal characters"
        raise ValueError(msg)
    return sha[:8].lower()


def resolve_version(target_version: str | None, sha: str | None) -> str:
    """Return target_version verbatim, else v0.0.0+g<sha>, else v0.0.0."""
    if target_version:
        return target_version
    if sha:
        return f"{DEV_VERSION_PREFIX}+g{_short_sha(sha)}"
    return DEFAULT_VERSION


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
        help="explicit release tag/version; overrides --sha",
    )
    parser.add_argument("--sha", default=None, help="commit SHA for non-tagged builds")
    parser.add_argument(
        "--github-output",
        action="store_true",
        help="print version= and sha= lines for GITHUB_OUTPUT",
    )
    args = parser.parse_args(argv)

    try:
        version = resolve_version(args.target_version, args.sha)
        sha = _short_sha(args.sha) if args.sha else ""
    except ValueError as exc:
        parser.error(str(exc))

    if args.github_output:
        print(f"version={version}")
        print(f"sha={sha}")
    else:
        print(version)
    return 0


if __name__ == "__main__":
    sys.exit(main())
