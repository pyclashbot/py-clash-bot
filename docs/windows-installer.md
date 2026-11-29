# Windows installer

py-clash-bot ships as a per-user `.msi`. This page covers where it installs,
where your data lives, and what to do if Windows gets in the way. Download it
from the [latest release](https://github.com/pyclashbot/py-clash-bot/releases/latest).

## What the installer does

- Installs py-clash-bot for the current user under
  `%LocalAppData%\Programs\py-clash-bot`. It does **not** install for all users
  and is designed not to ask for administrator rights.
- Creates a **py-clash-bot** shortcut on your desktop and in the Start Menu.
  The shortcut name is always `py-clash-bot` (no version number), so it stays
  put across upgrades.
- Starts py-clash-bot when installation finishes.

The app itself still requests administrator rights every time it launches,
because it needs them to control the emulator. Accept the UAC prompt — that is
expected and unrelated to the installer. The prompt you may see at the very end
of setup is the app launching, not the installer asking to elevate.

## Where are my settings, logs, and recordings?

Everything you'd want to keep lives in your roaming app-data folder, outside the
install directory:

| What | Where |
| --- | --- |
| Settings | `%APPDATA%\py-clash-bot\user_settings.json` |
| Logs | `%APPDATA%\py-clash-bot\logs` |
| Recordings | `%APPDATA%\py-clash-bot\recordings` |

Because these paths don't change between versions or install locations,
upgrading or reinstalling py-clash-bot leaves your settings intact. Use the
**View Logs** and **View Recordings** buttons on the Misc tab to open them.

## Upgrading from an older version

Releases since at least **3.1.5** also install per-user under
`%LocalAppData%\Programs\py-clash-bot`, so installing this `.msi` over one of
them is an ordinary in-place upgrade: one Add or Remove Programs entry, no
administrator prompt for the file copy, and your settings are kept. Upgrading
straight from 3.1.5 and from 3.3.2 to this build was verified on Windows 11.

If Add or Remove Programs shows a py-clash-bot entry pointing at
`C:\Program Files\py-clash-bot` (or `C:\Program Files (x86)\py-clash-bot`), that
is a genuinely machine-wide install from an old build. Uninstall it before
installing this `.msi` — that uninstall may ask for administrator rights
because it belongs to the old installer, not this one.

Either way, settings, logs, and recordings live under `%APPDATA%\py-clash-bot`
and are preserved; neither installer touches them.

## Windows SmartScreen warning

Builds are not code-signed yet, so Windows SmartScreen may show
**"Windows protected your PC"** the first time you run the installer. If it does:

1. Click **More info**.
2. Click **Run anyway**.

Only download py-clash-bot from the official
[GitHub releases page](https://github.com/pyclashbot/py-clash-bot/releases).
We can't guarantee when SmartScreen will or won't appear; code signing is on the
roadmap.

## "Error 2502" / "Error 2503"

Windows Installer uses these codes when it can't run its own helper process
(usually a permissions or temp-folder problem). Try, in order:

1. **Install from a local folder.** Move the `.msi` to something like
   `Downloads` or the desktop. Network shares, OneDrive, and other synced
   folders are common causes.
2. **Double-click the `.msi` normally.** This is a per-user installer, so
   *don't* use **Run as administrator** — it runs the installer in a context
   where the per-user install can fail.
3. **Check that `%TEMP%` is writable.** Windows Installer needs to unpack files
   there. Open `%TEMP%` in File Explorer; if you can't create a new text file in
   it, clear some space or fix the folder's permissions, then retry.

If it still fails, reboot and run the installer again before installing anything
else.
