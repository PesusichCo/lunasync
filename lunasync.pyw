#!/usr/bin/env python3
"""
LunaSync - keep a local folder and a USB drive folder in step, with snapshots.

Double-click lunasync.pyw on Windows to launch (no console window appears).
On macOS/Linux run:  python3 lunasync.pyw
The first launch opens a step-by-step setup wizard.
Pure standard library: no packages to install.

How the sync works
------------------
Both folders are scanned recursively.  A small state file remembers what the
two sides looked like after the last successful sync, which lets the app tell
the difference between "a new file was added on the USB" and "a file was
deleted on the local folder":

  * file exists on only one side and was never synced  -> copy it across
  * file exists on only one side but WAS synced before  -> it was deleted on
    the other side, so delete it here too (moved to a trash folder by default)
  * file exists on both sides but differs             -> newest copy wins

Snapshots are plain .zip archives, so they can be opened with any zip tool.
"""

import ctypes
import fnmatch
import json
import os
import platform
import queue
import shutil
import string
import subprocess
import sys
import threading
import traceback
import zipfile
from collections import namedtuple
from datetime import datetime
from pathlib import Path

APP_NAME = "LunaSync"
SYNCED_MESSAGE = "Synced! Now go out and be the good the world needs - love Dad"
VERSION = "1.1.0"
IS_WINDOWS = platform.system() == "Windows"
IS_MAC = platform.system() == "Darwin"


# --------------------------------------------------------------------------- #
#  Storage locations
# --------------------------------------------------------------------------- #
def app_data_dir() -> Path:
    if IS_WINDOWS:
        base = Path(os.environ.get("APPDATA") or Path.home())
    elif IS_MAC:
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    d = base / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


DATA_DIR = app_data_dir()
CONFIG_FILE = DATA_DIR / "config.json"
STATE_FILE = DATA_DIR / "sync_state.json"
LOG_FILE = DATA_DIR / "errors.log"
DEFAULT_SNAPSHOT_DIR = DATA_DIR / "snapshots"
TRASH_DIR_NAME = ".lunasync_trash"
TMP_SUFFIX = ".lunasync-tmp"

DEFAULT_CONFIG = {
    "local_folder": "",
    "usb_folder": "",
    "usb_root": "",
    "usb_label": "",
    "snapshot_dir": str(DEFAULT_SNAPSHOT_DIR),
    "snapshot_source": "Local",
    "snapshot_before_sync": False,
    "auto_sync_on_connect": False,
    "use_trash": True,
    "skip_patterns": [],   # user glob patterns, e.g. "*.log", "node_modules", "Cache/*"
    "skip_paths": [],      # specific files/folders, relative to the synced folder
}

# Files and folders that are never synced or archived.
IGNORE_NAMES = {
    "System Volume Information", "$RECYCLE.BIN", "Thumbs.db", "desktop.ini",
    ".DS_Store", ".Spotlight-V100", ".Trashes", ".fseventsd", "lost+found",
    TRASH_DIR_NAME,
}
IGNORE_PATTERNS = ["~$*", "*.tmp", "*.crdownload", "*.part", "*" + TMP_SUFFIX]

# FAT32 (the usual USB format) stores timestamps with 2-second resolution.
MTIME_TOLERANCE = 2.0

SIDE_NAMES = {"A": "Local", "B": "USB"}

_log_lock = threading.Lock()


def ignored(name: str) -> bool:
    if name in IGNORE_NAMES:
        return True
    return any(fnmatch.fnmatch(name, pat) for pat in IGNORE_PATTERNS)


# User-defined skip rules, applied on top of the built-in ones.  Set from the
# config with apply_skip_rules(); read by scan_tree() on the worker thread.
USER_SKIP = {"patterns": [], "paths": []}


def normalise_rel(text: str) -> str:
    return text.strip().replace("\\", "/").strip("/")


def apply_skip_rules(cfg: dict) -> None:
    USER_SKIP["patterns"] = [normalise_rel(s) for s in cfg.get("skip_patterns", []) if normalise_rel(s)]
    USER_SKIP["paths"] = [normalise_rel(s) for s in cfg.get("skip_paths", []) if normalise_rel(s)]


def skipped(rel: str, name: str) -> bool:
    """True if a file/folder (relative path with '/' separators) must not be synced or archived."""
    if ignored(name):
        return True
    for pat in USER_SKIP["patterns"]:
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel, pat):
            return True
    for path in USER_SKIP["paths"]:
        if rel == path or rel.startswith(path + "/"):
            return True
    return False


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def disk_usage_of(path) -> tuple:
    """(total, used, free) bytes for the volume holding *path*, or None."""
    try:
        u = shutil.disk_usage(str(path))
        return (u.total, u.used, u.free)
    except (OSError, ValueError):
        return None


def usage_colour(usage) -> str:
    frac = usage[1] / max(usage[0], 1)
    return "#1a7f37" if frac < 0.8 else ("#b7791f" if frac < 0.95 else "#c62828")


def write_error_log(line: str) -> None:
    with _log_lock:
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line.rstrip("\n") + "\n")
        except OSError:
            pass


# --------------------------------------------------------------------------- #
#  Config / state persistence
# --------------------------------------------------------------------------- #
def load_json(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(load_json(CONFIG_FILE, {}))
    return cfg


def pair_key(a: Path, b: Path) -> str:
    return f"{os.path.normcase(str(a))}|{os.path.normcase(str(b))}"


def load_state(a: Path, b: Path) -> dict:
    all_state = load_json(STATE_FILE, {})
    return all_state.get(pair_key(a, b), {"files": {}, "dirs": []})


def save_state(a: Path, b: Path, state: dict) -> None:
    all_state = load_json(STATE_FILE, {})
    all_state[pair_key(a, b)] = state
    save_json(STATE_FILE, all_state)


# --------------------------------------------------------------------------- #
#  Drive detection
# --------------------------------------------------------------------------- #
def volume_label(root: str) -> str:
    if IS_WINDOWS:
        buf = ctypes.create_unicode_buffer(261)
        fs = ctypes.create_unicode_buffer(261)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(root), buf, 261, None, None, None, fs, 261)
        return buf.value if ok else ""
    return Path(root).name


def removable_drives():
    """Return [(root_path, label)] for removable / mounted external volumes."""
    drives = []
    try:
        if IS_WINDOWS:
            DRIVE_REMOVABLE = 2
            bitmask = ctypes.windll.kernel32.GetLogicalDrives()
            for i, letter in enumerate(string.ascii_uppercase):
                if bitmask & (1 << i):
                    root = f"{letter}:\\"
                    if ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)) == DRIVE_REMOVABLE:
                        drives.append((root, volume_label(root)))
        elif IS_MAC:
            for p in sorted(Path("/Volumes").iterdir()):
                if p.is_dir() and not p.is_symlink() and p.name != "Macintosh HD" and not p.name.startswith("com.apple."):
                    drives.append((str(p), p.name))
        else:
            user = os.environ.get("USER", "")
            for base in (Path("/media") / user, Path("/run/media") / user, Path("/media"), Path("/mnt")):
                if base.is_dir():
                    for p in sorted(base.iterdir()):
                        if p.is_dir():
                            drives.append((str(p), p.name))
    except OSError:
        pass
    return drives


def drive_root_of(path: str) -> str:
    """Best-effort root of the volume that holds *path*."""
    if IS_WINDOWS:
        drive, _ = os.path.splitdrive(path)
        return drive + "\\" if drive else ""
    if IS_MAC:
        parts = Path(path).parts
        if len(parts) >= 3 and parts[1] == "Volumes":
            return str(Path(*parts[:3]))
    for root, _ in removable_drives():
        if path.startswith(root):
            return root
    return ""


# --------------------------------------------------------------------------- #
#  Sync engine
# --------------------------------------------------------------------------- #
Action = namedtuple("Action", "op rel src dst reason")
# op: "copy"  (src side -> dst side)
#     "delete" (file on src side)
#     "mkdir"  (folder on dst side)
#     "rmdir"  (empty folder on src side)


def scan_tree(root: Path):
    """Return ({relpath: (mtime, size)}, {rel_dir}) for everything under root."""
    files, dirs = {}, set()
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
        base = "" if rel_dir == "." else rel_dir + "/"
        dirnames[:] = [d for d in dirnames if not skipped(base + d, d)]
        if rel_dir != ".":
            dirs.add(rel_dir)
        for name in filenames:
            rel = base + name
            if skipped(rel, name):
                continue
            try:
                st = os.stat(os.path.join(dirpath, name))
            except OSError:
                continue
            files[rel] = (st.st_mtime, st.st_size)
    return files, dirs


def same_file(x, y) -> bool:
    """Compare (mtime, size) tuples allowing for FAT32 quirks."""
    if x is None or y is None or x[1] != y[1]:
        return False
    diff = abs(x[0] - y[0])
    if diff <= MTIME_TOLERANCE:
        return True
    # FAT32 stores local time; after a daylight-saving change Windows reports
    # the same file exactly one hour off.  Treat that as unchanged.
    return abs(diff - 3600) <= MTIME_TOLERANCE


def plan_sync(a_root: Path, b_root: Path, state: dict):
    """Diff both sides against each other and the last-sync state."""
    a_files, a_dirs = scan_tree(a_root)
    b_files, b_dirs = scan_tree(b_root)
    last_files = {k: tuple(v) for k, v in state.get("files", {}).items()}
    last_dirs = set(state.get("dirs", []))
    actions = []

    for rel in sorted(set(a_files) | set(b_files) | set(last_files)):
        a, b, last = a_files.get(rel), b_files.get(rel), last_files.get(rel)
        if a and b:
            if same_file(a, b):
                continue
            if a[0] >= b[0]:
                actions.append(Action("copy", rel, "A", "B", "newer on Local"))
            else:
                actions.append(Action("copy", rel, "B", "A", "newer on USB"))
        elif a and not b:
            if last and same_file(a, last):
                actions.append(Action("delete", rel, "A", None, "deleted on USB"))
            else:
                actions.append(Action("copy", rel, "A", "B",
                                      "new on Local" if not last else "changed on Local, missing on USB"))
        elif b and not a:
            if last and same_file(b, last):
                actions.append(Action("delete", rel, "B", None, "deleted on Local"))
            else:
                actions.append(Action("copy", rel, "B", "A",
                                      "new on USB" if not last else "changed on USB, missing on Local"))
        # in neither: nothing to do, it simply drops out of the state

    copy_targets = {(act.dst, act.rel) for act in actions if act.op == "copy"}

    def will_receive_files(side, d):
        prefix = d + "/"
        return any(s == side and r.startswith(prefix) for s, r in copy_targets)

    for d in sorted(a_dirs | b_dirs | last_dirs):
        in_a, in_b, in_last = d in a_dirs, d in b_dirs, d in last_dirs
        if in_a and in_b:
            continue
        if in_a and not in_b:
            if in_last:
                actions.append(Action("rmdir", d, "A", None, "folder deleted on USB"))
            elif not will_receive_files("B", d):
                actions.append(Action("mkdir", d, None, "B", "new folder on Local"))
        elif in_b and not in_a:
            if in_last:
                actions.append(Action("rmdir", d, "B", None, "folder deleted on Local"))
            elif not will_receive_files("A", d):
                actions.append(Action("mkdir", d, None, "A", "new folder on USB"))

    return actions, (a_files, a_dirs), (b_files, b_dirs)


def execution_order(actions):
    order = {"mkdir": 0, "copy": 1, "delete": 2, "rmdir": 3}
    # rmdir deepest first so nested folders empty out before their parents
    return sorted(actions, key=lambda a: (order[a.op], -a.rel.count("/") if a.op == "rmdir" else 0, a.rel))


def execute_actions(actions, a_root: Path, b_root: Path, use_trash: bool,
                    log=lambda m: None, error=lambda m: None, progress=lambda i, n, what="": None):
    """Apply the plan.  Returns the number of failed actions."""
    roots = {"A": a_root, "B": b_root}
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    ordered = execution_order(actions)
    failures = 0
    for i, act in enumerate(ordered, 1):
        progress(i, len(ordered), f"{describe_action(act)}: {act.rel}")
        try:
            if act.op == "copy":
                src = roots[act.src] / act.rel
                dst = roots[act.dst] / act.rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                tmp = dst.with_name(dst.name + TMP_SUFFIX)
                shutil.copy2(src, tmp)
                os.replace(tmp, dst)
                log(f"Copied {act.rel}  ({SIDE_NAMES[act.src]} -> {SIDE_NAMES[act.dst]})")
            elif act.op == "mkdir":
                (roots[act.dst] / act.rel).mkdir(parents=True, exist_ok=True)
                log(f"Created folder {act.rel} on {SIDE_NAMES[act.dst]}")
            elif act.op == "delete":
                target = roots[act.src] / act.rel
                if use_trash:
                    dest = roots[act.src] / TRASH_DIR_NAME / stamp / act.rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(target), str(dest))
                    log(f"Moved {act.rel} to trash on {SIDE_NAMES[act.src]} ({act.reason})")
                else:
                    target.unlink()
                    log(f"Deleted {act.rel} on {SIDE_NAMES[act.src]} ({act.reason})")
            elif act.op == "rmdir":
                target = roots[act.src] / act.rel
                if target.is_dir() and not any(target.iterdir()):
                    target.rmdir()
                    log(f"Removed empty folder {act.rel} on {SIDE_NAMES[act.src]}")
                else:
                    log(f"Kept folder {act.rel} on {SIDE_NAMES[act.src]} (not empty)")
        except Exception as exc:  # noqa: BLE001 - we want to keep going
            failures += 1
            error(f"{act.op} {act.rel} ({SIDE_NAMES.get(act.src) or SIDE_NAMES.get(act.dst)}): {exc}")
    return failures


def build_state(a_scan, b_scan) -> dict:
    """State = everything that is identical on both sides right now."""
    a_files, a_dirs = a_scan
    b_files, b_dirs = b_scan
    files = {rel: list(a_files[rel]) for rel in a_files
             if rel in b_files and same_file(a_files[rel], b_files[rel])}
    return {
        "files": files,
        "dirs": sorted(a_dirs & b_dirs),
        "last_sync": datetime.now().isoformat(timespec="seconds"),
    }


def describe_action(act: Action) -> str:
    if act.op == "copy":
        return f"Copy -> {SIDE_NAMES[act.dst]}"
    if act.op == "delete":
        return f"Delete on {SIDE_NAMES[act.src]}"
    if act.op == "mkdir":
        return f"New folder on {SIDE_NAMES[act.dst]}"
    return f"Remove folder on {SIDE_NAMES[act.src]}"


# --------------------------------------------------------------------------- #
#  Snapshots
# --------------------------------------------------------------------------- #
def create_snapshot(folder: Path, snapshot_dir: Path, progress=lambda i, n, what="": None) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    name = f"{folder.name or 'root'}_{stamp}.zip"
    path = snapshot_dir / name
    tmp = path.with_name(name + TMP_SUFFIX)
    files, dirs = scan_tree(folder)
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for d in sorted(dirs):
            zf.write(folder / d, d)
        for i, rel in enumerate(sorted(files), 1):
            progress(i, len(files), f"Archiving: {rel}")
            zf.write(folder / rel, rel)
    os.replace(tmp, path)
    return path


def list_snapshots(snapshot_dir: Path):
    rows = []
    if not snapshot_dir.is_dir():
        return rows
    for p in snapshot_dir.glob("*.zip"):
        try:
            st = p.stat()
        except OSError:
            continue
        rows.append((p, datetime.fromtimestamp(st.st_mtime), st.st_size))
    rows.sort(key=lambda r: r[1], reverse=True)
    return rows


def find_file_versions(snapshot_dir: Path, needle: str):
    """Search every snapshot for members whose path contains *needle*."""
    needle = needle.lower()
    results = []
    for p, created, _ in list_snapshots(snapshot_dir):
        try:
            with zipfile.ZipFile(p) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    if needle in info.filename.lower():
                        results.append((p, created, info.filename, info.file_size,
                                        datetime(*info.date_time)))
        except (OSError, zipfile.BadZipFile):
            continue
    return results


# --------------------------------------------------------------------------- #
#  GUI
# --------------------------------------------------------------------------- #
def run_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk

    GREEN, AMBER, RED, GREY, BLUE = "#1a7f37", "#b7791f", "#c62828", "#777777", "#1565c0"
    BG, INK, MUTED, LINE, PANEL = "#ffffff", "#1f2328", "#6b7280", "#d9dde3", "#f4f6f8"
    ACCENT, ACCENT_DARK = "#2f6fed", "#1e4fc2"
    COMPUTER_COLOR, USB_COLOR, FOLDER_COLOR = "#4a5a78", "#3d6fb5", "#f4b942"

    UI_FONT = "Segoe UI" if IS_WINDOWS else ("Helvetica Neue" if IS_MAC else "DejaVu Sans")
    MONO_FONT = "Consolas" if IS_WINDOWS else ("Menlo" if IS_MAC else "DejaVu Sans Mono")

    def F(size, weight="normal"):
        return (UI_FONT, size, weight)

    # ------------------------------------------------------------ drawing
    def tint(hex_color, factor):
        """Lighten (>1) or darken (<1) a #rrggbb colour."""
        r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
        r, g, b = (max(0, min(255, int(v * factor))) for v in (r, g, b))
        return f"#{r:02x}{g:02x}{b:02x}"

    def rounded_rect(c, x1, y1, x2, y2, r, **kw):
        r = min(r, (x2 - x1) / 2, (y2 - y1) / 2)
        pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
               x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return c.create_polygon(pts, smooth=True, **kw)

    def draw_folder(c, cx, cy, s, fill=FOLDER_COLOR, tags=()):
        w, h = s, s * 0.74
        x1, y1, x2, y2 = cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2
        dark = tint(fill, 0.8)
        rounded_rect(c, x1, y1, x1 + w * 0.42, y1 + h * 0.25, s * 0.05, fill=dark, outline="", tags=tags)
        rounded_rect(c, x1, y1 + h * 0.1, x2, y2, s * 0.05, fill=dark, outline="", tags=tags)
        rounded_rect(c, x1, y1 + h * 0.32, x2, y2, s * 0.05, fill=fill, outline="", tags=tags)

    def draw_computer(c, cx, cy, s, fill=COMPUTER_COLOR, tags=()):
        w, h = s, s * 0.62
        x1, y1 = cx - w / 2, cy - h / 2 - s * 0.08
        x2, y2 = cx + w / 2, cy + h / 2 - s * 0.08
        rounded_rect(c, x1, y1, x2, y2, s * 0.06, fill=fill, outline="", tags=tags)
        rounded_rect(c, x1 + s * 0.04, y1 + s * 0.04, x2 - s * 0.04, y2 - s * 0.06, s * 0.03,
                     fill="#eaf1ff", outline="", tags=tags)
        draw_folder(c, cx, cy - s * 0.09, s * 0.3, tags=tags)
        c.create_rectangle(cx - s * 0.07, y2, cx + s * 0.07, y2 + s * 0.08, fill=fill, outline="", tags=tags)
        rounded_rect(c, cx - s * 0.26, y2 + s * 0.08, cx + s * 0.26, y2 + s * 0.13, s * 0.02,
                     fill=fill, outline="", tags=tags)

    def draw_usb(c, cx, cy, s, fill=USB_COLOR, connected=True, tags=()):
        bw, bh = s * 0.46, s * 0.62
        pw, ph = s * 0.3, s * 0.22
        top = cy - (bh + ph) / 2
        if not connected:
            fill = "#aab2bd"
        c.create_rectangle(cx - pw / 2, top, cx + pw / 2, top + ph, fill="#d4d9e0", outline="#9aa3ad", tags=tags)
        for dx in (-pw * 0.22, pw * 0.22):
            c.create_rectangle(cx + dx - s * 0.03, top + ph * 0.3, cx + dx + s * 0.03, top + ph * 0.62,
                               fill="#7d8792", outline="", tags=tags)
        rounded_rect(c, cx - bw / 2, top + ph, cx + bw / 2, top + ph + bh, s * 0.09, fill=fill, outline="", tags=tags)
        rounded_rect(c, cx - bw * 0.3, top + ph + bh * 0.18, cx + bw * 0.3, top + ph + bh * 0.58, s * 0.03,
                     fill=tint(fill, 1.25), outline="", tags=tags)
        led = GREEN if connected else "#8a929c"
        c.create_oval(cx - s * 0.045, top + ph + bh * 0.76, cx + s * 0.045, top + ph + bh * 0.76 + s * 0.09,
                      fill=led, outline="", tags=tags)

    def draw_badge(c, cx, cy, r, color, glyph, tags=()):
        c.create_oval(cx - r, cy - r, cx + r, cy + r, fill="white", outline=color, width=max(3, int(r * 0.14)), tags=tags)
        c.create_text(cx, cy, text=glyph, fill=color, font=F(int(r * 1.15), "bold"), tags=tags)

    def draw_heart(c, cx, cy, s, fill="#d6336c", tags=()):
        r = s * 0.27
        c.create_oval(cx - s * 0.5, cy - s * 0.45, cx - s * 0.5 + 2 * r, cy - s * 0.45 + 2 * r, fill=fill, outline="", tags=tags)
        c.create_oval(cx + s * 0.5 - 2 * r, cy - s * 0.45, cx + s * 0.5, cy - s * 0.45 + 2 * r, fill=fill, outline="", tags=tags)
        c.create_polygon(cx - s * 0.5 + r * 0.12, cy - s * 0.45 + r * 1.3, cx + s * 0.5 - r * 0.12, cy - s * 0.45 + r * 1.3,
                         cx, cy + s * 0.5, fill=fill, outline="", tags=tags)
        c.create_rectangle(cx - s * 0.5 + r, cy - s * 0.45 + r, cx + s * 0.5 - r, cy - s * 0.45 + r * 1.3 + 1, fill=fill, outline="", tags=tags)

    def draw_checklist(c, cx, cy, s, tags=()):
        w, h = s * 0.78, s
        x1, y1, x2, y2 = cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2
        rounded_rect(c, x1, y1, x2, y2, s * 0.07, fill="#f7f8fa", outline=LINE, width=2, tags=tags)
        rounded_rect(c, cx - w * 0.25, y1 - s * 0.05, cx + w * 0.25, y1 + s * 0.08, s * 0.03,
                     fill=COMPUTER_COLOR, outline="", tags=tags)
        for i in range(3):
            y = y1 + h * (0.3 + i * 0.22)
            c.create_oval(x1 + w * 0.12, y - s * 0.055, x1 + w * 0.12 + s * 0.11, y + s * 0.055,
                          fill=GREEN if i < 2 else "white", outline=GREEN, width=2, tags=tags)
            if i < 2:
                c.create_text(x1 + w * 0.12 + s * 0.055, y, text="✔", fill="white", font=F(int(s * 0.07), "bold"), tags=tags)
            c.create_line(x1 + w * 0.32, y, x2 - w * 0.12, y, fill="#c3c9d2", width=max(2, int(s * 0.035)), tags=tags)

    def draw_arrows(c, x1, x2, y, color, tags=(), dashed=False):
        kw = {"dash": (14, 10)} if dashed else {}
        return c.create_line(x1, y, x2, y, fill=color, width=6, arrow="both", arrowshape=(18, 22, 9),
                             capstyle="round", tags=tags, **kw)

    STATUS_STYLE = {
        "synced": (GREEN, "✔"), "pending": (AMBER, "!"), "error": (RED, "✖"),
        "working": (BLUE, "⟳"), "unknown": (GREY, "?"), "setup": (ACCENT, "1"),
    }

    # ------------------------------------------------------------ widgets
    class BigButton(tk.Canvas):
        """A large, flat, rounded button drawn on a canvas so it looks the same everywhere."""

        def __init__(self, master, text, command, primary=False, width=180, height=50, size=13, bg=BG):
            super().__init__(master, width=width, height=height, highlightthickness=0, bg=bg)
            self.text, self.command, self.primary, self.size = text, command, primary, size
            self.enabled, self.hover = True, False
            self.bind("<Enter>", lambda e: self._set_hover(True))
            self.bind("<Leave>", lambda e: self._set_hover(False))
            self.bind("<Button-1>", self._click)
            self._draw()

        def _set_hover(self, on):
            self.hover = on
            self.configure(cursor="hand2" if on and self.enabled else "")
            self._draw()

        def _click(self, _event=None):
            if self.enabled:
                self.command()

        def set_enabled(self, enabled):
            self.enabled = enabled
            self._draw()

        def set_text(self, text):
            self.text = text
            self._draw()

        def _draw(self):
            self.delete("all")
            w, h = int(self["width"]), int(self["height"])
            if not self.enabled:
                fill, fg, outline = ("#c8d0dc", "white", "") if self.primary else ("#f3f4f6", "#a0a6b0", "#e5e7eb")
            elif self.primary:
                fill, fg, outline = (ACCENT_DARK if self.hover else ACCENT), "white", ""
            else:
                fill, fg, outline = ("#eef2f8" if self.hover else "white"), INK, LINE
            rounded_rect(self, 1, 1, w - 2, h - 2, 12, fill=fill, outline=outline, width=1)
            self.create_text(w / 2, h / 2, text=self.text, fill=fg, font=F(self.size, "bold"))

    class ScrollFrame(tk.Frame):
        """A frame whose contents scroll vertically when the window is too short for them."""

        def __init__(self, master, bg=BG):
            super().__init__(master, bg=bg)
            self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, borderwidth=0, yscrollincrement=24)
            self.vbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
            self.canvas.configure(yscrollcommand=self.vbar.set)
            self.vbar.pack(side="right", fill="y")
            self.canvas.pack(side="left", fill="both", expand=True)
            self.body = tk.Frame(self.canvas, bg=bg)
            self.win = self.canvas.create_window((0, 0), window=self.body, anchor="nw")
            self.body.bind("<Configure>", lambda e: self._fit())
            self.canvas.bind("<Configure>", lambda e: self._fit())

        def _fit(self):
            cw, ch = self.canvas.winfo_width(), self.canvas.winfo_height()
            if cw < 2 or ch < 2:
                return
            h = max(self.body.winfo_reqheight(), ch)
            self.canvas.itemconfigure(self.win, width=cw, height=h)
            self.canvas.configure(scrollregion=(0, 0, cw, h))

        def scroll(self, lines):
            self.canvas.yview_scroll(lines, "units")

    def install_wheel_scrolling(root):
        """Mouse wheel scrolls the nearest ScrollFrame unless a list or text box is under the pointer."""
        def handler(event):
            w = event.widget
            if isinstance(w, str) or isinstance(w, (ttk.Treeview, tk.Text, tk.Listbox)):
                return
            while w is not None and not isinstance(w, ScrollFrame):
                w = getattr(w, "master", None)
            if w is None:
                return
            if event.num == 4:
                lines = -1
            elif event.num == 5:
                lines = 1
            elif IS_WINDOWS:
                lines = -int(event.delta / 120)
            else:
                lines = -int(event.delta) if abs(event.delta) < 20 else -int(event.delta / 40)
            if lines:
                w.scroll(lines)
        root.bind_all("<MouseWheel>", handler, add="+")
        root.bind_all("<Button-4>", handler, add="+")
        root.bind_all("<Button-5>", handler, add="+")

    def fit_label(label, text):
        """Show *text* in *label*, eliding the middle so it fits the label's current width."""
        label.full_text = text
        label.configure(text=text)
        if not getattr(label, "fit_bound", False):
            label.bind("<Configure>", lambda e: _refit(label), add="+")
            label.fit_bound = True
        label.after_idle(lambda: _refit(label))

    def _refit(label):
        if not label.winfo_exists():
            return
        text = getattr(label, "full_text", "")
        avail = label.winfo_width() - 8
        if avail < 40:
            return
        from tkinter import font as tkfont
        fnt = tkfont.Font(font=label.cget("font"))
        if fnt.measure(text) <= avail:
            if label.cget("text") != text:
                label.configure(text=text)
            return
        lo, hi = 4, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            half = mid // 2
            cand = text[:half] + "..." + text[-(mid - half):] if mid - half else text[:half] + "..."
            if fnt.measure(cand) <= avail:
                lo = mid
            else:
                hi = mid - 1
        half = lo // 2
        label.configure(text=text[:half] + "..." + text[-(lo - half):])

    class ProgressBar(tk.Canvas):
        """A tall, drawn progress bar with a caption; supports a sliding 'busy' mode."""

        def __init__(self, master, bg=BG):
            super().__init__(master, height=16, bg=bg, highlightthickness=0)
            self.fraction, self.busy, self.phase = 0.0, False, 0.0
            self.bind("<Configure>", lambda e: self._draw())

        def set(self, cur, total):
            self.busy = False
            self.fraction = min(1.0, cur / max(total, 1))
            self._draw()

        def start_busy(self):
            if not self.busy:
                self.busy = True
                self._animate()

        def reset(self):
            self.busy, self.fraction = False, 0.0
            self._draw()

        def _animate(self):
            if not self.busy or not self.winfo_exists():
                return
            self.phase = (self.phase + 0.02) % 1.0
            self._draw()
            self.after(40, self._animate)

        def _draw(self):
            self.delete("all")
            w, h = max(self.winfo_width(), 10), int(self["height"])
            rounded_rect(self, 0, 2, w, h - 2, 6, fill="#e5e9f0", outline="")
            if self.busy:
                seg = w * 0.25
                x = -seg + (w + seg) * self.phase
                rounded_rect(self, max(0, x), 2, min(w, x + seg), h - 2, 6, fill=ACCENT, outline="")
            elif self.fraction > 0:
                rounded_rect(self, 0, 2, max(12, w * self.fraction), h - 2, 6, fill=GREEN if self.fraction >= 1 else ACCENT, outline="")

    class Hero(tk.Canvas):
        """The big picture at the top: computer <-> USB with a status badge between them."""

        def __init__(self, master, app):
            super().__init__(master, height=230, bg=BG, highlightthickness=0)
            self.app = app
            self.kind, self.headline, self.detail = "unknown", "", ""
            self.local_name, self.usb_name, self.usb_connected = "", "", None
            self.usage = None
            self.arrow = None
            self.phase = 0
            self.bind("<Configure>", lambda e: self.redraw())
            for tag, step in (("local", 1), ("usb", 2)):
                self.tag_bind(tag, "<Button-1>", lambda e, s=step: app.open_setup(s))
                self.tag_bind(tag, "<Enter>", lambda e: self.configure(cursor="hand2"))
                self.tag_bind(tag, "<Leave>", lambda e: self.configure(cursor=""))
            self.after(80, self._tick)

        def set_status(self, kind, headline, detail=""):
            self.kind, self.headline, self.detail = kind, headline, detail
            self.redraw()

        def set_sides(self, local_name, usb_name, usb_connected, usage=None):
            self.local_name, self.usb_name, self.usb_connected = local_name, usb_name, usb_connected
            self.usage = usage
            self.redraw()

        def _tick(self):
            if self.kind == "working" and self.arrow:
                self.phase = (self.phase + 3) % 24
                try:
                    self.itemconfigure(self.arrow, dashoffset=self.phase)
                except tk.TclError:
                    pass
            self.after(80, self._tick)

        def redraw(self):
            self.delete("all")
            W = max(self.winfo_width(), 560)
            color, glyph = STATUS_STYLE[self.kind]
            s = max(72, min(120, int(W * 0.13)))
            icon_y = 92
            lx, ux, cx = W * 0.2, W * 0.8, W / 2
            cap_w = W * 0.3

            draw_computer(self, lx, icon_y, s, tags=("local",))
            self.create_text(lx, icon_y + 78, text="This computer", fill=INK, font=F(12, "bold"), tags=("local",))
            self.create_text(lx, icon_y + 98, text=self.local_name or "No folder chosen yet - click to choose",
                             fill=MUTED if self.local_name else ACCENT, font=F(11), tags=("local",), width=cap_w)

            connected = bool(self.usb_connected)
            draw_usb(self, ux, icon_y, s, connected=connected, tags=("usb",))
            self.create_text(ux, icon_y + 78, text="USB drive", fill=INK, font=F(12, "bold"), tags=("usb",))
            if not self.usb_name:
                usb_caption, usb_col = "No drive chosen yet - click to choose", ACCENT
            elif connected:
                usb_caption, usb_col = f"{self.usb_name}  ·  connected", GREEN
            else:
                usb_caption, usb_col = f"{self.usb_name}  ·  not connected", RED
            self.create_text(ux, icon_y + 98, text=usb_caption, fill=usb_col, font=F(11), tags=("usb",), width=cap_w)
            if connected and self.usage:
                total, used, free = self.usage
                bw, by = min(cap_w * 0.8, 220), icon_y + 112
                rounded_rect(self, ux - bw / 2, by, ux + bw / 2, by + 8, 4, fill="#e5e9f0", outline="", tags=("usb",))
                rounded_rect(self, ux - bw / 2, by, ux - bw / 2 + max(6, bw * used / max(total, 1)), by + 8, 4,
                             fill=usage_colour(self.usage), outline="", tags=("usb",))
                self.create_text(ux, by + 18, text=f"{human_size(free)} free of {human_size(total)}  ({used * 100 // max(total, 1)}% used)",
                                 fill=MUTED, font=F(10), tags=("usb",))

            arrow_color = color if self.kind not in ("unknown", "setup") else "#c3c9d2"
            self.arrow = draw_arrows(self, lx + s * 0.62, ux - s * 0.4, icon_y, arrow_color,
                                     dashed=(self.kind == "working"))
            draw_badge(self, cx, icon_y, max(26, int(s * 0.28)), color, glyph)

            self.create_text(cx, icon_y + 92, text=self.headline, fill=INK, font=F(18, "bold"), width=W * 0.45)
            self.create_text(cx, icon_y + 120, text=self.detail, fill=MUTED, font=F(12), width=W * 0.45)

    class SetupWizard(tk.Toplevel):
        """Step-by-step setup: welcome, local folder, USB drive, options, finish."""

        STEPS = ("Welcome", "Local folder", "USB drive", "Options", "Skip rules", "Finish")

        def __init__(self, app, start_step=0, first_run=False):
            super().__init__(app)
            self.app, self.first_run = app, first_run
            self.title("Set up LunaSync")
            self.configure(bg=BG)
            self.minsize(600, 440)
            self.transient(app)
            w, h = min(780, app.winfo_screenwidth() - 40), min(640, app.winfo_screenheight() - 80)
            x = app.winfo_rootx() + max(0, (app.winfo_width() - w) // 2)
            y = app.winfo_rooty() + max(0, (app.winfo_height() - h) // 2)
            self.geometry(f"{w}x{h}+{x}+{y}")

            self.local = tk.StringVar(value=app.local_var.get())
            self.usb = tk.StringVar(value=app.usb_var.get())
            self.trash = tk.BooleanVar(value=app.trash_var.get())
            self.snap_before = tk.BooleanVar(value=app.snap_before_var.get())
            self.auto_sync = tk.BooleanVar(value=app.auto_sync_var.get())
            self.snapdir = tk.StringVar(value=app.snapdir_var.get())
            self.skip_patterns = list(app.cfg.get("skip_patterns", []))
            self.skip_paths = list(app.cfg.get("skip_paths", []))
            self.drives = []

            nav = tk.Frame(self, bg=BG)
            nav.pack(side="bottom", fill="x", padx=32, pady=(8, 18))
            self._build_choices()
            self.scroller = ScrollFrame(self)
            self.scroller.pack(side="top", fill="both", expand=True)
            page = self.scroller.body
            self.banner = tk.Canvas(page, height=150, bg=BG, highlightthickness=0)
            self.banner.pack(fill="x")
            self.banner.bind("<Configure>", lambda e: self._draw_banner())
            self.title_lbl = tk.Label(page, font=F(20, "bold"), bg=BG, fg=INK)
            self.title_lbl.pack()
            self.sub_lbl = tk.Label(page, font=F(12), bg=BG, fg=MUTED, wraplength=640, justify="center")
            self.sub_lbl.pack(pady=(2, 10))
            self.body = tk.Frame(page, bg=BG)
            self.body.pack(fill="both", expand=True, padx=48, pady=(0, 12))
            self.wrap_labels = [self.sub_lbl]
            self.bind("<Configure>", self._rewrap)
            self.dots = tk.Canvas(nav, width=150, height=20, bg=BG, highlightthickness=0)
            self.dots.pack(side="left")
            self.step_lbl = tk.Label(nav, font=F(11), bg=BG, fg=MUTED)
            self.step_lbl.pack(side="left", padx=8)
            self.next_btn = BigButton(nav, "Next", self.next, primary=True, width=150, height=44)
            self.next_btn.pack(side="right")
            self.back_btn = BigButton(nav, "Back", self.back, width=110, height=44)
            self.back_btn.pack(side="right", padx=8)
            self.cancel_btn = BigButton(nav, "Cancel", self.cancel, width=110, height=44)
            self.cancel_btn.pack(side="right")

            self.step = start_step
            self.show_step()
            self.protocol("WM_DELETE_WINDOW", self.cancel)
            self.bind("<Return>", lambda e: self.next())
            self.bind("<Escape>", lambda e: self.cancel())
            self.after(50, self._modal)

        def _build_choices(self):
            """Strip above the buttons that always shows the folders chosen so far."""
            box = tk.Frame(self, bg=PANEL, padx=14, pady=6)
            box.pack(side="bottom", fill="x", padx=32, pady=(0, 4))
            box.columnconfigure(2, weight=1)
            tk.Label(box, text="Your choices", font=F(10, "bold"), bg=PANEL, fg=MUTED, anchor="w"
                     ).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 2))
            self.choice_marks, self.choice_paths = [], []
            for i, (title, step) in enumerate((("This computer", 1), ("USB drive", 2)), start=1):
                mark = tk.Label(box, text="", font=F(12, "bold"), bg=PANEL, width=2)
                mark.grid(row=i, column=0, sticky="w")
                self.choice_marks.append(mark)
                tk.Label(box, text=title, font=F(11, "bold"), bg=PANEL, fg=INK, width=13, anchor="w"
                         ).grid(row=i, column=1, sticky="w")
                path = tk.Label(box, text="", font=F(11), bg=PANEL, fg=MUTED, anchor="w", width=10, cursor="hand2")
                path.grid(row=i, column=2, sticky="ew")
                path.bind("<Button-1>", lambda e, s=step: self._goto(s))
                self.choice_paths.append(path)
            self.local.trace_add("write", lambda *a: self._update_choices())
            self.usb.trace_add("write", lambda *a: self._update_choices())
            self._update_choices()

        def _goto(self, step):
            self._harvest_skip()
            self.step = step
            self.show_step()

        def _harvest_skip(self):
            """Read the skip-pattern text box back into the list (it is rebuilt on every step change)."""
            box = getattr(self, "pattern_box", None)
            if box is not None and box.winfo_exists():
                self.skip_patterns = [ln.strip() for ln in box.get("1.0", "end").splitlines() if ln.strip()]

        def _update_choices(self):
            for idx, var in enumerate((self.local, self.usb)):
                p = var.get().strip()
                ok = bool(p) and os.path.isdir(p)
                fit_label(self.choice_paths[idx], p or "not chosen yet")
                self.choice_paths[idx].configure(fg=INK if p else ACCENT)
                self.choice_marks[idx].configure(text="✔" if ok else ("✖" if p else "·"),
                                                 fg=GREEN if ok else (RED if p else MUTED))

        def _rewrap(self, _event=None):
            wrap = max(300, self.winfo_width() - 130)
            for lbl in self.wrap_labels:
                if lbl.winfo_exists():
                    lbl.configure(wraplength=wrap)

        def _modal(self):
            try:
                self.grab_set()
                self.focus_force()
                self.lift()
            except tk.TclError:
                pass

        # ----- navigation
        def show_step(self):
            for child in self.body.winfo_children():
                child.destroy()
            self.wrap_labels = [self.sub_lbl]
            self.scroller.canvas.yview_moveto(0)
            self._update_choices()
            self._draw_banner()
            self._draw_dots()
            self.step_lbl.configure(text=f"Step {self.step + 1} of {len(self.STEPS)}  ·  {self.STEPS[self.step]}")
            builder = (self._step_welcome, self._step_local, self._step_usb, self._step_options,
                       self._step_skip, self._step_finish)[self.step]
            builder()
            self.back_btn.set_enabled(self.step > 0)
            self.next_btn.set_text({0: "Get started", len(self.STEPS) - 1: "Finish"}.get(self.step, "Next"))

        def _draw_dots(self):
            c = self.dots
            c.delete("all")
            for i in range(len(self.STEPS)):
                x = 12 + i * 30
                if i < self.step:
                    c.create_oval(x - 7, 3, x + 7, 17, fill=GREEN, outline="")
                    c.create_text(x, 10, text="✔", fill="white", font=F(8, "bold"))
                elif i == self.step:
                    c.create_oval(x - 8, 2, x + 8, 18, fill=ACCENT, outline="")
                else:
                    c.create_oval(x - 6, 4, x + 6, 16, fill="white", outline=LINE, width=2)
                if i < len(self.STEPS) - 1:
                    c.create_line(x + 9, 10, x + 21, 10, fill=LINE, width=2)

        def _draw_banner(self):
            c = self.banner
            c.delete("all")
            cx, cy = max(c.winfo_width(), 400) / 2, 78
            if self.step == 0:
                draw_computer(c, cx - 150, cy, 110)
                draw_arrows(c, cx - 80, cx + 80, cy, ACCENT)
                draw_usb(c, cx + 150, cy, 110)
                draw_badge(c, cx, cy, 28, ACCENT, "↔")
            elif self.step == 1:
                draw_computer(c, cx - 70, cy, 120)
                draw_folder(c, cx + 70, cy + 10, 120)
            elif self.step == 2:
                draw_usb(c, cx, cy, 140, connected=True)
            elif self.step == 3:
                draw_checklist(c, cx, cy, 130)
            elif self.step == 4:
                draw_folder(c, cx, cy + 6, 130)
                c.create_oval(cx + 28, cy - 44, cx + 84, cy + 12, fill="white", outline=RED, width=5)
                c.create_line(cx + 36, cy - 36, cx + 76, cy + 4, fill=RED, width=5, capstyle="round")
            else:
                draw_badge(c, cx, cy, 62, GREEN, "✔")

        def back(self):
            self._harvest_skip()
            if self.step > 0:
                self.step -= 1
                self.show_step()

        def next(self):
            if self.step == 1 and not self._validate_local():
                return
            if self.step == 2 and not self._validate_usb():
                return
            self._harvest_skip()
            if self.step == len(self.STEPS) - 1:
                self.finish()
                return
            self.step += 1
            self.show_step()

        def cancel(self):
            if self.first_run and not (self.app.local_var.get() and self.app.usb_var.get()):
                if not messagebox.askyesno(APP_NAME, "LunaSync cannot sync until both folders are chosen.\n\n"
                                           "Close setup anyway? You can reopen it any time with the Set up button.",
                                           parent=self):
                    return
            self.destroy()

        def finish(self):
            app = self.app
            app.local_var.set(self.local.get().strip())
            app.usb_var.set(self.usb.get().strip())
            app.trash_var.set(self.trash.get())
            app.snap_before_var.set(self.snap_before.get())
            app.auto_sync_var.set(self.auto_sync.get())
            app.snapdir_var.set(self.snapdir.get().strip() or str(DEFAULT_SNAPSHOT_DIR))
            app.cfg["skip_patterns"] = [normalise_rel(s) for s in self.skip_patterns if normalise_rel(s)]
            app.cfg["skip_paths"] = [normalise_rel(s) for s in self.skip_paths if normalise_rel(s)]
            app.save_settings(quiet=True)
            app.usb_present = None
            app.refresh_summary()
            app._refresh_snapshots()
            app.status_var.set("Settings saved.")
            self.destroy()
            if os.path.isdir(app.usb_var.get()):
                app.after(200, app.compare)
            else:
                app.hero.set_status("unknown", "Plug in the USB drive", "LunaSync will compare the folders as soon as it appears.")

        # ----- helpers shared by steps
        def _hint(self, parent, text, color=MUTED, pady=(6, 0)):
            lbl = tk.Label(parent, text=text, font=F(11), bg=BG, fg=color, wraplength=660, justify="left", anchor="w")
            lbl.pack(fill="x", pady=pady)
            self.wrap_labels.append(lbl)
            self._rewrap()
            return lbl

        def _path_row(self, parent, var, browse_cmd):
            row = tk.Frame(parent, bg=BG)
            row.pack(fill="x", pady=(8, 0))
            entry = ttk.Entry(row, textvariable=var, font=F(13))
            entry.pack(side="left", fill="x", expand=True, ipady=6)
            BigButton(row, "Browse...", browse_cmd, width=120, height=40, size=12).pack(side="left", padx=(10, 0))
            return entry

        # ----- steps
        def _step_welcome(self):
            self.title_lbl.configure(text="Welcome to LunaSync")
            self.sub_lbl.configure(text="Keep a folder on this computer and a folder on a USB drive identical, "
                                        "in both directions, with a safety net of snapshots.")
            for head, text in (
                ("1.  Choose a folder on this computer", "Documents, a project, anything you want carried on the USB drive."),
                ("2.  Choose the USB drive", "LunaSync lists the drives that are plugged in right now."),
                ("3.  Pick a few options", "Safe deletes, snapshots and automatic sync when the drive is plugged in."),
            ):
                tk.Label(self.body, text=head, font=F(13, "bold"), bg=BG, fg=INK, anchor="w").pack(fill="x", pady=(10, 0))
                self._hint(self.body, text, pady=(0, 0))
            self._hint(self.body, "Takes about a minute. Nothing is copied until you click Sync Now.", color=ACCENT, pady=(18, 0))

        def _step_local(self):
            self.title_lbl.configure(text="Which folder on this computer?")
            self.sub_lbl.configure(text="This folder will be mirrored onto the USB drive. "
                                        "Changes made on either side are carried across.")
            entry = self._path_row(self.body, self.local, self._browse_local)
            entry.focus_set()
            self.local_msg = self._hint(self.body, "")
            quick = tk.Frame(self.body, bg=BG)
            quick.pack(fill="x", pady=(14, 0))
            tk.Label(quick, text="Quick picks:", font=F(11), bg=BG, fg=MUTED).pack(side="left")
            for name in ("Documents", "Desktop", "Pictures"):
                p = Path.home() / name
                if p.is_dir():
                    BigButton(quick, name, lambda p=p: self.local.set(str(p)), width=110, height=34, size=11
                              ).pack(side="left", padx=(8, 0))
            self.local.trace_add("write", lambda *a: self._validate_local(quiet=True))
            self._validate_local(quiet=True)

        def _browse_local(self):
            d = filedialog.askdirectory(title="Choose the folder on this computer",
                                        initialdir=self.local.get() or str(Path.home()), parent=self)
            if d:
                self.local.set(os.path.normpath(d))

        def _validate_local(self, quiet=False):
            p = self.local.get().strip()
            ok = bool(p) and os.path.isdir(p)
            if hasattr(self, "local_msg") and self.local_msg.winfo_exists():
                if not p:
                    self.local_msg.configure(text="Type a path or click Browse.", fg=MUTED)
                elif ok:
                    self.local_msg.configure(text="✔  Folder found.", fg=GREEN)
                else:
                    self.local_msg.configure(text="✖  That folder does not exist.", fg=RED)
            if not ok and not quiet:
                messagebox.showerror(APP_NAME, "Please choose a folder that exists on this computer.", parent=self)
            return ok

        def _step_usb(self):
            self.title_lbl.configure(text="Which USB drive?")
            self.sub_lbl.configure(text="Click a drive below to sync with its top level, or choose a folder on it. "
                                        "LunaSync remembers the drive by name, even if it comes back under a different letter.")
            head = tk.Frame(self.body, bg=BG)
            head.pack(fill="x")
            tk.Label(head, text="Drives plugged in right now", font=F(13, "bold"), bg=BG, fg=INK).pack(side="left")
            BigButton(head, "Refresh", self._fill_drives, width=100, height=34, size=11).pack(side="right")
            self.cards = tk.Frame(self.body, bg=BG)
            self.cards.pack(fill="x", pady=(8, 0))
            self._fill_drives()
            tk.Label(self.body, text="Sync with this folder on the drive:", font=F(11), bg=BG, fg=MUTED, anchor="w"
                     ).pack(fill="x", pady=(14, 0))
            self._path_row(self.body, self.usb, self._browse_usb)
            self.usb_msg = self._hint(self.body, "")
            self.usb.trace_add("write", lambda *a: self._validate_usb(quiet=True))
            self._validate_usb(quiet=True)

        def _fill_drives(self):
            for child in self.cards.winfo_children():
                child.destroy()
            self.drives = removable_drives()
            if not self.drives:
                box = tk.Frame(self.cards, bg=PANEL, padx=16, pady=16)
                box.pack(fill="x")
                tk.Label(box, text="No USB drive found.", font=F(13, "bold"), bg=PANEL, fg=INK).pack(anchor="w")
                tk.Label(box, text="Plug one in and click Refresh, or use Browse to pick any folder.",
                         font=F(11), bg=PANEL, fg=MUTED).pack(anchor="w")
                return
            for root, label in self.drives[:4]:
                self._drive_card(root, label)

        def _drive_card(self, root, label):
            selected = os.path.normcase(self.usb.get().strip()).startswith(os.path.normcase(root)) and bool(self.usb.get().strip())
            bg = "#e8f0ff" if selected else "white"
            card = tk.Frame(self.cards, bg=bg, highlightbackground=ACCENT if selected else LINE,
                            highlightthickness=2, padx=12, pady=8, cursor="hand2")
            card.pack(fill="x", pady=3)
            icon = tk.Canvas(card, width=44, height=44, bg=bg, highlightthickness=0)
            icon.pack(side="left")
            draw_usb(icon, 22, 22, 40)
            txt = tk.Frame(card, bg=bg)
            txt.pack(side="left", fill="x", expand=True, padx=10)
            tk.Label(txt, text=label or root, font=F(13, "bold"), bg=bg, fg=INK, anchor="w").pack(fill="x")
            usage = disk_usage_of(root)
            detail = root if not usage else f"{root}   ·   {human_size(usage[2])} free of {human_size(usage[0])}"
            tk.Label(txt, text=detail, font=F(10), bg=bg, fg=MUTED, anchor="w").pack(fill="x")
            if usage:
                meter = tk.Canvas(txt, height=6, bg=bg, highlightthickness=0)
                meter.pack(fill="x", pady=(3, 0))
                meter.bind("<Configure>", lambda e, m=meter, u=usage: (m.delete("all"),
                           rounded_rect(m, 0, 0, e.width, 6, 3, fill="#e5e9f0", outline=""),
                           rounded_rect(m, 0, 0, max(4, e.width * u[1] / max(u[0], 1)), 6, 3, fill=usage_colour(u), outline="")))
            BigButton(card, "Choose folder on it...", lambda: self._browse_usb(root), width=170, height=34, size=11, bg=bg
                      ).pack(side="right")

            def pick(_e=None, r=root):
                self.usb.set(r)
                self._fill_drives()
            for wdg in (card, icon, txt, *txt.winfo_children()):
                wdg.bind("<Button-1>", pick)

        def _browse_usb(self, initial=None):
            d = filedialog.askdirectory(title="Choose the folder on the USB drive",
                                        initialdir=initial or self.usb.get() or None, parent=self)
            if d:
                self.usb.set(os.path.normpath(d))
                self._fill_drives()

        def _validate_usb(self, quiet=False):
            a, b = self.local.get().strip(), self.usb.get().strip()
            msg, ok = "", True
            if not b:
                msg, ok = "Click a drive above, or Browse to a folder.", False
            elif not os.path.isdir(b):
                msg, ok = "✖  That folder is not available right now.", False
            else:
                try:
                    if a and os.path.samefile(a, b):
                        msg, ok = "✖  The USB folder must be different from the local folder.", False
                    else:
                        ra, rb = str(Path(a).resolve()), str(Path(b).resolve())
                        if a and (ra.startswith(rb + os.sep) or rb.startswith(ra + os.sep)):
                            msg, ok = "✖  One folder is inside the other; that cannot be synced.", False
                        else:
                            msg = "✔  Ready to sync with this folder."
                except OSError:
                    msg = "✔  Ready to sync with this folder."
            if hasattr(self, "usb_msg") and self.usb_msg.winfo_exists():
                self.usb_msg.configure(text=msg, fg=GREEN if ok else (RED if b else MUTED))
            if not ok and not quiet:
                messagebox.showerror(APP_NAME, msg.lstrip("✖ ") or "Please choose the USB drive folder.", parent=self)
            return ok

        def _step_options(self):
            self.title_lbl.configure(text="A few options")
            self.sub_lbl.configure(text="The defaults are the safe choice. You can change these later from the main window.")
            for var, head, text in (
                (self.trash, "Keep deleted files in a trash folder (recommended)",
                 "When a file is deleted on one side, LunaSync moves the other copy into a .lunasync_trash folder "
                 "instead of erasing it. Empty it from the Tools menu when you are sure."),
                (self.snap_before, "Take a snapshot of the local folder before every sync",
                 "A zip archive of the whole folder, so any earlier version of a file can be brought back."),
                (self.auto_sync, "Sync automatically when the USB drive is plugged in",
                 "LunaSync watches for the drive while it is open and syncs without asking."),
            ):
                row = tk.Frame(self.body, bg=BG)
                row.pack(fill="x", pady=(8, 0))
                tk.Checkbutton(row, text=head, variable=var, font=F(13, "bold"), bg=BG, fg=INK,
                               activebackground=BG, anchor="w").pack(fill="x")
                desc = tk.Label(row, text=text, font=F(11), bg=BG, fg=MUTED, wraplength=620, justify="left", anchor="w")
                desc.pack(fill="x", padx=(28, 0))
                self.wrap_labels.append(desc)
            self._rewrap()
            tk.Label(self.body, text="Store snapshots in:", font=F(11), bg=BG, fg=MUTED, anchor="w").pack(fill="x", pady=(16, 0))
            self._path_row(self.body, self.snapdir, self._browse_snapdir)

        def _browse_snapdir(self):
            d = filedialog.askdirectory(title="Where should snapshots be stored?",
                                        initialdir=self.snapdir.get() or None, parent=self)
            if d:
                self.snapdir.set(os.path.normpath(d))

        def _step_skip(self):
            self.title_lbl.configure(text="Anything to leave out?")
            self.sub_lbl.configure(text="Files and folders matching these rules are ignored on both sides: never copied, "
                                        "never deleted, never archived. System files such as .DS_Store and Thumbs.db "
                                        "are always skipped.")
            cols = tk.Frame(self.body, bg=BG)
            cols.pack(fill="both", expand=True)
            cols.columnconfigure(0, weight=1, uniform="half")
            cols.columnconfigure(1, weight=1, uniform="half")

            left = tk.Frame(cols, bg=BG)
            left.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
            tk.Label(left, text="Skip patterns, one per line", font=F(13, "bold"), bg=BG, fg=INK, anchor="w").pack(fill="x")
            tk.Label(left, text="Examples:  *.log    node_modules    Cache/*    ~$*", font=F(10), bg=BG, fg=MUTED,
                     anchor="w").pack(fill="x", pady=(0, 4))
            self.pattern_box = tk.Text(left, height=7, font=(MONO_FONT, 12), wrap="none", relief="solid", bd=1,
                                       highlightthickness=0, padx=6, pady=4)
            self.pattern_box.pack(fill="both", expand=True)
            self.pattern_box.insert("1.0", "\n".join(self.skip_patterns))
            tk.Label(left, text="A pattern is matched against each file or folder name, and against its path "
                                "inside the synced folder.", font=F(10), bg=BG, fg=MUTED, anchor="w", justify="left",
                     wraplength=300).pack(fill="x", pady=(4, 0))

            right = tk.Frame(cols, bg=BG)
            right.grid(row=0, column=1, sticky="nsew")
            tk.Label(right, text="Specific files or folders", font=F(13, "bold"), bg=BG, fg=INK, anchor="w").pack(fill="x")
            tk.Label(right, text="Paths are relative to the synced folder.", font=F(10), bg=BG, fg=MUTED,
                     anchor="w").pack(fill="x", pady=(0, 4))
            lb_frame = tk.Frame(right, bg=BG)
            lb_frame.pack(fill="both", expand=True)
            self.skip_list = tk.Listbox(lb_frame, height=7, font=F(11), relief="solid", bd=1, highlightthickness=0,
                                        selectmode="extended", activestyle="none")
            sb = ttk.Scrollbar(lb_frame, orient="vertical", command=self.skip_list.yview)
            self.skip_list.configure(yscrollcommand=sb.set)
            self.skip_list.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            for item in self.skip_paths:
                self.skip_list.insert("end", item)
            btns = tk.Frame(right, bg=BG)
            btns.pack(fill="x", pady=(6, 0))
            BigButton(btns, "Add file...", lambda: self._add_skip(False), width=96, height=32, size=11).pack(side="left")
            BigButton(btns, "Add folder...", lambda: self._add_skip(True), width=108, height=32, size=11).pack(side="left", padx=6)
            BigButton(btns, "Remove", self._remove_skip, width=90, height=32, size=11).pack(side="left")

        def _add_skip(self, folder):
            base = self.local.get().strip() or str(Path.home())
            if folder:
                chosen = filedialog.askdirectory(title="Folder to skip", initialdir=base, parent=self)
                chosen = [chosen] if chosen else []
            else:
                chosen = list(filedialog.askopenfilenames(title="Files to skip", initialdir=base, parent=self))
            for full in chosen:
                rel = self._relative_to_sync(full)
                if rel is None:
                    messagebox.showwarning(APP_NAME, f"{full}\n\nis not inside either synced folder, so only its name "
                                           f"will be used as a skip pattern.", parent=self)
                    rel = Path(full).name
                    if rel not in self.skip_patterns:
                        self.skip_patterns.append(rel)
                        self.pattern_box.insert("end", ("\n" if self.pattern_box.get("1.0", "end").strip() else "") + rel)
                    continue
                if rel and rel not in self.skip_paths:
                    self.skip_paths.append(rel)
                    self.skip_list.insert("end", rel)

        def _relative_to_sync(self, full):
            for root in (self.local.get().strip(), self.usb.get().strip()):
                if not root:
                    continue
                try:
                    rel = Path(full).resolve().relative_to(Path(root).resolve())
                except (ValueError, OSError):
                    continue
                return normalise_rel(str(rel).replace(os.sep, "/"))
            return None

        def _remove_skip(self):
            for idx in reversed(self.skip_list.curselection()):
                self.skip_list.delete(idx)
                del self.skip_paths[idx]

        def _step_finish(self):
            self.title_lbl.configure(text="All set")
            self.sub_lbl.configure(text="Click Finish to save. LunaSync will compare the two folders straight away "
                                        "and show you exactly what a sync would do before anything is copied.")
            grid = tk.Frame(self.body, bg=PANEL, padx=18, pady=14)
            grid.pack(fill="x", pady=(6, 0))
            grid.columnconfigure(1, weight=1)
            opts = [n for v, n in ((self.trash, "trash folder on"), (self.snap_before, "snapshot before sync"),
                                   (self.auto_sync, "auto-sync on connect")) if v.get()]
            for i, (k, v) in enumerate((
                ("This computer", self.local.get()),
                ("USB drive", self.usb.get()),
                ("Options", ", ".join(opts) or "none"),
                ("Snapshots", self.snapdir.get()),
                ("Skipping", ", ".join(self.skip_patterns + self.skip_paths) or "nothing extra"),
            )):
                tk.Label(grid, text=k, font=F(12, "bold"), bg=PANEL, fg=INK, anchor="w").grid(row=i, column=0, sticky="w", pady=4, padx=(0, 18))
                tk.Label(grid, text=v, font=F(12), bg=PANEL, fg=MUTED, anchor="w", wraplength=480, justify="left").grid(row=i, column=1, sticky="w", pady=4)

    class LunaSyncApp(tk.Tk):
        def __init__(self):
            super().__init__()
            self.title(f"{APP_NAME} {VERSION}")
            self.geometry(f"{min(1000, self.winfo_screenwidth() - 40)}x{min(900, self.winfo_screenheight() - 100)}")
            self.minsize(720, 480)
            self.configure(bg=BG)
            self.cfg = load_config()
            apply_skip_rules(self.cfg)
            self.q = queue.Queue()
            self.busy = False
            self.usb_present = None
            self.last_actions = []
            self.wizard = None
            self._build_menu()
            self._build_ui()
            self._load_error_log()
            self._refresh_snapshots()
            self.refresh_summary()
            self.protocol("WM_DELETE_WINDOW", self._on_close)
            self.after(100, self._poll_queue)
            self.after(500, self._check_drive)
            if not self.is_configured():
                self.hero.set_status("setup", "Let's get you set up", "Choose a folder on this computer and a USB drive. It takes about a minute.")
                self.after(400, lambda: self.open_setup(0, first_run=True))
            elif os.path.isdir(self.cfg["usb_folder"]):
                self.after(800, self.compare)
            else:
                self.hero.set_status("unknown", "Plug in the USB drive", "LunaSync will compare the folders as soon as it appears.")

        # ----------------------------------------------------------------- UI
        def _build_menu(self):
            menubar = tk.Menu(self)
            tools = tk.Menu(menubar, tearoff=0)
            tools.add_command(label="Set up / change folders...", command=lambda: self.open_setup(0))
            tools.add_command(label="Options...", command=lambda: self.open_setup(3))
            tools.add_command(label="Skip rules...", command=lambda: self.open_setup(4))
            tools.add_separator()
            tools.add_command(label="Open settings folder", command=lambda: open_in_explorer(DATA_DIR))
            tools.add_command(label="Empty sync trash on both sides...", command=self.empty_trash)
            tools.add_command(label="Forget sync history (treat next sync as first)", command=self.forget_state)
            menubar.add_cascade(label="Tools", menu=tools)
            helpm = tk.Menu(menubar, tearoff=0)
            helpm.add_command(label="How syncing works", command=self.show_help)
            menubar.add_cascade(label="Help", menu=helpm)
            self.config(menu=menubar)

        def _build_ui(self):
            style = ttk.Style(self)
            if IS_WINDOWS:
                try:
                    style.theme_use("vista")
                except tk.TclError:
                    pass
            style.configure("Treeview", rowheight=24, font=F(11))
            style.configure("Treeview.Heading", font=F(11, "bold"))
            style.configure("TNotebook.Tab", font=F(11), padding=(14, 6))

            self.local_var = tk.StringVar(value=self.cfg["local_folder"])
            self.usb_var = tk.StringVar(value=self.cfg["usb_folder"])
            self.snap_before_var = tk.BooleanVar(value=self.cfg["snapshot_before_sync"])
            self.auto_sync_var = tk.BooleanVar(value=self.cfg["auto_sync_on_connect"])
            self.trash_var = tk.BooleanVar(value=self.cfg["use_trash"])
            self.snapdir_var = tk.StringVar(value=self.cfg["snapshot_dir"])

            bar = tk.Frame(self, bg=BG)
            bar.pack(side="bottom", fill="x", padx=16, pady=(0, 8))
            self.status_var = tk.StringVar(value="Ready.")
            tk.Label(bar, textvariable=self.status_var, bg=BG, fg=MUTED, font=F(11), anchor="w").pack(fill="x")

            self.scroller = ScrollFrame(self)
            self.scroller.pack(side="top", fill="both", expand=True)
            page = self.scroller.body
            install_wheel_scrolling(self)

            self.hero = Hero(page, self)
            self.hero.pack(fill="x", padx=16, pady=(10, 0))

            actions = tk.Frame(page, bg=BG)
            actions.pack(pady=(2, 8))
            self.sync_btn = BigButton(actions, "Sync Now", self.sync_now, primary=True, width=220, height=56, size=15)
            self.compare_btn = BigButton(actions, "Compare only", self.compare, width=160, height=56)
            self.snap_btn = BigButton(actions, "Snapshot Now", self.snapshot_now, width=160, height=56)
            self.compare_btn.pack(side="left", padx=6)
            self.sync_btn.pack(side="left", padx=6)
            self.snap_btn.pack(side="left", padx=6)

            prog = tk.Frame(page, bg=BG)
            prog.pack(fill="x", padx=16, pady=(0, 8))
            self.progress_text = tk.Label(prog, text="", font=F(11), bg=BG, fg=MUTED, anchor="w", width=10)
            self.progress_text.pack(side="top", fill="x")
            self.progress = ProgressBar(prog)
            self.progress.pack(side="top", fill="x", pady=(2, 0))

            self._build_summary(page)

            nb = ttk.Notebook(page)
            nb.pack(fill="both", expand=True, padx=16, pady=(6, 4))
            self.sync_tab = ttk.Frame(nb)
            self.snap_tab = ttk.Frame(nb)
            self.log_tab = ttk.Frame(nb)
            nb.add(self.sync_tab, text="  Pending changes  ")
            nb.add(self.snap_tab, text="  Snapshots / Previous versions  ")
            nb.add(self.log_tab, text="  Activity & errors  ")
            self.nb = nb
            self._build_sync_tab()
            self._build_snapshot_tab()
            self._build_log_tab()

        def _build_summary(self, parent):
            box = tk.Frame(parent, bg=PANEL, padx=14, pady=8)
            box.pack(fill="x", padx=16)
            box.columnconfigure(2, weight=1)
            self.summary_icons, self.summary_paths, self.summary_states = [], [], []
            for i, (title, step) in enumerate((("This computer", 1), ("USB drive", 2))):
                icon = tk.Canvas(box, width=40, height=36, bg=PANEL, highlightthickness=0)
                icon.grid(row=i, column=0, padx=(0, 8), pady=1)
                self.summary_icons.append(icon)
                tk.Label(box, text=title, font=F(12, "bold"), bg=PANEL, fg=INK, width=13, anchor="w").grid(row=i, column=1, sticky="w")
                path = tk.Label(box, text="", font=F(11), bg=PANEL, fg=MUTED, anchor="w", width=10)
                path.grid(row=i, column=2, sticky="ew")
                self.summary_paths.append(path)
                state = tk.Label(box, text="", font=F(11, "bold"), bg=PANEL, anchor="e")
                state.grid(row=i, column=3, sticky="e", padx=10)
                self.summary_states.append(state)
                BigButton(box, "Change...", lambda s=step: self.open_setup(s), width=100, height=28, size=11, bg=PANEL
                          ).grid(row=i, column=4, pady=1)
            tk.Label(box, text="Options", font=F(12, "bold"), bg=PANEL, fg=INK, width=13, anchor="w").grid(row=2, column=1, sticky="w")
            self.summary_opts = tk.Label(box, text="", font=F(11), bg=PANEL, fg=MUTED, anchor="w")
            self.summary_opts.grid(row=2, column=2, columnspan=2, sticky="ew")
            BigButton(box, "Options...", lambda: self.open_setup(3), width=100, height=28, size=11, bg=PANEL
                      ).grid(row=2, column=4, pady=1)
            tk.Label(box, text="Skipping", font=F(12, "bold"), bg=PANEL, fg=INK, width=13, anchor="w").grid(row=3, column=1, sticky="w")
            self.summary_skip = tk.Label(box, text="", font=F(11), bg=PANEL, fg=MUTED, anchor="w", width=10)
            self.summary_skip.grid(row=3, column=2, columnspan=2, sticky="ew")
            BigButton(box, "Skip rules...", lambda: self.open_setup(4), width=100, height=28, size=11, bg=PANEL
                      ).grid(row=3, column=4, pady=1)
            draw_folder(self.summary_icons[0], 20, 18, 32)

        def refresh_summary(self):
            local, usb = self.local_var.get().strip(), self.usb_var.get().strip()
            present = bool(usb) and os.path.isdir(usb)
            fit_label(self.summary_paths[0], local or "Not chosen yet")
            self.summary_paths[0].configure(fg=MUTED if local else ACCENT)
            self.summary_states[0].configure(text="" if not local else ("ready" if os.path.isdir(local) else "missing"),
                                             fg=GREEN if os.path.isdir(local) else RED)
            fit_label(self.summary_paths[1], usb or "Not chosen yet")
            self.summary_paths[1].configure(fg=MUTED if usb else ACCENT)
            usage = disk_usage_of(usb) if present else None
            self.last_usage_text = f"{human_size(usage[2])} free of {human_size(usage[0])}" if usage else ""
            usb_state = "" if not usb else (f"connected  ·  {self.last_usage_text}" if usage else ("connected" if present else "not connected"))
            self.summary_states[1].configure(text=usb_state, fg=GREEN if present else RED)
            icon = self.summary_icons[1]
            icon.delete("all")
            draw_usb(icon, 20, 18, 34, connected=present or not usb)
            opts = [n for v, n in ((self.trash_var, "Trash on"), (self.snap_before_var, "Snapshot before sync"),
                                   (self.auto_sync_var, "Auto-sync on connect")) if v.get()]
            self.summary_opts.configure(text="  ·  ".join(opts) or "No extras enabled")
            rules = self.cfg.get("skip_patterns", []) + self.cfg.get("skip_paths", [])
            fit_label(self.summary_skip, "  ·  ".join(rules) if rules else "Only system files (add rules to skip more)")
            usb_name = self.cfg.get("usb_label") or (Path(usb).name if usb else "")
            self.hero.set_sides(Path(local).name if local else "", usb_name or usb, present, usage)

        def is_configured(self):
            return bool(self.local_var.get().strip()) and bool(self.usb_var.get().strip())

        def open_setup(self, step=0, first_run=False):
            if self.wizard is not None and self.wizard.winfo_exists():
                self.wizard.step = step
                self.wizard.show_step()
                self.wizard.lift()
                return
            self.wizard = SetupWizard(self, start_step=step, first_run=first_run)

        def _build_sync_tab(self):
            t = self.sync_tab
            hint = ttk.Label(t, text="Compare shows what a sync would do. Green rows copy files, red rows delete, blue rows create folders.",
                             foreground=MUTED, font=F(11))
            hint.pack(anchor="w", padx=8, pady=(8, 4))
            pend = ttk.Frame(t)
            pend.pack(fill="both", expand=True, padx=8, pady=(0, 8))
            cols = ("action", "file", "reason")
            self.plan_tree = ttk.Treeview(pend, columns=cols, show="headings", selectmode="browse", height=6)
            self.plan_tree.heading("action", text="Action")
            self.plan_tree.heading("file", text="File / folder")
            self.plan_tree.heading("reason", text="Reason")
            self.plan_tree.column("action", width=170, stretch=False)
            self.plan_tree.column("file", width=420)
            self.plan_tree.column("reason", width=220)
            self.plan_tree.tag_configure("copy", foreground=GREEN)
            self.plan_tree.tag_configure("delete", foreground=RED)
            self.plan_tree.tag_configure("rmdir", foreground=RED)
            self.plan_tree.tag_configure("mkdir", foreground=BLUE)
            vs = ttk.Scrollbar(pend, orient="vertical", command=self.plan_tree.yview)
            self.plan_tree.configure(yscrollcommand=vs.set)
            self.plan_tree.pack(side="left", fill="both", expand=True)
            vs.pack(side="right", fill="y")

        def _build_snapshot_tab(self):
            t = self.snap_tab
            top = ttk.LabelFrame(t, text="Snapshots are compressed .zip archives of a whole folder")
            top.pack(fill="x", padx=8, pady=8)
            top.columnconfigure(1, weight=1)
            ttk.Label(top, text="Store snapshots in:").grid(row=0, column=0, sticky="w", padx=6, pady=4)
            ttk.Entry(top, textvariable=self.snapdir_var).grid(row=0, column=1, sticky="ew", padx=4)
            ttk.Button(top, text="Browse...", command=self.pick_snapdir).grid(row=0, column=2, padx=4)
            ttk.Label(top, text="Folder to archive:").grid(row=1, column=0, sticky="w", padx=6, pady=4)
            self.snap_src = ttk.Combobox(top, state="readonly", values=("Local", "USB"), width=10)
            self.snap_src.set(self.cfg.get("snapshot_source", "Local"))
            self.snap_src.grid(row=1, column=1, sticky="w", padx=4)
            ttk.Button(top, text="Create snapshot now", command=self.snapshot_now).grid(row=1, column=2, padx=4, pady=4)

            mid = ttk.Frame(t)
            mid.pack(fill="both", expand=True, padx=8, pady=(0, 8))
            cols = ("name", "created", "size")
            self.snap_tree = ttk.Treeview(mid, columns=cols, show="headings", selectmode="browse", height=4)
            self.snap_tree.heading("name", text="Snapshot")
            self.snap_tree.heading("created", text="Created")
            self.snap_tree.heading("size", text="Size")
            self.snap_tree.column("name", width=420)
            self.snap_tree.column("created", width=170, stretch=False)
            self.snap_tree.column("size", width=100, stretch=False, anchor="e")
            vs = ttk.Scrollbar(mid, orient="vertical", command=self.snap_tree.yview)
            self.snap_tree.configure(yscrollcommand=vs.set)
            self.snap_tree.pack(side="left", fill="both", expand=True)
            vs.pack(side="right", fill="y")
            self.snap_tree.bind("<Double-1>", lambda e: self.browse_snapshot())

            bottom = ttk.Frame(t)
            bottom.pack(fill="x", padx=8, pady=(0, 8))
            for text, cmd in (
                ("Refresh", self._refresh_snapshots),
                ("Browse contents...", self.browse_snapshot),
                ("Find previous versions of a file...", self.find_versions),
                ("Restore whole snapshot to...", self.restore_snapshot),
                ("Delete snapshot", self.delete_snapshot),
                ("Open snapshot folder", lambda: open_in_explorer(Path(self.snapdir_var.get()))),
            ):
                ttk.Button(bottom, text=text, command=cmd).pack(side="left", padx=3)

        def _build_log_tab(self):
            t = self.log_tab
            top = ttk.Frame(t)
            top.pack(fill="x", padx=8, pady=8)
            ttk.Label(top, text=f"Errors are also written to {LOG_FILE}").pack(side="left")
            ttk.Button(top, text="Open log file", command=lambda: open_in_explorer(LOG_FILE)).pack(side="right", padx=3)
            ttk.Button(top, text="Clear log", command=self.clear_log).pack(side="right", padx=3)
            self.show_activity = tk.BooleanVar(value=True)
            ttk.Checkbutton(top, text="Show activity as well as errors", variable=self.show_activity,
                            command=self._apply_log_filter).pack(side="right", padx=8)

            body = ttk.Frame(t)
            body.pack(fill="both", expand=True, padx=8, pady=(0, 8))
            self.log_text = tk.Text(body, wrap="none", state="disabled", font=(MONO_FONT, 11), height=6)
            self.log_text.tag_configure("error", foreground=RED)
            self.log_text.tag_configure("info", foreground="#333333")
            vs = ttk.Scrollbar(body, orient="vertical", command=self.log_text.yview)
            hs = ttk.Scrollbar(body, orient="horizontal", command=self.log_text.xview)
            self.log_text.configure(yscrollcommand=vs.set, xscrollcommand=hs.set)
            self.log_text.grid(row=0, column=0, sticky="nsew")
            vs.grid(row=0, column=1, sticky="ns")
            hs.grid(row=1, column=0, sticky="ew")
            body.rowconfigure(0, weight=1)
            body.columnconfigure(0, weight=1)
            self.log_entries = []  # (tag, text)

        # ------------------------------------------------------------ helpers
        def _post(self, *msg):
            self.q.put(msg)

        def _poll_queue(self):
            try:
                while True:
                    msg = self.q.get_nowait()
                    self._handle(msg)
            except queue.Empty:
                pass
            self.after(100, self._poll_queue)

        def _handle(self, msg):
            kind = msg[0]
            if kind == "log":
                self._append_log("info", msg[1])
                self.status_var.set(msg[1])
            elif kind == "error":
                self._append_log("error", msg[1])
                self.status_var.set("Error: " + msg[1])
            elif kind == "plan":
                self._show_plan(msg[1])
            elif kind == "status":
                self._set_status(*msg[1:])
            elif kind == "progress":
                cur, total = msg[1], msg[2]
                what = msg[3] if len(msg) > 3 else ""
                self.progress.set(cur, total)
                fit_label(self.progress_text, f"{cur} of {total}" + (f"  ·  {what}" if what else ""))
            elif kind == "scanning":
                self.progress.start_busy()
                fit_label(self.progress_text, msg[1] if len(msg) > 1 else "Scanning both folders...")
            elif kind == "done":
                self.progress.reset()
                fit_label(self.progress_text, "")
                self._set_busy(False)
            elif kind == "snapshots_changed":
                self._refresh_snapshots()
            elif kind == "toast":
                self.show_toast(msg[1])
            elif kind == "info":
                messagebox.showinfo(msg[1], msg[2])
            elif kind == "versions":
                self._show_versions(msg[1], msg[2])

        def _set_busy(self, busy):
            self.busy = busy
            for b in (self.compare_btn, self.sync_btn, self.snap_btn):
                b.set_enabled(not busy)

        def _set_status(self, kind, headline, detail=""):
            self.hero.set_status(kind, headline, detail)
            if kind == "pending" and self.last_actions:
                self.nb.select(self.sync_tab)

        def _append_log(self, tag, text):
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            line = f"[{stamp}] {'ERROR' if tag == 'error' else 'info '} {text}"
            self.log_entries.append((tag, line))
            if tag == "error":
                write_error_log(line)
            if tag == "error" or self.show_activity.get():
                self._write_log_line(tag, line)

        def _write_log_line(self, tag, line):
            self.log_text.configure(state="normal")
            self.log_text.insert("end", line + "\n", tag)
            self.log_text.see("end")
            self.log_text.configure(state="disabled")

        def _apply_log_filter(self):
            self.log_text.configure(state="normal")
            self.log_text.delete("1.0", "end")
            self.log_text.configure(state="disabled")
            for tag, line in self.log_entries:
                if tag == "error" or self.show_activity.get():
                    self._write_log_line(tag, line)

        def _load_error_log(self):
            try:
                lines = LOG_FILE.read_text(encoding="utf-8").splitlines()[-500:]
            except OSError:
                return
            for line in lines:
                self.log_entries.append(("error", line))
                self._write_log_line("error", line)

        def _show_plan(self, actions):
            self.last_actions = actions
            self.plan_tree.delete(*self.plan_tree.get_children())
            for act in execution_order(actions):
                self.plan_tree.insert("", "end", values=(describe_action(act), act.rel, act.reason), tags=(act.op,))

        def roots(self):
            a = Path(self.local_var.get().strip())
            b = Path(self.usb_var.get().strip())
            return a, b

        def _validate(self, need_usb=True):
            a, b = self.roots()
            if not self.is_configured() or not a.is_dir():
                if messagebox.askyesno(APP_NAME, "LunaSync is not set up yet.\n\nChoose the folders now?"):
                    self.open_setup(1 if not self.local_var.get().strip() or not a.is_dir() else 2)
                return None
            if need_usb:
                if not b.is_dir():
                    messagebox.showerror(APP_NAME, "The USB drive is not connected.\n\n"
                                                   f"Plug it in and wait a moment, or click Change... to pick a different folder.\n\n{b}")
                    return None
                try:
                    if os.path.samefile(a, b):
                        messagebox.showerror(APP_NAME, "Local and USB folders must be different.")
                        return None
                    ra, rb = str(a.resolve()), str(b.resolve())
                    if ra.startswith(rb + os.sep) or rb.startswith(ra + os.sep):
                        messagebox.showerror(APP_NAME, "One folder is inside the other; that cannot be synced.")
                        return None
                except OSError:
                    pass
            return a, b

        # ------------------------------------------------------------ config
        def pick_snapdir(self):
            d = filedialog.askdirectory(title="Where should snapshots be stored?", initialdir=self.snapdir_var.get() or None)
            if d:
                self.snapdir_var.set(os.path.normpath(d))
                self.save_settings(quiet=True)
                self._refresh_snapshots()

        def save_settings(self, quiet=False):
            usb = self.usb_var.get().strip()
            root = drive_root_of(usb) if usb else ""
            self.cfg.update({
                "local_folder": self.local_var.get().strip(),
                "usb_folder": usb,
                "usb_root": root,
                "usb_label": volume_label(root) if root and os.path.isdir(root) else self.cfg.get("usb_label", ""),
                "snapshot_dir": self.snapdir_var.get().strip() or str(DEFAULT_SNAPSHOT_DIR),
                "snapshot_source": self.snap_src.get() or "Local",
                "snapshot_before_sync": self.snap_before_var.get(),
                "auto_sync_on_connect": self.auto_sync_var.get(),
                "use_trash": self.trash_var.get(),
            })
            try:
                save_json(CONFIG_FILE, self.cfg)
                apply_skip_rules(self.cfg)
                if not quiet:
                    self.status_var.set("Settings saved.")
            except OSError as exc:
                self._append_log("error", f"Could not save settings: {exc}")

        # -------------------------------------------------------- drive watch
        def _check_drive(self):
            usb = self.usb_var.get().strip()
            present = bool(usb) and os.path.isdir(usb)
            if usb and not present and self.cfg.get("usb_label") and self.cfg.get("usb_root"):
                # The drive may have come back under a different letter: find it by label.
                for root, label in removable_drives():
                    if label and label == self.cfg["usb_label"] and root != self.cfg["usb_root"]:
                        rel = os.path.relpath(usb, self.cfg["usb_root"]) if usb.startswith(self.cfg["usb_root"]) else ""
                        new = os.path.normpath(os.path.join(root, rel)) if rel and rel != "." else root
                        if os.path.isdir(new):
                            self.usb_var.set(new)
                            self.cfg["usb_root"] = root
                            self._append_log("info", f"USB drive '{label}' found at {root}; path updated.")
                            self.save_settings(quiet=True)
                            present = True
                            break
            if present != self.usb_present:
                was = self.usb_present
                self.usb_present = present
                self.refresh_summary()
                if present and was is False and self.auto_sync_var.get() and not self.busy:
                    self._append_log("info", "USB drive connected; starting automatic sync.")
                    self.sync_now(confirm=False)
                elif present and was is not None and not self.busy and self.is_configured():
                    self.compare()
                elif not present and was:
                    self._set_status("unknown", "USB drive disconnected", "Plug the drive back in to sync.")
            elif present and self.is_configured():
                # Keep the free-space figures current while the drive is in.
                usage = disk_usage_of(usb)
                text = f"{human_size(usage[2])} free of {human_size(usage[0])}" if usage else ""
                if text != getattr(self, "last_usage_text", None):
                    self.refresh_summary()
            self.after(3000, self._check_drive)

        # -------------------------------------------------------- operations
        def compare(self):
            if self.busy:
                return
            pair = self._validate()
            if not pair:
                return
            self.save_settings(quiet=True)
            self._set_busy(True)
            self._set_status("working", "Comparing folders...", "Nothing is being copied yet.")
            self._post("scanning")
            threading.Thread(target=self._worker_sync, args=(pair, False, self._sync_options()), daemon=True).start()

        def sync_now(self, confirm=True):
            if self.busy:
                return
            pair = self._validate()
            if not pair:
                return
            self.save_settings(quiet=True)
            self._set_busy(True)
            self._set_status("working", "Syncing...", "Copying changes between the two folders.")
            self._post("scanning")
            threading.Thread(target=self._worker_sync, args=(pair, True, self._sync_options()), daemon=True).start()

        def _sync_options(self):
            """Snapshot of the settings a worker thread needs (Tk variables are main-thread only)."""
            return {
                "snapshot_before_sync": self.snap_before_var.get(),
                "use_trash": self.trash_var.get(),
                "snapshot_dir": Path(self.snapdir_var.get() or DEFAULT_SNAPSHOT_DIR),
            }

        def _worker_sync(self, pair, do_sync, opts):
            a, b = pair
            log = lambda m: self._post("log", m)
            err = lambda m: self._post("error", m)
            try:
                if do_sync and opts["snapshot_before_sync"]:
                    log("Creating snapshot before sync...")
                    p = create_snapshot(a, opts["snapshot_dir"], lambda i, n, w="": self._post("progress", i, n, w))
                    log(f"Snapshot saved: {p.name}")
                    self._post("snapshots_changed")
                    self._post("scanning", "Scanning both folders...")
                state = load_state(a, b)
                actions, a_scan, b_scan = plan_sync(a, b, state)
                self._post("plan", actions)
                if not actions and not state.get("files"):
                    # Nothing differs and we had no history: record the baseline.
                    save_state(a, b, build_state(a_scan, b_scan))
                if not do_sync:
                    if actions:
                        self._post("status", "pending", f"{len(actions)} change(s) needed",
                                   "Review the list below, then click Sync Now.")
                    else:
                        self._post("status", "synced", "Folders are in sync", "No differences found.")
                    log(f"Compared {len(a_scan[0])} local file(s) with {len(b_scan[0])} USB file(s): {len(actions)} change(s).")
                    return
                failures = 0
                if actions:
                    log(f"Applying {len(actions)} change(s)...")
                    failures = execute_actions(actions, a, b, opts["use_trash"], log, err,
                                               lambda i, n, w="": self._post("progress", i, n, w))
                a_scan = scan_tree(a)
                b_scan = scan_tree(b)
                save_state(a, b, build_state(a_scan, b_scan))
                remaining, _, _ = plan_sync(a, b, load_state(a, b))
                self._post("plan", remaining)
                when = datetime.now().strftime("%H:%M:%S")
                if failures:
                    self._post("status", "error", f"Sync finished with {failures} error(s)",
                               "See the Activity & errors tab for details.")
                elif remaining:
                    self._post("status", "pending", f"{len(remaining)} change(s) still pending",
                               "Files may have changed during the sync; click Sync Now again.")
                else:
                    self._post("status", "synced", "Folders are in sync", f"Last synced at {when}.")
                    self._post("toast", SYNCED_MESSAGE)
                log(f"Sync complete: {len(actions) - failures} change(s) applied, {failures} failed.")
            except Exception as exc:  # noqa: BLE001
                err(f"{exc}")
                write_error_log(traceback.format_exc())
                self._post("status", "error", "Sync failed", str(exc))
            finally:
                self._post("done")

        def snapshot_now(self):
            if self.busy:
                return
            src_name = self.snap_src.get() or "Local"
            pair = self._validate(need_usb=(src_name == "USB"))
            if not pair:
                return
            folder = pair[0] if src_name == "Local" else pair[1]
            self.save_settings(quiet=True)
            self._set_busy(True)
            self.status_var.set(f"Creating snapshot of {folder}...")
            self._post("scanning", f"Scanning {folder.name or folder}...")
            threading.Thread(target=self._worker_snapshot, args=(folder, self._sync_options()["snapshot_dir"]),
                             daemon=True).start()

        def _worker_snapshot(self, folder, snapshot_dir):
            try:
                p = create_snapshot(folder, snapshot_dir, lambda i, n, w="": self._post("progress", i, n, w))
                size = human_size(p.stat().st_size)
                self._post("log", f"Snapshot saved: {p.name} ({size})")
                self._post("snapshots_changed")
            except Exception as exc:  # noqa: BLE001
                self._post("error", f"Snapshot failed: {exc}")
                write_error_log(traceback.format_exc())
            finally:
                self._post("done")

        def empty_trash(self):
            a, b = self.roots()
            targets = [r / TRASH_DIR_NAME for r in (a, b) if (r / TRASH_DIR_NAME).is_dir()]
            if not targets:
                messagebox.showinfo(APP_NAME, "There is nothing in the sync trash.")
                return
            if not messagebox.askyesno(APP_NAME, "Permanently delete everything in the sync trash folders?\n\n" +
                                       "\n".join(str(t) for t in targets)):
                return
            for t in targets:
                try:
                    shutil.rmtree(t)
                    self._append_log("info", f"Emptied trash: {t}")
                except OSError as exc:
                    self._append_log("error", f"Could not empty {t}: {exc}")

        def forget_state(self):
            if messagebox.askyesno(APP_NAME, "Forget the sync history for this folder pair?\n\n"
                                   "The next sync will copy files in both directions and will not "
                                   "propagate any deletions."):
                a, b = self.roots()
                save_state(a, b, {"files": {}, "dirs": []})
                self._append_log("info", "Sync history cleared.")
                self._set_status("unknown", "Sync history cleared", "Click Compare to re-check.")

        # --------------------------------------------------------- snapshots
        def _refresh_snapshots(self):
            self.snap_tree.delete(*self.snap_tree.get_children())
            self.snapshots = list_snapshots(Path(self.snapdir_var.get() or DEFAULT_SNAPSHOT_DIR))
            for p, created, size in self.snapshots:
                self.snap_tree.insert("", "end", iid=str(p),
                                      values=(p.name, created.strftime("%Y-%m-%d %H:%M:%S"), human_size(size)))

        def _selected_snapshot(self):
            sel = self.snap_tree.selection()
            if not sel:
                messagebox.showinfo(APP_NAME, "Select a snapshot first.")
                return None
            return Path(sel[0])

        def browse_snapshot(self):
            p = self._selected_snapshot()
            if p:
                SnapshotBrowser(self, p)

        def restore_snapshot(self):
            p = self._selected_snapshot()
            if not p:
                return
            dest = filedialog.askdirectory(title="Restore snapshot into which folder?",
                                           initialdir=self.local_var.get() or None)
            if not dest:
                return
            if not messagebox.askyesno(APP_NAME, f"Restore every file from\n{p.name}\ninto\n{dest}\n\n"
                                       "Files with the same name will be overwritten. Continue?"):
                return
            try:
                with zipfile.ZipFile(p) as zf:
                    zf.extractall(dest)
                self._append_log("info", f"Restored {p.name} into {dest}")
                messagebox.showinfo(APP_NAME, "Snapshot restored.")
            except Exception as exc:  # noqa: BLE001
                self._append_log("error", f"Restore failed: {exc}")
                messagebox.showerror(APP_NAME, f"Restore failed:\n{exc}")

        def delete_snapshot(self):
            p = self._selected_snapshot()
            if not p:
                return
            if messagebox.askyesno(APP_NAME, f"Delete snapshot {p.name}?\nThis cannot be undone."):
                try:
                    p.unlink()
                    self._append_log("info", f"Deleted snapshot {p.name}")
                except OSError as exc:
                    self._append_log("error", f"Could not delete {p.name}: {exc}")
                self._refresh_snapshots()

        def find_versions(self):
            needle = simpledialog.askstring(APP_NAME, "File name (or part of it) to look for in all snapshots:",
                                            parent=self)
            if not needle:
                return
            self.status_var.set(f"Searching snapshots for '{needle}'...")
            snapdir = Path(self.snapdir_var.get() or DEFAULT_SNAPSHOT_DIR)
            threading.Thread(target=lambda: self._post("versions", needle, find_file_versions(snapdir, needle)),
                             daemon=True).start()

        def _show_versions(self, needle, results):
            self.status_var.set(f"{len(results)} version(s) of '{needle}' found.")
            VersionsWindow(self, needle, results)

        # ------------------------------------------------------------- misc
        def clear_log(self):
            if messagebox.askyesno(APP_NAME, "Clear the on-screen log and the errors.log file?"):
                self.log_entries.clear()
                self._apply_log_filter()
                try:
                    LOG_FILE.write_text("", encoding="utf-8")
                except OSError:
                    pass

        def show_toast(self, text, ms=12000):
            """A small card at the top of the window that goes away by itself (or when clicked)."""
            old = getattr(self, "toast", None)
            if old is not None and old.winfo_exists():
                old.destroy()
            soft, edge = "#fff4f7", "#f1b5c8"
            card = tk.Frame(self, bg=soft, highlightbackground=edge, highlightthickness=2, padx=16, pady=10, cursor="hand2")
            heart = tk.Canvas(card, width=40, height=40, bg=soft, highlightthickness=0)
            heart.pack(side="left", padx=(0, 12))
            draw_heart(heart, 20, 21, 34)
            tk.Label(card, text=text, font=F(13, "bold"), bg=soft, fg=INK, wraplength=520, justify="left").pack(side="left")
            card.place(relx=0.5, y=14, anchor="n")
            card.lift()
            for w in (card, *card.winfo_children()):
                w.bind("<Button-1>", lambda e: card.destroy())
            self.toast = card
            self.toast_text = text
            self.after(ms, lambda: card.winfo_exists() and card.destroy())

        def show_help(self):
            messagebox.showinfo("How syncing works", __doc__.split("How the sync works")[1].strip("-\n "))

        def _on_close(self):
            if self.busy and not messagebox.askyesno(APP_NAME, "A sync or snapshot is still running. Quit anyway?"):
                return
            if self.is_configured():
                self.save_settings(quiet=True)
            self.destroy()

    class SnapshotBrowser(tk.Toplevel):
        """Lists the files inside one snapshot; lets the user extract some or all."""

        def __init__(self, master, zip_path: Path):
            super().__init__(master)
            self.zip_path = zip_path
            self.title(f"{zip_path.name}")
            self.geometry("820x520")
            top = ttk.Frame(self)
            top.pack(fill="x", padx=8, pady=8)
            ttk.Label(top, text="Filter:").pack(side="left")
            self.filter_var = tk.StringVar()
            e = ttk.Entry(top, textvariable=self.filter_var)
            e.pack(side="left", fill="x", expand=True, padx=6)
            e.bind("<KeyRelease>", lambda ev: self._fill())
            body = ttk.Frame(self)
            body.pack(fill="both", expand=True, padx=8)
            cols = ("path", "size", "modified")
            self.tree = ttk.Treeview(body, columns=cols, show="headings", selectmode="extended")
            for c, w, txt in (("path", 480, "File"), ("size", 100, "Size"), ("modified", 160, "Modified")):
                self.tree.heading(c, text=txt)
                self.tree.column(c, width=w, stretch=(c == "path"), anchor="e" if c == "size" else "w")
            vs = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=vs.set)
            self.tree.pack(side="left", fill="both", expand=True)
            vs.pack(side="right", fill="y")
            btns = ttk.Frame(self)
            btns.pack(fill="x", padx=8, pady=8)
            ttk.Button(btns, text="Extract selected to...", command=lambda: self._extract(False)).pack(side="left", padx=3)
            ttk.Button(btns, text="Extract everything to...", command=lambda: self._extract(True)).pack(side="left", padx=3)
            ttk.Button(btns, text="Close", command=self.destroy).pack(side="right", padx=3)
            try:
                with zipfile.ZipFile(zip_path) as zf:
                    self.members = [(i.filename, i.file_size, datetime(*i.date_time))
                                    for i in zf.infolist() if not i.is_dir()]
            except (OSError, zipfile.BadZipFile) as exc:
                messagebox.showerror(APP_NAME, f"Cannot open snapshot:\n{exc}", parent=self)
                self.destroy()
                return
            self._fill()

        def _fill(self):
            needle = self.filter_var.get().lower()
            self.tree.delete(*self.tree.get_children())
            for idx, (name, size, mtime) in enumerate(self.members):
                if needle in name.lower():
                    self.tree.insert("", "end", iid=str(idx),
                                     values=(name, human_size(size), mtime.strftime("%Y-%m-%d %H:%M")))

        def _extract(self, everything):
            names = None if everything else [self.members[int(i)][0] for i in self.tree.selection()]
            if names is not None and not names:
                messagebox.showinfo(APP_NAME, "Select one or more files first.", parent=self)
                return
            dest = filedialog.askdirectory(title="Extract into which folder?", parent=self)
            if not dest:
                return
            try:
                with zipfile.ZipFile(self.zip_path) as zf:
                    zf.extractall(dest, members=names)
                messagebox.showinfo(APP_NAME, f"Extracted to {dest}", parent=self)
            except Exception as exc:  # noqa: BLE001
                self.master._append_log("error", f"Extract failed: {exc}")
                messagebox.showerror(APP_NAME, f"Extract failed:\n{exc}", parent=self)

    class VersionsWindow(tk.Toplevel):
        """Every copy of a file across all snapshots, newest first."""

        def __init__(self, master, needle, results):
            super().__init__(master)
            self.title(f"Previous versions matching '{needle}'")
            self.geometry("900x480")
            self.results = results
            body = ttk.Frame(self)
            body.pack(fill="both", expand=True, padx=8, pady=8)
            cols = ("snapshot", "path", "size", "modified")
            self.tree = ttk.Treeview(body, columns=cols, show="headings", selectmode="browse")
            for c, w, txt in (("snapshot", 240, "Snapshot"), ("path", 340, "File"),
                              ("size", 90, "Size"), ("modified", 150, "File modified")):
                self.tree.heading(c, text=txt)
                self.tree.column(c, width=w, stretch=(c == "path"), anchor="e" if c == "size" else "w")
            vs = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=vs.set)
            self.tree.pack(side="left", fill="both", expand=True)
            vs.pack(side="right", fill="y")
            for idx, (zp, created, name, size, mtime) in enumerate(results):
                self.tree.insert("", "end", iid=str(idx),
                                 values=(zp.name, name, human_size(size), mtime.strftime("%Y-%m-%d %H:%M")))
            btns = ttk.Frame(self)
            btns.pack(fill="x", padx=8, pady=(0, 8))
            ttk.Button(btns, text="Save this version as...", command=self._save).pack(side="left", padx=3)
            ttk.Button(btns, text="Close", command=self.destroy).pack(side="right", padx=3)
            if not results:
                ttk.Label(btns, text="No matching files in any snapshot.", foreground=RED).pack(side="left", padx=12)

        def _save(self):
            sel = self.tree.selection()
            if not sel:
                messagebox.showinfo(APP_NAME, "Select a version first.", parent=self)
                return
            zp, created, name, size, mtime = self.results[int(sel[0])]
            base = Path(name).name
            suggested = f"{Path(base).stem}_{created:%Y%m%d_%H%M%S}{Path(base).suffix}"
            dest = filedialog.asksaveasfilename(title="Save this version as", initialfile=suggested, parent=self)
            if not dest:
                return
            try:
                with zipfile.ZipFile(zp) as zf, zf.open(name) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out)
                messagebox.showinfo(APP_NAME, f"Saved to {dest}", parent=self)
            except Exception as exc:  # noqa: BLE001
                self.master._append_log("error", f"Could not save version: {exc}")
                messagebox.showerror(APP_NAME, f"Could not save:\n{exc}", parent=self)

    app = LunaSyncApp()
    app.mainloop()


def open_in_explorer(path: Path):
    try:
        path = Path(path)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.suffix:
                path.touch()
            else:
                path.mkdir(exist_ok=True)
        if IS_WINDOWS:
            os.startfile(str(path))  # noqa: S606
        elif IS_MAC:
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except OSError:
        pass


def main():
    try:
        import tkinter  # noqa: F401
    except ImportError:
        msg = ("LunaSync needs the Tk GUI toolkit, which is part of the standard Python\n"
               "installer from python.org. Re-run the installer and tick 'tcl/tk and IDLE'.")
        if IS_WINDOWS:
            ctypes.windll.user32.MessageBoxW(None, msg, APP_NAME, 0x10)
        else:
            print(msg, file=sys.stderr)
        sys.exit(1)
    try:
        run_gui()
    except Exception:  # noqa: BLE001
        write_error_log(traceback.format_exc())
        if IS_WINDOWS:
            ctypes.windll.user32.MessageBoxW(None, f"LunaSync crashed. Details were written to:\n{LOG_FILE}", APP_NAME, 0x10)
        raise


if __name__ == "__main__":
    main()
