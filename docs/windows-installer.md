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

Newer installers put py-clash-bot under `%LocalAppData%\Programs\py-clash-bot`.
Older releases installed to `C:\Program Files\py-clash-bot` or
`C:\Program Files (x86)\py-clash-bot`, depending on the Windows version (the old
installer used the 32-bit Program Files folder).

**Uninstall any older py-clash-bot from Add or Remove Programs before you run
this MSI.** The new installer keeps the same upgrade code, so it first removes
the previous version — and removing a machine-wide `Program Files` copy needs
administrator rights the per-user install doesn't have. Attempting the upgrade
in place can therefore fail with error 1925 or 1603.

You can spot the old entry by its location: it points at
`C:\Program Files (x86)\py-clash-bot` (or `C:\Program Files\py-clash-bot`).
Uninstalling it may ask for administrator rights — that's the old installer,
not the new one.

1. Uninstall the old py-clash-bot entry (the `Program Files` one) from
   **Add or Remove Programs**.
2. Install the new `.msi` as usual.
3. Your settings, logs, and recordings are preserved; they live under
   `%APPDATA%\py-clash-bot`, which neither installer touches.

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

## Collecting diagnostics for a support request

The quickest option is in the app:

1. Open the **Misc** tab.
2. In the **Data** section, click **Copy diagnostics**.
3. Paste the copied text into your message on
   [Discord](https://pyclashbot.app/discord/invite) or the
   [issue tracker](https://github.com/pyclashbot/py-clash-bot/issues).

The report includes the app version, OS, install and data paths, your selected
emulator/settings, and the last 80 lines of the current log. It contains no
account credentials.

If you can't launch the app, zip the `%APPDATA%\py-clash-bot\logs` folder and
attach it instead. Also mention the `.msi` filename (it includes the version)
and what you saw on screen.
