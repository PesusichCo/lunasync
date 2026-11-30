# LunaSync

Keeps a local folder and a folder on a USB drive in step, in both directions,
and can take compressed snapshots of a folder so earlier versions of files can
be brought back.

Pure Python standard library. Nothing to install beyond Python itself.

## Files

| File | Purpose |
| --- | --- |
| `lunasync.pyw` | The whole application. Double-click it on Windows. |
| `LunaSync.bat` | Fallback launcher if `.pyw` is not associated with Python. |
| `LunaSync.command` | Double-click launcher for macOS. |
| `build_exe.bat` | Optional: packages the app into a single `LunaSync.exe` with PyInstaller (on Windows). |
| `build_exe_mac.sh` | Same, but from a Mac or Linux box via Docker. |
| `dist/LunaSync.exe` | Ready-built Windows executable. |

## Running on Windows

1. Install Python 3.9 or newer from <https://www.python.org/downloads/>.
   Tick **Add python.exe to PATH** and keep **tcl/tk and IDLE** selected.
2. Double-click `lunasync.pyw`. No console window appears.
   If nothing happens, double-click `LunaSync.bat` instead.
3. Optional: right-click `lunasync.pyw` and choose **Send to > Desktop (create shortcut)**.

## Running on macOS

Double-click `LunaSync.command`, or from Terminal:

```bash
python3 lunasync.pyw
```

The app needs Tk 8.6 or newer. Apple's built-in Tk 8.5 (what pyenv and
`/usr/bin/python3` use) is from 2010 and shows a blank window on current
macOS. Either of these gives you a working Tk:

- `brew install python-tk@3.14` (or whichever Python version Homebrew has),
  then run with `/usr/local/bin/python3.14 lunasync.pyw`
- the installer from <https://www.python.org/downloads/>, which bundles Tk

`LunaSync.command` checks the installed Pythons and picks the first one with
a modern Tk. Settings live in `~/Library/Application Support/LunaSync`.

## Using the app

**First launch: the setup wizard**

The first time the app opens, a five-step wizard walks you through setup:

1. **Welcome** explains what the app does.
2. **Local folder**: type a path, click Browse, or use a quick pick such as
   Documents.
3. **USB drive**: every drive plugged in right now is shown as a card. Click
   one to sync with its top level, or choose a folder on it.
4. **Options**: safe deletes to a trash folder, snapshot before each sync, and
   auto-sync when the drive is plugged in. Each option is explained in place.
5. **Skip rules**: glob patterns (one per line, such as `*.log`,
   `node_modules`, `Cache/*`) and a list of specific files or folders picked
   with a file dialog. Anything matched is never copied, deleted or archived
   on either side. System files are always skipped.
6. **Finish** saves the settings and compares the folders immediately.

The folders chosen so far are shown at the bottom of every step; click one
to jump back and change it. Drive cards show free space on each drive.

Reopen the wizard any time with the **Change...** or **Options...** buttons
on the main window, or from **Tools > Set up / change folders...**.

**Main window**

- The large picture at the top shows this computer and the USB drive with a
  status badge between them: grey while unchecked, amber when changes are
  pending, green when both folders match, red on error. Click either picture
  to change that folder.
- **Compare only** shows what would change without touching anything.
- **Sync Now** applies the changes.
- **Snapshot Now** zips the chosen folder into the snapshot folder.
- A progress bar under the buttons shows what is happening during a
  compare, sync or snapshot, including the file being handled.
- The strip under the buttons shows both paths, whether the drive is
  connected and how much space is free on it, which options are on, and the
  current skip rules.
- When the USB drive is connected, a capacity meter under its picture shows
  free space, total size and percentage used, refreshed every few seconds.

**Pending changes tab**

- Lists every action a sync would take. Green rows copy, red rows delete,
  blue rows create folders.

**Snapshots / Previous Versions tab**

- **Create snapshot now** zips the chosen folder into the snapshot folder
  (default: `%APPDATA%\LunaSync\snapshots`). Snapshots are ordinary `.zip`
  files and open in Explorer too.
- **Browse contents** lists every file in a snapshot and extracts some or all.
- **Find previous versions of a file** searches every snapshot for a file name
  and lets you save any earlier copy.
- **Restore whole snapshot** unpacks a snapshot into a folder of your choice.

**Activity & errors tab**

- Shows errors (and, optionally, normal activity). Errors are also written to
  `%APPDATA%\LunaSync\errors.log`.

## How syncing decides what to do

After every successful sync the app records what both sides looked like in
`%APPDATA%\LunaSync\sync_state.json`. On the next run:

| Situation | Result |
| --- | --- |
| File only on one side, never synced before | Copied to the other side |
| File only on one side, but it was synced before and is unchanged | It was deleted on the other side, so it is deleted here too (moved to `.lunasync_trash` by default) |
| File on both sides with different size or time | The newer copy overwrites the older one |
| Folder only on one side | Created on the other side, or removed if it was deleted on the other side and is empty |

Timestamps are compared with a 2-second tolerance (FAT32 drives round to
2 seconds) and a one-hour tolerance for daylight-saving shifts on FAT32.

Skipped on both sides: `System Volume Information`, `$RECYCLE.BIN`,
`Thumbs.db`, `desktop.ini`, `.DS_Store`, temp files (`*.tmp`, `~$*`, `*.part`,
`*.crdownload`) and the `.lunasync_trash` folder. Your own skip rules (patterns and specific
paths from the setup wizard) are applied on top of these. A pattern is tested
against each file or folder name and against its path inside the synced
folder, so `Cache/*` matches only a top-level `Cache` folder while `Cache`
matches one at any depth.

**Tools > Forget sync history** resets the state so the next sync copies in
both directions without propagating deletions. **Tools > Empty sync trash**
permanently removes trashed files on both sides.

## Building a standalone .exe (optional)

A ready-built 64-bit `dist\LunaSync.exe` is included. It runs on Windows 10
or 11 without Python installed. Windows SmartScreen may warn the first time
because the file is not code-signed; choose **More info > Run anyway**.

To rebuild it:

- On Windows: run `build_exe.bat` (needs Python 3.9+ from python.org).
- On a Mac or Linux box with Docker Desktop running: run `./build_exe_mac.sh`.
  It uses a container with Windows Python and PyInstaller under Wine.
