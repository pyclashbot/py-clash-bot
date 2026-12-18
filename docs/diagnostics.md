# Diagnostics report

When asking for help, include a diagnostics report so support can see your setup
without a round of questions.

## Copying the report

1. Open the **Misc** tab.
2. In the **Data** section, click **Copy diagnostics**.
3. Paste the clipboard into your Discord message or support ticket.

## What it contains

- App version, Python version, OS platform, and install path.
- App data, log, and recordings folder locations.
- Selected emulator, enabled jobs, and a short set of settings (theme, deck and
  account counts, device serials, recordings folder, Discord rich presence).
- The last 80 lines of the current session log, with the log file path.

The report has no credentials or account logins. Device serials and local file
paths are included because they are usually what is needed to debug a problem.

## If the button does not work

Logs live in `%APPDATA%\py-clash-bot\logs` on Windows. Old logs are archived
there as `logs.zip`; attach that file (or the latest `.txt` log) to your report.
