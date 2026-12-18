import argparse
import re
import sys
from importlib import import_module
from pathlib import Path

from packaging.version import Version

ROOT_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT_DIR))

from scripts.build_version import resolve_version, write_version_file

PROJECT_NAME = "py-clash-bot"
AUTHOR = "Matthew Miglio, Martin Miglio"
URL = "https://pyclashbot.app"
DESCRIPTION = "Automated Clash Royale"
KEYWORDS = "clash of clans bot"
COPYRIGHT = "2023 Matthew Miglio"
ENTRY_POINT = ROOT_DIR / "pyclashbot" / "__main__.py"
ICON_PATH = ROOT_DIR / "assets" / "pixel-pycb.ico"
GUI = True
UPGRADE_CODE = "{494bebef-6fc5-42e5-98c8-d0b2e339750e}"


def msi_product_version(version: str) -> str:
    """Map an app/build version to a valid Windows Installer ProductVersion.

    cx_Freeze 8.6.4 bdist_msi finalizes this with
    ``Version(product_version).base_version``, and Windows Installer requires
    ``major.minor.build`` with major/minor <= 255 and build <= 65535 (a fourth
    field is ignored). Tagged releases therefore map to packaging's
    base_version exactly as before (v3.4.0rc2 -> 3.4.0). Dev versions are
    ``v0.0.0+g<sha>`` with at least 6 hex digits after ``g``; the first 6 hex
    digits encode ``0.<top 8 bits>.<low 16 bits>``. Only 24 bits fit while
    keeping major at 0 (so dev builds sort below releases in the upgrade
    table), so two SHAs sharing a 6-hex prefix share a ProductVersion; the
    full 8-char SHA remains in the app version and filenames.
    """
    parsed = Version(version)
    local = parsed.local or ""
    if local.startswith("g"):
        sha = local[1:]
        if not re.fullmatch(r"[0-9a-f]{6,40}", sha):
            msg = f"dev version {version!r} must carry '+g' plus at least 6 hex digits"
            raise ValueError(msg)
        value = int(sha[:6], 16)
        return f"0.{(value >> 16) & 0xFF}.{value & 0xFFFF}"
    return parsed.base_version


def _run_build(version: str, msi_version: str) -> None:
    cx_freeze = import_module("cx_Freeze")
    executable_cls = cx_freeze.Executable
    setup_fn = cx_freeze.setup

    version_file = write_version_file(ROOT_DIR, version)
    build_exe_options = {
        "excludes": ["test", "setuptools"],
        "packages": ["pyclashbot", "ttkbootstrap", "tkinter"],
        "include_files": [
            ROOT_DIR / "assets" / "pixel-pycb.ico",
            ROOT_DIR / "pyclashbot" / "detection" / "reference_images",
            version_file,
        ],
        "include_msvcr": True,
    }

    bdist_msi_options = {
        "upgrade_code": UPGRADE_CODE,
        "add_to_path": False,
        "all_users": False,
        "product_name": PROJECT_NAME,
        # cx-freeze 8.4+ removed bdist_msi's target_version, so without these
        # the filename/ProductVersion fall back to pyproject's v0.0.0 placeholder.
        # ProductVersion must be numeric (MSI major.minor.build); tagged releases
        # map to packaging's base_version exactly as before.
        "product_version": msi_version,
        "output_name": f"pyclashbot-{version}-win64.msi",
        # Per-user install: no admin prompt for the file copy, and the install
        # lands next to other per-user apps. Note that the executable is still
        # built with uac_admin=True (see below), so launching it elevates; only
        # the install location/scope changes here.
        #
        # Migration: releases since at least 3.1.5 already installed per-user to
        # this same folder, so installing over them is an in-place upgrade (one ARP
        # entry, %APPDATA% settings preserved) -- verified on Windows 11 from 3.1.5
        # and 3.3.2. Only a genuinely machine-wide [ProgramFilesFolder] copy needs
        # removing first, because RemoveExistingProducts runs unelevated here.
        "initial_target_dir": rf"[LocalAppDataFolder]\Programs\{PROJECT_NAME}",
        "install_icon": str(ICON_PATH),
        "launch_on_finish": True,
        "summary_data": {
            "author": AUTHOR,
            "comments": DESCRIPTION,
            "keywords": KEYWORDS,
        },
        # cx_Freeze only emits one native shortcut (the desktop one configured on
        # Executable below). Add the Start Menu entry through raw MSI tables:
        # the Start Menu folder itself, a "py-clash-bot" folder inside it, and a
        # shortcut in that folder. Column order matches msilib's schema
        # (Directory: 3 columns, Shortcut: 12 columns); the ProgramMenuFolder row
        # is the built-in-folder entry from cx_Freeze's bdist_msi docs.
        #
        # DefaultDir uses the "short|long" form: Directory table names must have a
        # valid 8.3 short name, and msiexec rejects a bare long name here.
        "data": {
            "Directory": [
                ("ProgramMenuFolder", "TARGETDIR", "."),
                ("ProgramMenuDir", "ProgramMenuFolder", "PY-CLA~1|py-clash-bot"),
            ],
            # A static Property row is copied verbatim into the ARP "Install
            # location" field (the Windows rig showed "[TARGETDIR]" literally), so
            # set ARPINSTALLLOCATION with a type 51 custom action instead: it
            # formats TARGETDIR at install time, after A_SET_TARGET_DIR (401) has
            # chosen the per-user folder and long before RegisterProduct (6100).
            "CustomAction": [
                ("A_SET_ARP_LOCATION", 51, "ARPINSTALLLOCATION", "[TARGETDIR]"),
            ],
            "InstallExecuteSequence": [
                ("A_SET_ARP_LOCATION", None, 1001),
            ],
            "Shortcut": [
                (
                    "S_START_0",
                    "ProgramMenuDir",
                    PROJECT_NAME,
                    "TARGETDIR",
                    f"[TARGETDIR]{PROJECT_NAME}.exe",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    "TARGETDIR",
                ),
            ],
        },
    }

    exe = executable_cls(
        script=ENTRY_POINT,
        base="Win32GUI" if GUI else None,
        # Deliberate: the bot controls an emulator and needs administrator rights.
        # Changing this is out of scope for the installer cleanup.
        uac_admin=True,
        # Stable shortcut names (no version) so upgrades don't leave stale links.
        shortcut_name=PROJECT_NAME,
        shortcut_dir="DesktopFolder",
        target_name=f"{PROJECT_NAME}.exe",
        copyright=COPYRIGHT,
        icon=ICON_PATH,
    )

    setup_fn(
        name=PROJECT_NAME,
        description=DESCRIPTION,
        # author fixes the MSI Manufacturer field (it was "UNKNOWN" without it);
        # contact/author-email metadata comes from pyproject.toml.
        author=AUTHOR,
        url=URL,
        executables=[exe],
        options={
            "bdist_msi": bdist_msi_options,
            "build_exe": build_exe_options,
        },
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--target-version", default=None)
    parser.add_argument("--print-msi-version", action="store_true")
    raw_args = sys.argv[1:] if argv is None else list(argv)
    args, remaining = parser.parse_known_args(raw_args)

    version = resolve_version(args.target_version, None)
    msi_version = msi_product_version(version)
    if args.print_msi_version:
        print(msi_version)
        return 0

    if argv is None:
        sys.argv = [sys.argv[0], *remaining]
    _run_build(version, msi_version)
    return 0


if __name__ == "__main__":
    sys.exit(main())
