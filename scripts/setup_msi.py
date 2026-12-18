import sys
from pathlib import Path

from cx_Freeze import Executable, setup

ROOT_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT_DIR))

from scripts.build_version import (
    detect_version,
    msi_product_version,
    write_version_file,
)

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


try:
    _version_idx = sys.argv.index("--target-version")
    TARGET_VERSION = sys.argv[_version_idx + 1]
    del sys.argv[_version_idx : _version_idx + 2]
except (ValueError, IndexError):
    TARGET_VERSION = None

VERSION = detect_version(ROOT_DIR, TARGET_VERSION)
MSI_PRODUCT_VERSION = msi_product_version(VERSION)
version_file = write_version_file(ROOT_DIR, VERSION)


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
    # cx-freeze 8.4+ removed bdist_msi's target_version, so without these the
    # filename/ProductVersion fall back to pyproject's v0.0.0 placeholder.
    # ProductVersion must be numeric (MSI major.minor.build); tagged releases
    # map to packaging's base_version exactly as before.
    "product_version": MSI_PRODUCT_VERSION,
    "output_name": f"pyclashbot-{VERSION}-win64.msi",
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

exe = Executable(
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

setup(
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
