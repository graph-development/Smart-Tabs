# SPDX-FileCopyrightText: 2026 Graph Dev
# SPDX-License-Identifier: GPL-3.0-or-later
"""Open a double-clicked .blend file in the Blender that is already running.

Windows and Linux start a new Blender for every double-clicked file. That new Blender leaves a
note for the running one, waits until the note is taken, and closes before it has loaded
anything. If nobody takes the note (a render is running, for example), it opens the file itself.
macOS sends the file to the running Blender on its own.
"""

import json
import os
import shutil
import sys
import time
import uuid

import bpy

from . import kept

ACTIVE = sys.platform != "darwin"
WAIT = 4.0              # seconds the running Blender has to answer
LOOK_EVERY = 0.4
NOTE = ".open"


def project_from_command_line(argv=None):
    """The .blend file, if Blender was started with one file and nothing else."""
    argv = sys.argv if argv is None else argv
    if len(argv) != 2 or not argv[1].lower().endswith(".blend"):
        return ""
    path = os.path.abspath(argv[1])
    return path if os.path.isfile(path) else ""


def running_blenders():
    """Ids of the other open Blenders that use these settings, the one started last first."""
    folder = kept.lock_dir()
    found = []
    for name in os.listdir(folder):
        owner, ext = os.path.splitext(name)
        if ext != ".lock":
            continue
        try:
            started = os.path.getmtime(os.path.join(folder, name))
        except OSError:
            continue
        if kept.used_elsewhere({"i": owner}):
            found.append((started, owner))
    return [owner for _started, owner in sorted(found, reverse=True)]


def send(path, owner, wait=WAIT):
    """Ask a running Blender to open the file. True once it has taken the note."""
    note = os.path.join(kept.lock_dir(), f"{owner}.{uuid.uuid4().hex[:8]}{NOTE}")
    with open(note + ".part", "w", encoding="utf-8") as f:
        json.dump({"file": path}, f)
    os.replace(note + ".part", note)
    end = time.monotonic() + wait
    while time.monotonic() < end:
        if not os.path.exists(note):
            return True
        time.sleep(0.05)
    # Take the note back. If it is gone after all, the other Blender has it.
    for _ in range(20):
        try:
            os.remove(note)
            return False
        except FileNotFoundError:
            return True
        except OSError:
            time.sleep(0.05)
    return False


def take():
    """The next file another Blender asks this one to open, or an empty text."""
    folder = kept.lock_dir()
    for name in sorted(os.listdir(folder)):
        if not (name.startswith(kept.INSTANCE + ".") and name.endswith(NOTE)):
            continue
        note = os.path.join(folder, name)
        mine = note + ".taken"
        try:
            os.replace(note, mine)      # from here on the other Blender knows it can close
            with open(mine, encoding="utf-8") as f:
                path = json.load(f)["file"]
        except (OSError, ValueError, KeyError):
            path = ""
        try:
            os.remove(mine)
        except OSError:
            pass
        if path:
            return path
    return ""


def show_window_of(owner):
    """Bring the running Blender to the front. Windows allows this only to the program just started."""
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        with open(os.path.join(kept.lock_dir(), owner + ".pid"), encoding="utf-8") as f:
            wanted = int(f.read())
        user32 = ctypes.WinDLL("user32")
        callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [callback, wintypes.LPARAM]
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        for name in ("IsWindowVisible", "IsIconic", "SetForegroundWindow", "GetWindowTextLengthW"):
            getattr(user32, name).argtypes = [wintypes.HWND]
        windows = []

        def _look(hwnd, _):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == wanted and user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd):
                windows.append(hwnd)
            return True
        user32.EnumWindows(callback(_look), 0)
        if windows:
            if user32.IsIconic(windows[0]):
                user32.ShowWindow(windows[0], 9)        # SW_RESTORE
            user32.SetForegroundWindow(windows[0])
    except Exception as exc:
        print(f"[Smart Tabs] could not bring Blender to the front: {exc}")


def hand_over():
    """Give the double-clicked file to a running Blender. True if this Blender is not needed."""
    if not ACTIVE or bpy.app.background:
        return False
    path = project_from_command_line()
    if not path:
        return False
    try:
        owners = running_blenders()
        if owners and send(path, owners[0]):
            show_window_of(owners[0])
            return True
    except Exception as exc:
        print(f"[Smart Tabs] could not reach the running Blender: {exc}")
    return False


def leave():
    """Close this Blender during its start: no file is loaded yet, so there is nothing to lose."""
    temp = os.path.normpath(bpy.app.tempdir or "")
    if os.path.basename(temp).startswith("blender_"):
        shutil.rmtree(temp, ignore_errors=True)
    sys.stdout.flush()
    os._exit(0)
