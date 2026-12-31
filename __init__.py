# SPDX-FileCopyrightText: 2026 Graph Dev
# SPDX-License-Identifier: GPL-3.0-or-later

import os
import json
import uuid
import shutil
import subprocess
import sys
import time
import bpy
from mathutils import Matrix, Vector, Quaternion
from bpy.props import (
    StringProperty,
    BoolProperty,
    IntProperty,
    FloatProperty,
    FloatVectorProperty,
    EnumProperty,
    CollectionProperty,
)
from bpy.app.handlers import persistent

from . import arrange, batch, cleanup, handover, kept, node_preview, origin, title_buttons, versions
from . import gt_updates  # github build only

ADDON_NAME = "Smart Tabs"
ADDON_VERSION = "1.4.0"
ADDON_AUTHOR = "Graph Dev"
ADDON_GUIDE_URL = "https://github.com/graph-development/Smart-Tabs/blob/main/docs/Smart%20Tabs%20User%20Guide.pdf"
ADDON_SUPPORT_URL = "https://github.com/graph-development/Smart-Tabs/issues"

# Global caches to prevent Blender C-RNA garbage collection glitches on dynamic EnumProperties
_SESSION_ENUM_CACHE = []
_SEARCH_ENUM_CACHE = []

# True while the add-on itself writes a kept copy, so save_post can tell those internal
# writes apart from a user's save.
_INTERNAL_SAVE_DEPTH = 0
# The tab the add-on is opening right now. None while the user opens files.
_OPENING_UID = None
# The Load UI choice of the last file opened by the add-on, None after a file opened by the user.
_LAST_LOAD_UI = None
# The window holds unsaved work although Blender does not mark the file as changed: after
# recovering a file, and in Blender 4.2 after saving a copy.
_UNSAVED_WINDOW = False
_DIRTY_BEFORE_SAVE = False
# False until the tabs were matched with the file Blender started with.
_STARTED = False
_LOADED_AT_START = False
# True if Blender itself is starting, and not the add-on being updated or switched on.
_AT_LAUNCH = False
_KEPT_AT_QUIT = False
# Unsaved work from earlier that is not open in a tab: dicts with path, name, project and time.
_UNSAVED_PROJECTS = []
# Images that were packed for the last kept copy, in case the switch does not happen.
_PACKED_IMAGES = []


def internal_save_as_copy(filepath, **options):
    """Write a copy of the current file without it counting as a user save."""
    global _INTERNAL_SAVE_DEPTH, _UNSAVED_WINDOW
    was_dirty = bpy.data.is_dirty
    _INTERNAL_SAVE_DEPTH += 1
    try:
        return bpy.ops.wm.save_as_mainfile(filepath=filepath, copy=True, **options)
    finally:
        _INTERNAL_SAVE_DEPTH -= 1
        if was_dirty:
            _UNSAVED_WINDOW = True      # Blender 4.2 soon forgets the changes, see below


def stay_marked_as_changed():
    """After a copy was saved: Blender 4.2 takes it for the project and forgets unsaved changes.

    It does so a moment later, so its own mark (for the question when quitting) is set again then.
    """
    global _UNSAVED_WINDOW
    _UNSAVED_WINDOW = True

    def _mark():
        if _UNSAVED_WINDOW and not bpy.data.is_dirty:
            bpy.ops.ed.undo_push(message="Save Copy")
    if not bpy.app.background:
        call_deferred(_mark, delay=0.1)


def window_has_changes():
    """True if the window holds work that is not in the file it shows."""
    return bool(bpy.data.is_dirty or _UNSAVED_WINDOW or kept.painted_images())


def get_any_window():
    """Return a usable window for deferred operator calls (timers have no window)."""
    win = getattr(bpy.context, "window", None)
    if win:
        return win
    wm = getattr(bpy.context, "window_manager", None)
    if wm and wm.windows:
        return wm.windows[0]
    return None


def call_deferred(func, delay=0.01):
    """Run func on a timer, with a window in context, after the current operator finishes."""
    def _run():
        win = get_any_window()
        try:
            if win:
                with bpy.context.temp_override(window=win, screen=win.screen):
                    func()
            else:
                func()
        except Exception as exc:
            print(f"[{ADDON_NAME}] deferred call failed: {exc}")
        return None
    bpy.app.timers.register(_run, first_interval=delay)


def notify(message, icon='INFO'):
    """Show a message once the current file load has finished.

    Errors open a small popup. Other messages go to the status bar for a few seconds, because a
    popup under the mouse would swallow the next key press.
    """
    def _show():
        if icon == 'ERROR':
            bpy.context.window_manager.popup_menu(
                lambda menu, _context: menu.layout.label(text=message), title=ADDON_NAME, icon=icon)
            return
        for window in bpy.context.window_manager.windows:
            window.workspace.status_text_set(f"{ADDON_NAME}: {message}")
        call_deferred(_clear, delay=8.0)

    def _clear():
        for window in bpy.context.window_manager.windows:
            window.workspace.status_text_set(None)
    if not bpy.app.background:
        call_deferred(_show, delay=0.2)


def close_tab_by_uid_deferred(uid):
    """Close the tab with this uid once the current save or load has finished."""
    def _close():
        prefs = get_addon_prefs(bpy.context)
        idx = find_tab_index_by_uid(prefs, uid)
        if idx != -1:
            bpy.ops.smart_tabs.close_blend_tab('EXEC_DEFAULT', index=idx)
    call_deferred(_close)


def get_addon_prefs(context=None):
    """Retrieve Extension preferences safely across 4.2+ package namespaces."""
    if context is None:
        context = bpy.context
    if not context or not getattr(context, "preferences", None):
        return None
    addon_key = __package__ if __package__ else __name__
    addon = context.preferences.addons.get(addon_key)
    return addon.preferences if addon else None


def mark_prefs_dirty(context=None):
    """Ensure Blender's Auto-Save Preferences persists tab bar state across restarts."""
    if context is None:
        context = bpy.context
    if context and getattr(context, "preferences", None):
        context.preferences.is_dirty = True


def tag_redraw_all_tab_bars(context=None):
    """Force immediate UI redraw of all Topbar and 3D Viewport headers."""
    if context is None:
        context = bpy.context
    wm = getattr(context, "window_manager", None)
    if not wm:
        return
    for win in wm.windows:
        if win.screen:
            for area in win.screen.areas:
                if area.type in {'TOPBAR', 'VIEW_3D'}:
                    area.tag_redraw()


DATA_SUBPATH = "graph_team/smart_tabs"
MIGRATION_MARKER = ".smart_tabs_migrated"
_CONFIG_DIR_CACHE = None
# Data folders used by earlier versions (or a previous custom folder). Their files were copied
# into the current folder; tabs that still point at them keep working.
_LEGACY_DIRS = []


def _legacy_extension_dirs():
    """Per-install folders used before 1.2.0: extensions/.user/<repo>/smart_tabs, this repo first."""
    dirs = []
    current = None
    try:
        current = bpy.utils.extension_path_user(__package__, create=False)
    except Exception:
        current = None
    if current:
        dirs.append(current)
        base = os.path.dirname(os.path.dirname(current))          # .../extensions/.user
        try:
            for repo in sorted(os.listdir(base)):
                d = os.path.join(base, repo, "smart_tabs")
                if os.path.isdir(d) and os.path.normcase(os.path.normpath(d)) != os.path.normcase(os.path.normpath(current)):
                    dirs.append(d)
        except Exception:
            pass
    return dirs


def _copy_missing(src, dst, skip=()):
    """Copy every file from src into dst, never overwriting a file that already exists."""
    copied = 0
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d not in skip and d != "open"]
        out = os.path.normpath(os.path.join(dst, os.path.relpath(root, src)))
        for name in files:
            if name.startswith("._") or name == MIGRATION_MARKER:
                continue
            target = os.path.join(out, name)
            if os.path.exists(target):
                continue
            try:
                os.makedirs(out, exist_ok=True)
                shutil.copy2(os.path.join(root, name), target)
                copied += 1
            except Exception as exc:
                print(f"[{ADDON_NAME}] could not copy {name}: {exc}")
    return copied


def _same_dir(a, b):
    return os.path.normcase(os.path.normpath(os.path.abspath(a))) == os.path.normcase(os.path.normpath(os.path.abspath(b)))


def _migrate_into(target, sources, skip=()):
    """One-time copy of older data into target; a marker file stops it from running again."""
    marker = os.path.join(target, MIGRATION_MARKER)
    if os.path.exists(marker):
        return
    total = 0
    for src in sources:
        if src and os.path.isdir(src) and not _same_dir(src, target):
            total += _copy_missing(src, target, skip)
    try:
        with open(marker, "w", encoding="utf-8") as f:
            json.dump({"version": ADDON_VERSION, "copied_files": total, "from": [d for d in sources if d]}, f, indent=2)
    except Exception as exc:
        print(f"[{ADDON_NAME}] could not write migration marker: {exc}")


def default_data_dir():
    """Blender's config folder: kept when the add-on is reinstalled and copied to new Blender versions."""
    return bpy.utils.user_resource('CONFIG', path=DATA_SUBPATH, create=True)


def get_config_dir():
    """Folder for sessions, closed-tab history, the clipboard and unsaved tab buffers.

    The custom "Data Folder" preference if set, otherwise Blender's config folder. Data from
    the per-install folder used before 1.2.0 is copied over once. The result is cached.
    """
    global _CONFIG_DIR_CACHE
    if _CONFIG_DIR_CACHE and os.path.isdir(_CONFIG_DIR_CACHE):
        return _CONFIG_DIR_CACHE
    default = default_data_dir()
    legacy = _legacy_extension_dirs()
    for d in legacy:
        if d not in _LEGACY_DIRS:
            _LEGACY_DIRS.append(d)
    _migrate_into(default, legacy)
    path = default
    prefs = get_addon_prefs()
    custom = bpy.path.abspath(prefs.data_folder).strip() if (prefs and prefs.data_folder) else ""
    if custom:
        try:
            os.makedirs(custom, exist_ok=True)
            _migrate_into(custom, [default] + legacy, skip=("unsaved_buffers",))
            if default not in _LEGACY_DIRS:
                _LEGACY_DIRS.append(default)
            path = custom
        except Exception as exc:
            print(f"[{ADDON_NAME}] data folder '{custom}' is not usable, using the default: {exc}")
    if prefs is not None:
        _CONFIG_DIR_CACHE = path
    return path


def remap_legacy_buffer_paths(prefs, move=False):
    """Point tabs at their kept copies in the current data folder.

    The paths change when the settings are copied to a new Blender version, or with the Data
    Folder. A copy that is still only in the old place is brought along.
    """
    if not prefs:
        return 0
    new_dir = get_unsaved_dir()
    changed = 0
    for item in prefs.open_files:
        tp = item.temp_filepath
        if not tp or _same_dir(os.path.dirname(tp), new_dir) or not is_temp_buffer_path(tp):
            continue
        candidate = os.path.join(new_dir, os.path.basename(tp))
        try:
            if os.path.exists(tp):
                if not os.path.exists(candidate) or os.path.getmtime(tp) > os.path.getmtime(candidate):
                    part = candidate + ".part"
                    shutil.copy2(tp, part)
                    os.replace(part, candidate)
                if move:
                    kept.delete(tp)
            elif not os.path.exists(candidate):
                continue
        except OSError as exc:
            print(f"[{ADDON_NAME}] could not bring along the kept copy of '{item.display_name}': {exc}")
            continue
        item.temp_filepath = candidate
        changed += 1
    return changed


def _on_data_folder_changed(self, context):
    """Move to the new data folder: copy what is missing from the old one and re-point open tabs."""
    global _CONFIG_DIR_CACHE
    old = _CONFIG_DIR_CACHE
    _CONFIG_DIR_CACHE = None
    new = get_config_dir()
    if old and os.path.isdir(old) and not _same_dir(old, new):
        _copy_missing(old, new, skip=("unsaved_buffers",))
        if old not in _LEGACY_DIRS:
            _LEGACY_DIRS.append(old)
    remap_legacy_buffer_paths(self, move=True)
    refresh_unsaved_projects(self)


def get_unsaved_dir():
    """Directory used to cache unsaved or duplicated project tabs while switching."""
    path = os.path.join(get_config_dir(), "unsaved_buffers")
    os.makedirs(path, exist_ok=True)
    return path


def get_clipboard_filepath():
    return os.path.join(get_config_dir(), "tab_clipboard.blend")


def get_clipboard_meta_filepath():
    return os.path.join(get_config_dir(), "tab_clipboard_meta.json")


def get_sessions_filepath():
    return os.path.join(get_config_dir(), "tab_sessions.json")


def is_temp_buffer_path(filepath):
    """Check whether a filepath points to an internal unsaved tab cache."""
    if not filepath:
        return False
    norm_fp = os.path.normcase(os.path.normpath(filepath))
    # Also the folder of another Blender version, after its settings were copied to this one.
    if os.path.normcase(os.path.normpath(f"/{DATA_SUBPATH}/unsaved_buffers")) + os.sep in norm_fp:
        return True
    for base in [get_config_dir()] + _LEGACY_DIRS:
        norm_dir = os.path.normcase(os.path.normpath(os.path.join(base, "unsaved_buffers")))
        if norm_fp.startswith(norm_dir + os.sep):
            return True
    return False


def generate_next_untitled_name(prefs, exclude_item=None):
    """Generate the next available 'Untitled 1', 'Untitled 2', etc. tab label."""
    existing = {
        item.display_name
        for item in prefs.open_files
        if item != exclude_item and item.display_name
    }
    idx = 1
    while f"Untitled {idx}" in existing:
        idx += 1
    return f"Untitled {idx}"


def generate_duplicate_tab_name(prefs, base_name):
    """Generate a unique '(Copy)' display name for a duplicated project tab."""
    existing = {item.display_name for item in prefs.open_files if item.display_name}
    stem = base_name[:-6] if base_name.lower().endswith(".blend") else base_name
    candidate = f"{stem} (Copy)"
    if candidate not in existing:
        return candidate
    idx = 2
    while f"{stem} (Copy {idx})" in existing:
        idx += 1
    return f"{stem} (Copy {idx})"


def get_active_tab_item(prefs):
    """Read-only lookup of the currently active TAB_PG_file_item (safe inside UI draw callbacks)."""
    if not prefs or len(prefs.open_files) == 0:
        return None, -1

    # 1. Match by active_tab_uid first (handles multiple Untitled & Duplicate tabs accurately)
    if prefs.active_tab_uid:
        for idx, item in enumerate(prefs.open_files):
            if item.uid == prefs.active_tab_uid:
                return item, idx

    # 2. Read-only fallback: match by disk filepath. Never guess another tab: saving would then
    # write this window's content into the wrong project.
    current_fp = bpy.data.filepath
    if current_fp and not is_temp_buffer_path(current_fp):
        norm_cur = os.path.normpath(current_fp)
        for idx, item in enumerate(prefs.open_files):
            if item.filepath and os.path.normpath(item.filepath) == norm_cur:
                return item, idx

    return None, -1


def find_tab_index_by_uid(prefs, uid):
    """Return the index of a tab matching uid, or -1 if not found."""
    if not prefs or not uid:
        return -1
    for idx, item in enumerate(prefs.open_files):
        if item.uid == uid:
            return idx
    return -1


def has_unsaved_work(item, is_active):
    """Like is_tab_item_dirty, and also finds unsaved paint. Too slow for drawing the tab bar."""
    return bool(item.is_virtual_dirty or (is_active and window_has_changes()))


def is_tab_item_dirty(item, is_active):
    """Return True if the tab has unsaved modifications (displays trailing '*')."""
    if is_active:
        return bool(bpy.data.is_dirty or _UNSAVED_WINDOW or item.is_virtual_dirty)
    return bool(item.is_virtual_dirty)


# -------------------------------------------------------------------
# 3D Viewport State Snapshot & Restore Helpers
# -------------------------------------------------------------------

def find_primary_view3d(window=None):
    """Find the largest active 3D Viewport SpaceView3D and RegionView3D safely."""
    if window is None:
        window = getattr(bpy.context, "window", None)
    if window is None:
        wm = getattr(bpy.context, "window_manager", None)
        if wm and wm.windows:
            window = wm.windows[0]

    if not window or not window.screen:
        return None, None, None

    best_area = None
    best_size = -1
    for area in window.screen.areas:
        if area.type == 'VIEW_3D':
            size = area.width * area.height
            if size > best_size:
                best_size = size
                best_area = area

    if best_area:
        space = best_area.spaces.active
        if space and space.type == 'VIEW_3D' and space.region_3d:
            return best_area, space, space.region_3d
    return None, None, None


def save_current_viewport_to_tab(context=None):
    """Store the current 3D Viewport perspective, transform, and shading in the active tab."""
    prefs = get_addon_prefs(context)
    if not prefs or not prefs.remember_viewport_state:
        return

    target_item, _ = get_active_tab_item(prefs)
    if not target_item:
        return

    win = getattr(context, "window", None) if context else None
    _area, space, r3d = find_primary_view3d(win)
    if not space or not r3d:
        return

    target_item.has_view_state = True
    target_item.view_location = tuple(r3d.view_location)
    target_item.view_rotation = tuple(r3d.view_rotation)
    target_item.view_distance = float(r3d.view_distance)
    target_item.view_perspective = r3d.view_perspective
    target_item.shading_type = space.shading.type
    mark_prefs_dirty(context)


def copy_viewport_state(src_item, dst_item):
    """Copy stored 3D Viewport state from one tab item to another."""
    dst_item.has_view_state = src_item.has_view_state
    dst_item.view_location = tuple(src_item.view_location)
    dst_item.view_rotation = tuple(src_item.view_rotation)
    dst_item.view_distance = float(src_item.view_distance)
    dst_item.view_perspective = src_item.view_perspective
    dst_item.shading_type = src_item.shading_type


def restore_viewport_from_active_tab():
    """Timer callback to apply the saved 3D Viewport camera and shading after tab switch."""
    prefs = get_addon_prefs(bpy.context)
    if not prefs or not prefs.remember_viewport_state:
        return None

    item, _ = get_active_tab_item(prefs)
    if item and item.has_view_state:
        area, space, r3d = find_primary_view3d(None)
        if space and r3d:
            r3d.view_location = Vector(item.view_location)
            r3d.view_rotation = Quaternion(item.view_rotation)
            r3d.view_distance = item.view_distance
            if item.view_perspective in {'PERSP', 'ORTHO', 'CAMERA'}:
                r3d.view_perspective = item.view_perspective
            if item.shading_type in {'WIREFRAME', 'SOLID', 'MATERIAL', 'RENDERED'}:
                try:
                    space.shading.type = item.shading_type
                except Exception:
                    pass
            if area:
                area.tag_redraw()
    return None


def get_safe_target_collection(context):
    """Return an active collection guaranteed to be visible/included in the current View Layer."""
    vl = context.view_layer
    active_lc = vl.active_layer_collection if vl else None
    if active_lc and not active_lc.exclude and not active_lc.hide_viewport:
        return active_lc.collection
    return context.scene.collection


def is_same_path(a, b):
    return bool(a and b) and os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def has_kept_copy(item):
    return bool(item.temp_filepath and os.path.exists(item.temp_filepath))


def is_kept_folder_missing(item):
    """True if the drive or folder with this tab's kept copy can't be found right now."""
    return bool(item.temp_filepath and not os.path.isdir(os.path.dirname(item.temp_filepath)))


def add_tab(prefs, filepath="", display_name="", after=None):
    """Add a tab and return its uid. Adding can move the other tabs, so never keep items across it."""
    item = prefs.open_files.add()
    item.uid = uid = uuid.uuid4().hex[:8]
    item.filepath = filepath
    item.has_custom_label = False
    item.display_name = display_name or (
        os.path.basename(filepath) if filepath else generate_next_untitled_name(prefs, exclude_item=item))
    if after is not None:
        last = len(prefs.open_files) - 1
        prefs.open_files.move(last, min(after + 1, last))
    mark_prefs_dirty()
    return uid


def tab_by_uid(prefs, uid):
    idx = find_tab_index_by_uid(prefs, uid)
    return prefs.open_files[idx] if idx != -1 else None


def save_active_tab_to_disk(prefs):
    """Write the active saved tab to its real .blend file (a normal user-level save)."""
    item, _ = get_active_tab_item(prefs)
    if not item or not item.filepath:
        return False
    if not bpy.data.filepath or is_temp_buffer_path(bpy.data.filepath):
        bpy.ops.wm.save_as_mainfile(filepath=item.filepath, relative_remap=True)
    else:
        bpy.ops.wm.save_mainfile()
    return True


def remove_tab_temp_buffer(item):
    """Delete a tab's kept copy, unless another running Blender uses it."""
    path = item.temp_filepath if item else ""
    if path and is_temp_buffer_path(path) and not kept.used_elsewhere(kept.describe(path)):
        kept.delete(path)


def clear_kept_copy(item):
    """The tab's changes are saved or discarded: drop the kept copy and the unsaved mark."""
    remove_tab_temp_buffer(item)
    item.temp_filepath = ""
    item.is_virtual_dirty = False


def keep_window_in_tab(item, project, untouched=False):
    """Write the window's content as this tab's kept copy. Raises an error if that fails."""
    global _PACKED_IMAGES
    path, _PACKED_IMAGES = kept.write(internal_save_as_copy, get_unsaved_dir(), item.uid, project, item.display_name,
                                       untouched)
    if item.temp_filepath:
        remove_tab_temp_buffer(item)
    item.temp_filepath = path


def stash_active_tab(prefs):
    """Protect the active tab's edits before another file is loaded into the window.

    Untitled tabs and saved projects with edits are written to a hidden kept copy and keep
    their unsaved mark; the real .blend file is not touched. With auto_save_on_switch, saved
    projects are saved to their real file instead. Raises an error if the work can't be kept,
    so the caller must stop.
    """
    changed = window_has_changes()
    item, _ = get_active_tab_item(prefs)
    if not item:
        if not changed:
            return
        path = bpy.data.filepath
        prefs.active_tab_uid = add_tab(prefs, "" if is_temp_buffer_path(path) else path)
        item, _ = get_active_tab_item(prefs)

    if item.filepath:
        if not changed and not item.is_virtual_dirty:
            return
        if prefs.auto_save_on_switch:
            kept.save_painted_images()
            save_active_tab_to_disk(prefs)
            return
    if not changed and has_kept_copy(item):
        return
    if not item.uid:
        item.uid = prefs.active_tab_uid = uuid.uuid4().hex[:8]
    keep_window_in_tab(item, item.filepath, untouched=not (changed or item.filepath or item.is_virtual_dirty))
    if changed or item.filepath:
        item.is_virtual_dirty = True
    mark_prefs_dirty()


def is_rendering(operator):
    """Opening another project would stop a running render or bake: say so and stay here."""
    if not any(bpy.app.is_job_running(job) for job in ('RENDER', 'OBJECT_BAKE')):
        return False
    operator.report({'WARNING'}, "Blender is rendering. Open another tab when it has finished, or stop the render first.")
    return True


def switch_failed():
    """The window still shows the old tab: undo what was done to it for the switch."""
    global _PACKED_IMAGES
    kept.unpack_painted_images(_PACKED_IMAGES)
    _PACKED_IMAGES = []


def has_buffered_changes(item):
    return bool(item.filepath and item.is_virtual_dirty and has_kept_copy(item))


def write_tab_buffer_to_file(item):
    """Save a background tab's kept changes into its .blend file without opening it.

    The kept copy is deleted only after the project was written. Raises an error otherwise.
    """
    kept.publish(item.temp_filepath, item.filepath, copy_blend_with_remap)
    clear_kept_copy(item)


MAX_CLOSED_TABS = 10


def get_closed_tabs_path():
    return os.path.join(get_config_dir(), "closed_tabs.json")


def load_closed_tabs():
    path = get_closed_tabs_path()
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_closed_tabs(entries):
    try:
        with open(get_closed_tabs_path(), "w", encoding="utf-8") as f:
            json.dump(entries[-MAX_CLOSED_TABS:], f, indent=2)
    except Exception as exc:
        print(f"[{ADDON_NAME}] could not store closed tabs: {exc}")


def remember_closed_tab(item):
    """Note a saved project's tab so Reopen Closed Tab can bring it back."""
    if not item or not item.filepath:
        return
    norm = os.path.normcase(os.path.normpath(item.filepath))
    entries = [e for e in load_closed_tabs()
               if os.path.normcase(os.path.normpath(e.get("filepath", ""))) != norm]
    entries.append({
        "filepath": item.filepath,
        "display_name": item.display_name,
        "has_custom_label": bool(item.has_custom_label),
        "is_pinned": bool(item.is_pinned),
    })
    save_closed_tabs(entries)


def open_tab_item_in_window(prefs, target_item):
    """Load a tab (its kept copy, its .blend file or an empty Untitled project) into the window.

    The tab becomes the active one only after its file has loaded. If that fails, an error is
    raised and the window and the active tab stay as they were.
    """
    global _OPENING_UID
    uid, filepath, copy = target_item.uid, target_item.filepath, target_item.temp_filepath
    load_ui = not prefs.keep_current_ui

    if not (has_buffered_changes(target_item) if filepath else has_kept_copy(target_item)):
        if copy and (target_item.is_virtual_dirty or not filepath):
            if is_kept_folder_missing(target_item):
                raise RuntimeError(f"its unsaved changes are in a folder that can't be found: {os.path.dirname(copy)}")
            if not filepath:
                raise RuntimeError("its unsaved work can't be found. It was closed or saved in another Blender")
            notify(f"The unsaved changes of '{target_item.display_name}' are gone. This is the saved file.", 'ERROR')
        copy = ""
    if copy and not kept.is_complete(copy):
        raise RuntimeError(f"its kept copy is damaged: {copy}")
    if not copy and filepath and not os.path.exists(filepath):
        raise RuntimeError(f"file not found: {filepath}")

    _OPENING_UID = uid
    try:
        if copy:
            _open_kept_copy(uid, copy, filepath, load_ui)
        elif filepath:
            bpy.ops.wm.open_mainfile(filepath=filepath, load_ui=load_ui, **kept.script_options(filepath))
        else:
            _open_untitled("", load_ui)
    finally:
        _OPENING_UID = None

    prefs = get_addon_prefs()
    prefs.active_tab_uid = uid
    item = tab_by_uid(prefs, uid)
    if item and not copy and item.filepath and (item.temp_filepath or item.is_virtual_dirty):
        item.temp_filepath = ""
        item.is_virtual_dirty = False
    mark_prefs_dirty()


def open_saved_file(prefs, item):
    """Show the tab's .blend file itself, even if the tab has kept changes."""
    global _OPENING_UID
    _OPENING_UID = item.uid
    try:
        bpy.ops.wm.open_mainfile(filepath=item.filepath, load_ui=not prefs.keep_current_ui,
                                 **kept.script_options(item.filepath))
    finally:
        _OPENING_UID = None


def _open_untitled(path, load_ui):
    """Open a file as a new project without a name (the start-up file if path is empty)."""
    try:
        if path:
            bpy.ops.wm.read_homefile(filepath=path, load_ui=load_ui)
        else:
            bpy.ops.wm.read_homefile(use_empty=False, load_ui=load_ui)
    except RuntimeError:
        # Blender has already replaced the window's content with its default scene.
        prefs = get_addon_prefs()
        prefs.active_tab_uid = add_tab(prefs)
        raise


def _open_kept_copy(uid, copy, filepath, load_ui):
    global _LAST_LOAD_UI
    info = kept.describe(copy)
    if info is None:
        info = _convert_old_copy(uid, copy, filepath, load_ui)
        copy = tab_by_uid(get_addon_prefs(), uid).temp_filepath
    project = filepath or info["project"]
    if project:
        kept.open_as_project(copy, project, load_ui, set_load_ui=_LAST_LOAD_UI is not load_ui)
        if not filepath:
            _detach_window(uid, load_ui)
    else:
        _open_untitled(copy, load_ui)
    _LAST_LOAD_UI = load_ui
    kept.unpack_painted_images(info.get("p"))


def _detach_window(uid, load_ui):
    """Turn the project in the window into an Untitled project that belongs to the tab uid.

    An Untitled project has no folder, so relative texture and library paths become full paths.
    """
    if bpy.data.filepath:
        bpy.ops.file.make_paths_absolute()
    item = tab_by_uid(get_addon_prefs(), uid)
    keep_window_in_tab(item, "")
    _open_untitled(item.temp_filepath, load_ui)


def detach_window_into_tab(prefs, uid):
    """Make the window's content an independent Untitled project in the tab uid."""
    global _OPENING_UID
    _OPENING_UID = uid
    try:
        _detach_window(uid, not prefs.keep_current_ui)
    finally:
        _OPENING_UID = None
    get_addon_prefs().active_tab_uid = uid
    mark_prefs_dirty()


def _convert_old_copy(uid, copy, filepath, load_ui):
    """Rewrite a kept copy from before 1.3.1, whose relative paths start in the hidden folder."""
    bpy.ops.wm.open_mainfile(filepath=copy, load_ui=load_ui, **kept.script_options(filepath or copy))
    item = tab_by_uid(get_addon_prefs(), uid)
    if filepath:
        # Relative paths are only rewritten for the folder a file is saved in.
        beside = os.path.join(os.path.dirname(filepath), f".smart-tabs-{uuid.uuid4().hex}.blend")
        try:
            internal_save_as_copy(beside, relative_remap=True)
            bpy.ops.wm.open_mainfile(filepath=beside, load_ui=load_ui, **kept.script_options(filepath))
        except RuntimeError:
            bpy.ops.file.make_paths_absolute()      # the project's folder can't be used right now
        finally:
            kept.delete(beside)
    else:
        bpy.ops.file.make_paths_absolute()
    keep_window_in_tab(item, filepath)
    return kept.describe(item.temp_filepath)


def split_kept_copy(prefs, item, label):
    """Move a tab's kept changes to an own Untitled tab, because the window shows another version."""
    idx = find_tab_index_by_uid(prefs, item.uid)
    path, name = item.temp_filepath, os.path.splitext(item.display_name)[0]
    item.temp_filepath = ""
    item.is_virtual_dirty = False
    new = tab_by_uid(prefs, add_tab(prefs, display_name=f"{name} ({label})", after=idx))
    new.temp_filepath = path
    new.is_virtual_dirty = True
    return new.uid


def is_copy_outdated(item):
    """True if the project was saved again (by another Blender) after its changes were kept."""
    try:
        return os.path.getmtime(item.filepath) > os.path.getmtime(item.temp_filepath) + 1
    except OSError:
        return False


def unclaimed_kept_copies(prefs):
    """Kept copies that no tab points to, as (path, info).

    They are on disk from the moment of the tab switch and know their project, so nothing else
    has to be written while working.
    """
    folder = get_unsaved_dir()
    is_default = _same_dir(get_config_dir(), default_data_dir())
    used = {os.path.normcase(os.path.normpath(i.temp_filepath)) for i in prefs.open_files if i.temp_filepath}
    found = []
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        ext = os.path.splitext(name)[1]
        if (ext.lower() != ".blend" or name.startswith(".") or os.path.normcase(os.path.normpath(path)) in used
                or not kept.is_complete(path)):
            continue
        info = kept.describe(path)
        if kept.used_elsewhere(info):
            continue
        if not is_default and (info or {}).get("h") != kept.home_id():
            continue        # a shared Data Folder: this belongs to another Blender version
        found.append((path, info or {}))
    return found


def kept_copy_name(path, info):
    stem = os.path.splitext(os.path.basename(path))[0]
    is_uid = len(stem.split("-")[0]) == 8 and all(c in "0123456789abcdef-" for c in stem)
    return info.get("n") or os.path.basename(info.get("project", "")) or ("Unsaved Project" if is_uid else stem)


def claim_kept_copy(prefs, path, info, in_window=""):
    """Give a kept copy a tab again and return the tab's uid.

    in_window is the uid of the tab whose content is in the window: it keeps that content.
    """
    project = info.get("project", "")
    item = tab_by_uid(prefs, os.path.splitext(os.path.basename(path))[0].split("-")[0])
    if not item and project:
        item = next((i for i in prefs.open_files if is_same_path(i.filepath, project)), None)
        if not item:
            item = tab_by_uid(prefs, add_tab(prefs, project))
    if item and item.uid != in_window and not has_kept_copy(item) and not is_kept_folder_missing(item):
        item.temp_filepath = path
        if not (item.filepath and is_copy_outdated(item)):
            item.is_virtual_dirty = True
            return item.uid
        item.temp_filepath = ""
    label = os.path.splitext(kept_copy_name(path, info))[0]
    is_new = bool(in_window and not project and all(i.display_name != label for i in prefs.open_files))
    if not is_new and not label.endswith("(Recovered)"):
        label += " (Recovered)"
    new = tab_by_uid(prefs, add_tab(prefs, display_name=label))
    new.temp_filepath = path
    new.is_virtual_dirty = True
    return new.uid


def recover_kept_copies(prefs):
    """Bring back unsaved work that no tab points to, when the add-on is switched on again."""
    recovered = 0
    for path, info in unclaimed_kept_copies(prefs):
        claim_kept_copy(prefs, path, info)
        recovered += 1
    if recovered:
        mark_prefs_dirty()
        notify("1 tab with unsaved work was recovered." if recovered == 1
               else f"{recovered} tabs with unsaved work were recovered.")
    return recovered


def refresh_unsaved_projects(prefs):
    """Look again for unsaved work that is not open in a tab. Not for drawing: it reads files."""
    entries = []
    for path, info in unclaimed_kept_copies(prefs):
        try:
            if info.get("e"):
                kept.delete(path)       # a new project nobody has worked in
                continue
            entries.append({"path": path, "name": kept_copy_name(path, info),
                            "project": info.get("project", ""), "time": os.path.getmtime(path)})
        except OSError:
            continue
    entries.sort(key=lambda e: e["time"], reverse=True)
    _UNSAVED_PROJECTS[:] = entries
    tag_redraw_all_tab_bars()


def start_with_clean_tabs(prefs):
    """Blender was just launched: the projects of the last time are not opened again.

    Their unsaved changes stay in the kept copies, which Unsaved Projects lists. Saved projects
    can be brought back with Reopen Closed Tab.
    """
    for idx in range(len(prefs.open_files) - 1, -1, -1):
        item = prefs.open_files[idx]
        if has_kept_copy(item) and kept.describe(item.temp_filepath) is None:
            continue        # from before 1.3.1: only this tab knows which project it belongs to
        remember_closed_tab(item)
        prefs.open_files.remove(idx)
    prefs.active_tab_uid = ""
    mark_prefs_dirty()


def is_empty_tab(item):
    """True for the Untitled tab in the window if nothing was done in it."""
    return bool(item and not item.filepath and not item.temp_filepath and not item.is_virtual_dirty
                and not item.has_custom_label and not item.is_pinned and not window_has_changes())


def show_tab(prefs, uid):
    """Open a tab. An empty Untitled tab makes room for it. Raises an error if it can't be opened."""
    active, _ = get_active_tab_item(prefs)
    if active and active.uid == uid:
        return
    empty_uid = active.uid if is_empty_tab(active) else ""
    if not empty_uid:
        save_current_viewport_to_tab(bpy.context)
        stash_active_tab(prefs)
    try:
        open_tab_item_in_window(prefs, tab_by_uid(prefs, uid))
    except (OSError, RuntimeError, ValueError):
        switch_failed()
        raise
    prefs = get_addon_prefs()
    idx = find_tab_index_by_uid(prefs, empty_uid)
    if idx != -1:
        prefs.open_files.remove(idx)
    mark_prefs_dirty()


def open_project_in_tab(prefs, path):
    """Open a .blend file in its tab, or in a new one. Raises an error if that fails."""
    prefs.tab_mode = 'FILES'
    item = next((i for i in prefs.open_files if is_same_path(i.filepath, path)), None)
    uid = item.uid if item else add_tab(prefs, path)
    try:
        show_tab(prefs, uid)
    except (OSError, RuntimeError, ValueError):
        prefs = get_addon_prefs()
        idx = find_tab_index_by_uid(prefs, uid)
        if not item and idx != -1 and prefs.active_tab_uid != uid:
            prefs.open_files.remove(idx)
        raise
    tell_about_unsaved_changes(path)


def tell_about_unsaved_changes(path):
    if any(is_same_path(e["project"], path) for e in _UNSAVED_PROJECTS):
        notify(f"'{os.path.basename(path)}' has unsaved changes from last time. Find them in Unsaved Projects.")


def look_for_sent_files():
    """Timer: open the files that were double-clicked while this Blender is running."""
    if any(bpy.app.is_job_running(job) for job in ('RENDER', 'OBJECT_BAKE')):
        return handover.LOOK_EVERY      # not taken: the other Blender then opens the file itself
    try:
        path = handover.take()
    except OSError:
        path = ""
    if path:
        def _open():
            try:
                open_project_in_tab(get_addon_prefs(bpy.context), path)
            except (OSError, RuntimeError, ValueError) as exc:
                notify(f"Could not open '{os.path.basename(path)}': {str(exc).removeprefix('Error: ').strip()}", 'ERROR')
        call_deferred(_open)
    return handover.LOOK_EVERY


def is_called_by(*names):
    """True if Blender is running this add-on's code from one of these functions."""
    frame = sys._getframe(1)
    while frame:
        if frame.f_code.co_name in names:
            return True
        frame = frame.f_back
    return False


@persistent
def keep_work_at_quit(_unused=None, _unused2=None):
    """Blender closes and the project in the window was not saved: keep it as Unsaved Project."""
    global _KEPT_AT_QUIT
    if _KEPT_AT_QUIT or bpy.app.background or not _STARTED:
        return
    _KEPT_AT_QUIT = True
    try:
        prefs = get_addon_prefs(bpy.context)
        if not prefs or not window_has_changes():
            return
        item, _ = get_active_tab_item(prefs)
        if not item:
            path = bpy.data.filepath
            item = tab_by_uid(prefs, add_tab(prefs, "" if is_temp_buffer_path(path) else path))
        keep_window_in_tab(item, item.filepath)
    except Exception as exc:
        print(f"[{ADDON_NAME}] could not keep the unsaved project: {exc}")


def copy_blend_with_remap(src, dst):
    """Copy a kept copy from before 1.3.1 so its relative (//) paths resolve from dst's folder.

    A background Blender re-saves the file with relative_remap. Raises an error if that fails,
    because a plain copy would break textures and libraries.
    """
    expr = (
        "import bpy, sys; "
        "bpy.ops.wm.save_as_mainfile(filepath=sys.argv[sys.argv.index('--') + 1], "
        "copy=True, relative_remap=True)"
    )
    cmd = [
        bpy.app.binary_path,
        "--background", "--factory-startup", "--disable-autoexec",
        src,
        "--python-exit-code", "1",
        "--python-expr", expr,
        "--", dst,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=600)
    except subprocess.SubprocessError as exc:
        raise OSError(f"the background Blender did not finish: {exc}") from exc
    if result.returncode or not os.path.exists(dst):
        print(f"[{ADDON_NAME}] remapped copy failed ({result.returncode}): {result.stderr[-500:]!r}")
        raise OSError("the background Blender could not write the file")


def draw_about_support_ui(layout):
    """The add-on's name, version, help buttons and data folder, in the Preferences."""
    box = layout.box()
    col = box.column(align=True)
    col.label(text=f"{ADDON_NAME} v{ADDON_VERSION}", icon='INFO')
    col.separator(factor=0.5)
    col.label(text=f"Author: {ADDON_AUTHOR}", icon='USER')
    col.separator(factor=0.8)

    col.operator("wm.url_open", text="User Guide", icon='HELP').url = ADDON_GUIDE_URL
    op = col.operator("wm.url_open", text="Report a Bug / Get Help", icon='URL')
    op.url = ADDON_SUPPORT_URL

    col.separator(factor=0.4)
    col.operator("smart_tabs.open_tabs_config_folder", text="Open Data Folder", icon='FILE_FOLDER')


# -------------------------------------------------------------------
# Data Structures & Persistent Preferences
# -------------------------------------------------------------------

class TAB_PG_file_item(bpy.types.PropertyGroup):
    uid: StringProperty(
        name="Tab UID",
        description="Unique internal identifier for this tab",
    )
    display_name: StringProperty(
        name="Tab Title",
        description="Display title shown in the project tab bar",
        default="",
    )
    has_custom_label: BoolProperty(
        name="Has Custom Label",
        description="Whether this tab uses a locked custom label that persists even after saving to disk",
        default=False,
    )
    filepath: StringProperty(
        name="File Path",
        description="Full disk path to the saved .blend project file (empty for Untitled/Duplicated tabs)",
        subtype='FILE_PATH',
    )
    temp_filepath: StringProperty(
        name="Temp Buffer Path",
        description="Temporary .blend buffer path for unsaved or duplicated tabs",
        subtype='FILE_PATH',
    )
    is_virtual_dirty: BoolProperty(
        name="Unsaved Buffer Flag",
        default=False,
    )
    is_pinned: BoolProperty(
        name="Pin Tab",
        description="Protect this tab when closing unpinned tabs",
        default=False,
    )
    has_view_state: BoolProperty(default=False)
    view_location: FloatVectorProperty(size=3, default=(0.0, 0.0, 0.0))
    view_rotation: FloatVectorProperty(size=4, default=(1.0, 0.0, 0.0, 0.0))
    view_distance: FloatProperty(default=10.0)
    view_perspective: StringProperty(default='PERSP')
    shading_type: StringProperty(default='SOLID')


def read_sessions():
    """The saved sessions as {name: entries}. Raises when the file is damaged."""
    path = get_sessions_filepath()
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("not a list of sessions")
    return data


def write_sessions(data):
    path = get_sessions_filepath()
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(path + ".tmp", path)


def get_session_enum_items(self, context):
    """Dynamically populate saved tab session presets with global reference caching."""
    try:
        data = read_sessions()
    except Exception:
        data = {}
    items = [(name, f"{name} ({len(data[name])} files)", f"Load session '{name}'", 'FILE_FOLDER', idx)
             for idx, name in enumerate(sorted(data))]
    if not items:
        items = [('NONE', "No Saved Sessions", "Save a session below first", 'INFO', 0)]
    if items != _SESSION_ENUM_CACHE:
        _SESSION_ENUM_CACHE[:] = items
    return _SESSION_ENUM_CACHE


# The chosen session is stored by name: its place in the list changes when others are added.
def _get_selected_session(self):
    names = [item[0] for item in get_session_enum_items(self, None)]
    return names.index(self.selected_session_name) if self.selected_session_name in names else 0


def _set_selected_session(self, value):
    items = get_session_enum_items(self, None)
    if 0 <= value < len(items):
        self.selected_session_name = items[value][0]


class TAB_AddonPreferences(bpy.types.AddonPreferences):
    bl_idname = __package__ if __package__ else __name__

    active_tab_uid: StringProperty(
        name="Active Tab UID",
        default="",
    )

    tab_mode: EnumProperty(
        name="Tab Source",
        description="Switch between multi-file .blend Project Tabs or in-file Scenes",
        items=[
            ('FILES', "Projects (.blend)", "Project tabs for switching .blend files", 'FILE_BLEND', 0),
            ('SCENES', "In-File Scenes", "Tabs for switching Scenes inside the current .blend file", 'SCENE_DATA', 1),
        ],
        default='FILES',
    )

    auto_save_on_switch: BoolProperty(
        name="Auto-Save Saved Projects on Switch",
        description="Save changed projects to their .blend file when switching tabs. When off, changes are kept unsaved in the tab until you save",
        default=False,
    )

    keep_current_ui: BoolProperty(
        name="Keep Current Workspace Layout",
        description="Ignore target file UI layout (load_ui=False) so workspaces stay consistent across tabs",
        default=True,
    )

    remember_viewport_state: BoolProperty(
        name="Remember 3D Viewport Camera & Shading Per Tab",
        description="Preserve each tab's 3D Viewport camera angle, zoom, perspective, and shading mode",
        default=True,
    )

    override_standard_copy_paste: BoolProperty(
        name="Use Standard Ctrl+C / Ctrl+V Across Tabs",
        description="Bind Ctrl+C and Ctrl+V in Object Mode & Outliner to copy/paste full objects, materials, and node groups across tabs",
        default=True,
    )

    reuse_existing_materials: BoolProperty(
        name="Reuse Existing Materials & Node Groups",
        description="When pasting, remap matching materials, node groups, and textures to existing ones instead of creating .001 duplicates",
        default=True,
    )

    include_all_materials: BoolProperty(
        name="Include All File Materials on Copy",
        description="Also copy unassigned materials and node groups from the current .blend file",
        default=False,
    )

    include_modifier_targets: BoolProperty(
        name="Include Modifier & Constraint Targets",
        description="Automatically include helper objects referenced by modifiers (e.g., Boolean cutters, Mirror objects, Armatures)",
        default=True,
    )

    include_world: BoolProperty(
        name="Include World Shader / HDRI on Copy",
        description="Copy and paste the active Scene's World environment lighting along with objects and materials",
        default=False,
    )

    paste_at_cursor: BoolProperty(
        name="Paste Objects at 3D Cursor",
        description="Center pasted objects on the 3D Cursor while keeping relative offsets",
        default=False,
    )

    link_from_source: BoolProperty(
        name="Link Instead of Append (When Source Saved)",
        description="Library-link objects and materials directly from the source .blend tab instead of making local copies",
        default=False,
    )

    session_name_input: StringProperty(
        name="Session Name",
        description="Name for saving the current group of open .blend tabs",
        default="My Project Session",
    )

    selected_session: EnumProperty(
        name="Saved Sessions",
        description="Select a saved tab session to load or delete",
        items=get_session_enum_items,
        get=_get_selected_session,
        set=_set_selected_session,
    )
    selected_session_name: StringProperty(options={'HIDDEN'})

    node_preview: BoolProperty(
        name="Node Previews",
        description="Show a small picture above every shader node of the material. "
                    "They are made by a hidden second Blender, so your project never changes",
        default=False,
        update=node_preview.on_toggle,
    )

    node_preview_size: EnumProperty(
        name="Preview Size",
        description="Size of the pictures above the nodes",
        items=[
            ('SMALL', "Small", "Small pictures"),
            ('MEDIUM', "Medium", "Medium pictures"),
            ('LARGE', "Large", "As wide as a normal node"),
        ],
        default='MEDIUM',
        update=node_preview.on_size,
    )

    open_files: CollectionProperty(type=TAB_PG_file_item)

    data_folder: StringProperty(
        name="Data Folder",
        description="Where Smart Tabs keeps sessions, closed-tab history, the clipboard and unsaved tabs. "
                    "Leave empty to use Blender's config folder, which survives reinstalling the add-on",
        subtype='DIR_PATH',
        default="",
        update=_on_data_folder_changed,
    )

    def draw(self, context):
        layout = self.layout
        col = layout.column(align=True)
        col.prop(self, "tab_mode", expand=True)
        col.separator()

        box_switch = layout.box()
        box_switch.label(text="Tab Switching & Viewport Memory:", icon='VIEW3D')
        box_switch.prop(self, "auto_save_on_switch")
        box_switch.prop(self, "keep_current_ui")
        box_switch.prop(self, "remember_viewport_state")

        box_nodes = layout.box()
        box_nodes.label(text="Shader Editor:", icon='NODE_MATERIAL')
        row = box_nodes.row()
        row.prop(self, "node_preview")
        row.prop(self, "node_preview_size", text="")

        box_clip = layout.box()
        box_clip.label(text="Cross-Tab Asset & Material Transfer:", icon='MATERIAL')
        box_clip.prop(self, "override_standard_copy_paste")
        box_clip.prop(self, "reuse_existing_materials")
        box_clip.prop(self, "include_modifier_targets")
        box_clip.prop(self, "include_all_materials")
        box_clip.prop(self, "include_world")
        box_clip.prop(self, "paste_at_cursor")
        box_clip.prop(self, "link_from_source")

        draw_shortcut_editor(layout, context)

        box_data = layout.box()
        box_data.label(text="Data:", icon='FILE_FOLDER')
        box_data.prop(self, "data_folder")
        row = box_data.row()
        row.label(text=f"In use: {get_config_dir()}")
        row.operator("smart_tabs.open_tabs_config_folder", text="", icon='FILE_FOLDER')

        gt_updates.draw_preferences(layout)  # github build only

        layout.separator()
        draw_about_support_ui(layout)


# -------------------------------------------------------------------
# Operators: Easy Asset Transfer (Ctrl+C / Ctrl+V Across Tabs)
# -------------------------------------------------------------------

def called_by_shortcut(event):
    """False when a button or a menu entry was used, which always means our own copy and paste."""
    if event.type in {'LEFTMOUSE', 'RIGHTMOUSE', 'RET', 'NUMPAD_ENTER'}:
        return False
    # A letter alone picks an entry in an open menu.
    return len(event.type) > 1 or event.ctrl or event.oskey or event.alt or event.shift


def shortcut_is_for_blender(context, event):
    """Ctrl+C / Ctrl+V that Blender should handle itself. Ctrl+Alt+C / V is always ours."""
    if event.alt or not called_by_shortcut(event):
        return False
    prefs = get_addon_prefs(context)
    if prefs and not prefs.override_standard_copy_paste:
        return True
    return bool(context.area and context.area.type == 'VIEW_3D' and context.mode != 'OBJECT')


def blender_clipboard_time():
    """When Blender's own Copy Objects was last used, by any open Blender. 0 if never."""
    base = os.path.dirname(os.path.normpath(bpy.app.tempdir))
    try:
        return os.path.getmtime(os.path.join(base, "copybuffer.blend"))
    except OSError:
        return 0


def pointed_ids(struct):
    """The data-blocks that a modifier, constraint or other settings point at."""
    found = set()
    for prop in struct.bl_rna.properties:
        if prop.type == 'POINTER' and prop.identifier != "rna_type":
            value = getattr(struct, prop.identifier, None)
            if isinstance(value, bpy.types.ID):
                found.add(value)
    if getattr(struct, "type", "") == 'NODES':      # the inputs of a node group
        try:
            found.update(value for value in struct.values() if isinstance(value, bpy.types.ID))
        except TypeError:
            pass
        inputs = getattr(getattr(struct, "properties", None), "inputs", None)      # Blender 5.2
        if inputs is not None:
            for prop in inputs.bl_rna.properties:
                value = getattr(getattr(inputs, prop.identifier, None), "value", None)
                if isinstance(value, bpy.types.ID):
                    found.add(value)
    for target in getattr(struct, "targets", None) or ():      # Armature constraint
        if getattr(target, "target", None):
            found.add(target.target)
    return found


def helper_objects(objects):
    """Objects that the given ones need: Boolean cutters, mirror centers, constraint targets, curves..."""
    found, todo = set(objects), list(objects)
    while todo:
        obj = todo.pop()
        structs = list(obj.modifiers) + list(obj.constraints)
        structs += [psys.settings for psys in obj.particle_systems if psys.settings]
        if isinstance(obj.data, bpy.types.Curve):
            structs.append(obj.data)
        for struct in structs:
            for block in pointed_ids(struct):
                if isinstance(block, bpy.types.Collection):
                    members = set(block.all_objects)
                else:
                    members = {block} if isinstance(block, bpy.types.Object) else set()
                todo.extend(members - found)
                found |= members
    return found - set(objects)


def tidy_hidden_objects(objects):
    """Loaded objects that are not in the scene: remove those nobody points at, keep the others."""
    objects = set(objects)
    for obj in objects:
        obj.use_fake_user = False
    while objects:
        used_by = bpy.data.user_map(subset=objects)
        unused = {obj for obj in objects if not used_by.get(obj)}
        if not unused:
            break
        objects -= unused      # their parents may be free now
        for obj in unused:
            bpy.data.objects.remove(obj)
    for obj in objects:
        if obj.users == 0:      # a modifier alone does not make Blender save the object
            obj.use_fake_user = True


def matrix_without_parent(obj):
    """Where the object stands in the world, for pasting it without its parent."""
    if obj.parent_type == 'OBJECT':
        return obj.parent.matrix_world @ obj.matrix_parent_inverse @ obj.matrix_basis
    return obj.matrix_world.copy()


class SMART_TABS_OT_copy_tab_data(bpy.types.Operator):
    """Copy selected objects, materials, textures, modifiers, and node groups to the cross-tab clipboard"""
    bl_idname = "smart_tabs.copy_tab_data"
    bl_label = "Copy Objects & Materials to Tab Clipboard"

    def invoke(self, context, event):
        if shortcut_is_for_blender(context, event):
            return {'PASS_THROUGH'}
        if context.area and context.area.type == 'OUTLINER' and called_by_shortcut(event):
            # A collection, material or other row: Blender's own copy knows these.
            if any(not isinstance(block, bpy.types.Object) for block in context.selected_ids):
                return {'PASS_THROUGH'}
        return self.execute(context)

    def execute(self, context):
        prefs = get_addon_prefs(context)
        clipboard_path = get_clipboard_filepath()
        meta_path = get_clipboard_meta_filepath()
        datablocks = set()

        selected_objs = list(context.selected_objects)
        for obj in selected_objs:
            if obj.mode != 'OBJECT':
                obj.update_from_editmode()

        for obj in selected_objs:
            datablocks.add(obj)

            for slot in obj.material_slots:
                if slot.material:
                    datablocks.add(slot.material)
            if obj.data and hasattr(obj.data, "materials"):
                for mat in obj.data.materials:
                    if mat:
                        datablocks.add(mat)

            for psys in obj.particle_systems:
                if psys.settings:
                    datablocks.add(psys.settings)

        if not prefs or prefs.include_modifier_targets:
            datablocks |= helper_objects(selected_objs)
            for obj in selected_objs:
                for mod in obj.modifiers:
                    if getattr(mod, "node_group", None):
                        datablocks.add(mod.node_group)

        if not selected_objs or (prefs and prefs.include_all_materials):
            for mat in bpy.data.materials:
                if not mat.is_grease_pencil:
                    datablocks.add(mat)
            for ng in bpy.data.node_groups:
                datablocks.add(ng)

        copied_world_name = ""
        if prefs and prefs.include_world and context.scene and context.scene.world:
            datablocks.add(context.scene.world)
            copied_world_name = context.scene.world.name

        if not datablocks:
            self.report({'WARNING'}, "Nothing selected and no materials found to copy.")
            return {'CANCELLED'}

        try:
            bpy.data.libraries.write(
                clipboard_path,
                datablocks,
                path_remap='ABSOLUTE',
                fake_user=True,
            )
            objects = [o for o in datablocks if isinstance(o, bpy.types.Object)]
            source_fp = bpy.data.filepath if (bpy.data.filepath and not is_temp_buffer_path(bpy.data.filepath)) else ""
            meta = {
                "source_blend": source_fp,
                "object_names": [o.name for o in objects],
                "without_parent": {o.name: [list(row) for row in matrix_without_parent(o)]
                                   for o in objects if o.parent and o.parent not in datablocks},
                "material_names": [m.name for m in datablocks if isinstance(m, bpy.types.Material)],
                "node_group_names": [n.name for n in datablocks if isinstance(n, bpy.types.NodeTree)],
                "world_name": copied_world_name,
            }
            if selected_objs and bpy.ops.view3d.copybuffer.poll():
                try:
                    bpy.ops.view3d.copybuffer()
                    meta["blender_clipboard_time"] = blender_clipboard_time()
                except Exception:
                    pass
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump(meta, f, indent=2)
        except Exception as exc:
            self.report({'ERROR'}, f"Failed to write clipboard: {exc}")
            return {'CANCELLED'}

        obj_count = sum(1 for item in datablocks if isinstance(item, bpy.types.Object))
        mat_count = sum(1 for item in datablocks if isinstance(item, bpy.types.Material))
        world_msg = " + World" if copied_world_name else ""
        self.report({'INFO'}, f"Copied {obj_count} object(s), {mat_count} material(s){world_msg}.")
        return {'FINISHED'}


class SMART_TABS_OT_paste_tab_data(bpy.types.Operator):
    """Paste objects, materials, textures, and node groups from the cross-tab clipboard"""
    bl_idname = "smart_tabs.paste_tab_data"
    bl_label = "Paste Objects & Materials from Tab Clipboard"
    bl_options = {'REGISTER', 'UNDO'}

    reuse_existing: BoolProperty(
        name="Reuse Existing Materials & Node Groups",
        description="Remap pasted materials, node groups, and images to existing ones with the same name instead of creating .001 duplicates",
        default=True,
        options={'SKIP_SAVE'},
    )
    paste_at_cursor: BoolProperty(
        name="Paste at 3D Cursor",
        description="Center pasted objects on the 3D Cursor while keeping relative offsets",
        default=False,
        options={'SKIP_SAVE'},
    )
    apply_world: BoolProperty(
        name="Apply Copied World Shader",
        description="If a World shader was copied, assign it to the current Scene",
        default=True,
        options={'SKIP_SAVE'},
    )
    link_from_source: BoolProperty(
        name="Link from Source .blend",
        description="Link datablocks from the original saved .blend file instead of appending local copies",
        default=False,
        options={'SKIP_SAVE'},
    )

    def invoke(self, context, event):
        prefs = get_addon_prefs(context)
        if shortcut_is_for_blender(context, event):
            return {'PASS_THROUGH'}
        if not event.alt and called_by_shortcut(event) and self._blender_copied_last():
            return {'PASS_THROUGH'}
        if prefs:
            self.reuse_existing = prefs.reuse_existing_materials
            self.paste_at_cursor = prefs.paste_at_cursor
            self.apply_world = prefs.include_world
            self.link_from_source = prefs.link_from_source
        return self.execute(context)

    def _blender_copied_last(self):
        try:
            with open(get_clipboard_meta_filepath(), "r", encoding="utf-8") as f:
                ours = json.load(f).get("blender_clipboard_time", 0)
            ours = max(ours, os.path.getmtime(get_clipboard_filepath()))
        except (OSError, ValueError, AttributeError, TypeError):
            ours = 0
        return blender_clipboard_time() > ours

    def execute(self, context):
        clipboard_path = get_clipboard_filepath()
        meta_path = get_clipboard_meta_filepath()
        if not os.path.exists(clipboard_path):
            if bpy.ops.view3d.pastebuffer.poll():
                return bpy.ops.view3d.pastebuffer()
            self.report({'WARNING'}, "Tab clipboard is empty.")
            return {'CANCELLED'}

        meta = {}
        if os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                meta = {}

        source_blend = meta.get("source_blend", "")
        use_live_link = (
            self.link_from_source
            and bool(source_blend)
            and os.path.exists(source_blend)
            and os.path.normpath(source_blend) != os.path.normpath(bpy.data.filepath or "")
        )
        lib_path = source_blend if use_live_link else clipboard_path

        existing_mats = {mat.name: mat for mat in bpy.data.materials}
        existing_ngs = {ng.name: ng for ng in bpy.data.node_groups}
        existing_imgs = {img.name: img for img in bpy.data.images}
        existing_objects = set(bpy.data.objects)
        wanted_objs = set(meta.get("object_names", []))

        try:
            with bpy.data.libraries.load(lib_path, link=use_live_link) as (data_from, data_to):
                if use_live_link and meta:
                    wanted_mats = set(meta.get("material_names", []))
                    wanted_ngs = set(meta.get("node_group_names", []))
                    wanted_world = meta.get("world_name", "")
                    orig_mat_names = [m for m in data_from.materials if m in wanted_mats]
                    orig_ng_names = [n for n in data_from.node_groups if n in wanted_ngs]
                    orig_img_names = []
                    data_to.objects = [o for o in data_from.objects if o in wanted_objs]
                    data_to.worlds = [w for w in data_from.worlds if w == wanted_world] if self.apply_world else []
                else:
                    orig_mat_names = list(data_from.materials)
                    orig_ng_names = list(data_from.node_groups)
                    orig_img_names = list(data_from.images)
                    # What else is in the file (a parent, the members of a collection instance) comes
                    # along where it is needed, but is not put in the scene.
                    data_to.objects = [o for o in data_from.objects if o in wanted_objs or not meta]
                    data_to.worlds = list(data_from.worlds) if self.apply_world else []

                object_names = list(data_to.objects)
                data_to.materials = list(orig_mat_names)
                data_to.node_groups = list(orig_ng_names)
                data_to.images = list(orig_img_names)
        except Exception as exc:
            self.report({'ERROR'}, f"Failed to load clipboard data: {exc}")
            return {'CANCELLED'}

        if context.mode != 'OBJECT' and bpy.ops.object.mode_set.poll():
            bpy.ops.object.mode_set(mode='OBJECT')

        for obj in list(context.selected_objects):
            obj.select_set(False)

        target_collection = get_safe_target_collection(context)
        pasted_objects = []
        selectable_objects = []

        without_parent = meta.get("without_parent", {})
        for name, obj in zip(object_names, data_to.objects):
            if obj is None:
                continue
            # Compare the objects, not their names: a linked object can have the name of a local one.
            if obj not in set(target_collection.objects):
                target_collection.objects.link(obj)
            pasted_objects.append(obj)
            if name in without_parent and obj.parent and not use_live_link:
                obj.parent = None
                obj.matrix_world = Matrix(without_parent[name])
        context.view_layer.update()      # makes the new objects known to the view layer
        in_view_layer = set(context.view_layer.objects)
        for obj in pasted_objects:
            if obj in in_view_layer and not obj.hide_viewport and not obj.hide_select:
                obj.select_set(True)
                selectable_objects.append(obj)
        if not use_live_link:
            tidy_hidden_objects(set(bpy.data.objects) - existing_objects - set(pasted_objects))

        if selectable_objects:
            context.view_layer.objects.active = selectable_objects[0]

        if pasted_objects and self.paste_at_cursor and not use_live_link:
            pasted_set = set(pasted_objects)
            root_objs = [o for o in pasted_objects if o.parent not in pasted_set]
            if root_objs:
                center = sum((o.location for o in root_objs), Vector((0.0, 0.0, 0.0))) / len(root_objs)
                offset = context.scene.cursor.location - center
                for o in root_objs:
                    o.location += offset

        if self.apply_world and data_to.worlds:
            loaded_world = next((w for w in data_to.worlds if w is not None), None)
            if loaded_world and context.scene:
                context.scene.world = loaded_world

        reused_mat_count = 0
        reused_ng_count = 0
        final_materials = []

        if self.reuse_existing and not use_live_link:
            for orig_name, loaded_img in zip(orig_img_names, data_to.images):
                if loaded_img is not None and orig_name in existing_imgs:
                    existing_img = existing_imgs[orig_name]
                    if loaded_img != existing_img:
                        loaded_img.use_fake_user = False
                        loaded_img.user_remap(existing_img)
                        if loaded_img.name in bpy.data.images:
                            bpy.data.images.remove(loaded_img)

            for orig_name, loaded_ng in zip(orig_ng_names, data_to.node_groups):
                if loaded_ng is None:
                    continue
                if orig_name in existing_ngs:
                    existing_ng = existing_ngs[orig_name]
                    if loaded_ng != existing_ng:
                        loaded_ng.use_fake_user = False
                        loaded_ng.user_remap(existing_ng)
                        if loaded_ng.name in bpy.data.node_groups:
                            bpy.data.node_groups.remove(loaded_ng)
                        reused_ng_count += 1
                else:
                    loaded_ng.use_fake_user = True

            for orig_name, loaded_mat in zip(orig_mat_names, data_to.materials):
                if loaded_mat is None:
                    continue
                if orig_name in existing_mats:
                    existing_mat = existing_mats[orig_name]
                    if loaded_mat != existing_mat:
                        loaded_mat.use_fake_user = False
                        loaded_mat.user_remap(existing_mat)
                        if loaded_mat.name in bpy.data.materials:
                            bpy.data.materials.remove(loaded_mat)
                        reused_mat_count += 1
                    final_materials.append(existing_mat)
                else:
                    loaded_mat.use_fake_user = True
                    final_materials.append(loaded_mat)
        else:
            for loaded_ng in data_to.node_groups:
                if loaded_ng is not None and not use_live_link:
                    loaded_ng.use_fake_user = True
            for loaded_mat in data_to.materials:
                if loaded_mat is not None:
                    if not use_live_link:
                        loaded_mat.use_fake_user = True
                    final_materials.append(loaded_mat)

        mode_label = "Linked" if use_live_link else "Pasted"
        if self.reuse_existing and (reused_mat_count > 0 or reused_ng_count > 0):
            self.report(
                {'INFO'},
                f"{mode_label} {len(pasted_objects)} object(s). Reused {reused_mat_count} material(s) & {reused_ng_count} node group(s).",
            )
        else:
            self.report(
                {'INFO'},
                f"{mode_label} {len(pasted_objects)} object(s) and {len(final_materials)} material(s).",
            )
        return {'FINISHED'}


# -------------------------------------------------------------------
# Copy / Paste of modifiers, materials and object settings (object right-click menu)
# -------------------------------------------------------------------

# Object types whose settings can be copied, mapped to (menu label, bpy.data collection).
SETTINGS_TYPES = {
    'CAMERA': ("Camera", "cameras"),
    'LIGHT': ("Light", "lights"),
    'LIGHT_PROBE': ("Light Probe", "lightprobes"),
    'SPEAKER': ("Speaker", "speakers"),
    'CURVE': ("Curve", "curves"),
    'FONT': ("Text", "curves"),
    'EMPTY': ("Empty", None),
}

EMPTY_SETTING_PROPS = (
    "empty_display_type", "empty_display_size", "empty_image_offset", "empty_image_depth",
    "empty_image_side", "show_empty_image_orthographic", "show_empty_image_perspective",
    "show_empty_image_only_axis_aligned", "use_empty_image_alpha",
)

# Properties never copied by "settings": identity, bookkeeping and actual content.
_SETTINGS_SKIP = {
    "rna_type", "name", "name_full", "users", "use_fake_user", "use_extra_user", "is_evaluated",
    "original", "session_uid", "is_missing", "is_runtime_data", "is_embedded_data",
    "is_library_indirect", "library", "library_weak_reference", "asset_data", "override_library",
    "preview", "tag", "is_editmode", "id_type", "animation_data", "shape_keys", "body",
    "filepath", "type", "materials", "texspace_location", "texspace_size", "use_auto_texspace",
}


def get_attr_clipboard_paths():
    base = get_config_dir()
    return os.path.join(base, "attr_clipboard.blend"), os.path.join(base, "attr_clipboard.json")


def read_attr_clipboard_meta():
    _blend, meta_path = get_attr_clipboard_paths()
    if not os.path.exists(meta_path):
        return {}
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def modifier_dependencies(obj):
    """Objects, node groups... the object's modifiers point at (Boolean cutters, mirror objects...)."""
    deps = set()
    for mod in obj.modifiers:
        deps |= pointed_ids(mod)
    return deps


def copy_rna_settings(src, dst, depth=0):
    """Copy every writable setting from src to dst, recursing into nested settings structs."""
    for prop in src.bl_rna.properties:
        pid = prop.identifier
        if pid in _SETTINGS_SKIP:
            continue
        if prop.type == 'COLLECTION':
            continue
        if prop.type == 'POINTER':
            value = getattr(src, pid, None)
            if prop.is_readonly:
                sub_dst = getattr(dst, pid, None)
                if (value is not None and sub_dst is not None and depth < 4
                        and not isinstance(value, bpy.types.ID)):
                    copy_rna_settings(value, sub_dst, depth + 1)
                continue
            try:
                setattr(dst, pid, value)
            except Exception:
                pass
            continue
        if prop.is_readonly:
            continue
        try:
            setattr(dst, pid, getattr(src, pid))
        except Exception:
            pass


def settings_label(obj):
    entry = SETTINGS_TYPES.get(obj.type) if obj else None
    return entry[0] if entry else ""


class OBJECT_OT_smart_tabs_copy_attributes(bpy.types.Operator):
    """Copy the active object's modifiers, materials or settings so they can be pasted onto other objects, in this or another tab"""
    bl_idname = "object.smart_tabs_copy_attributes"
    bl_label = "Copy Attributes"

    kind: EnumProperty(
        name="What",
        items=[
            ('MODIFIERS', "Modifiers", "Copy the whole modifier stack"),
            ('MATERIALS', "Materials", "Copy all material slots"),
            ('SETTINGS', "Settings", "Copy the camera, light or other object settings"),
        ],
        default='MODIFIERS',
    )

    @classmethod
    def poll(cls, context):
        return context.active_object is not None

    def execute(self, context):
        obj = context.active_object
        prefs = get_addon_prefs(context)
        blend_path, meta_path = get_attr_clipboard_paths()
        meta = {
            "kind": self.kind,
            "object": obj.name,
            "obj_type": obj.type,
            "tab_uid": prefs.active_tab_uid if prefs else "",
            "file": bpy.data.filepath,
        }

        if self.kind == 'MODIFIERS':
            if not obj.modifiers:
                self.report({'WARNING'}, f"'{obj.name}' has no modifiers.")
                return {'CANCELLED'}
            blocks = {obj} | modifier_dependencies(obj)
            meta["items"] = [m.name for m in obj.modifiers]
        elif self.kind == 'MATERIALS':
            if not obj.material_slots:
                self.report({'WARNING'}, f"'{obj.name}' has no materials.")
                return {'CANCELLED'}
            mats = [slot.material for slot in obj.material_slots]
            blocks = {m for m in mats if m}
            meta["items"] = [m.name if m else "" for m in mats]
            if not blocks:
                blocks = {obj}
        else:
            if obj.type not in SETTINGS_TYPES:
                self.report({'WARNING'}, f"Settings can't be copied from a {obj.type.title()} object.")
                return {'CANCELLED'}
            if obj.type == 'EMPTY':
                blocks = {obj}
            else:
                blocks = {obj.data}
                meta["data"] = obj.data.name
            meta["items"] = [settings_label(obj)]

        try:
            bpy.data.libraries.write(blend_path, blocks, path_remap='ABSOLUTE', fake_user=True)
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump(meta, f, indent=2)
        except Exception as exc:
            self.report({'ERROR'}, f"Could not copy: {exc}")
            return {'CANCELLED'}

        if self.kind == 'SETTINGS':
            self.report({'INFO'}, f"Copied {settings_label(obj)} settings from '{obj.name}'.")
        else:
            self.report({'INFO'}, f"Copied {len(meta['items'])} {self.kind.lower()} from '{obj.name}'.")
        return {'FINISHED'}


class OBJECT_OT_smart_tabs_paste_attributes(bpy.types.Operator):
    """Paste copied modifiers, materials or settings onto the selected objects"""
    bl_idname = "object.smart_tabs_paste_attributes"
    bl_label = "Paste Attributes"
    bl_options = {'REGISTER', 'UNDO'}

    mode: EnumProperty(
        name="Mode",
        items=[
            ('REPLACE', "Replace", "Remove what the objects have and use the copied ones"),
            ('ADD', "Add", "Keep what the objects have and add the copied ones after it"),
        ],
        default='REPLACE',
        options={'SKIP_SAVE'},
    )
    reuse_existing: BoolProperty(
        name="Reuse Existing Materials",
        description="Use a material already in this file with the same name instead of adding a .001 copy",
        default=True,
        options={'SKIP_SAVE'},
    )

    @classmethod
    def poll(cls, context):
        return bool(context.selected_objects) and context.mode == 'OBJECT'

    def invoke(self, context, event):
        prefs = get_addon_prefs(context)
        if prefs:
            self.reuse_existing = prefs.reuse_existing_materials
        return self.execute(context)

    def draw(self, context):
        meta = read_attr_clipboard_meta()
        layout = self.layout
        if meta.get("kind") in ('MODIFIERS', 'MATERIALS'):
            layout.prop(self, "mode", expand=True)
        if meta.get("kind") == 'MATERIALS':
            layout.prop(self, "reuse_existing")

    # -- helpers -------------------------------------------------------------
    def _is_same_project(self, context, meta):
        prefs = get_addon_prefs(context)
        uid = prefs.active_tab_uid if prefs else ""
        if meta.get("tab_uid") and meta.get("tab_uid") == uid:
            return True
        return bool(meta.get("file")) and meta.get("file") == bpy.data.filepath

    def _targets(self, context, src_obj=None):
        return [o for o in context.selected_editable_objects if o is not src_obj]

    def _new_ids(self, before):
        after = {}
        for coll_name, old in before.items():
            coll = getattr(bpy.data, coll_name)
            after[coll_name] = [i for i in coll if i not in old]
        return after

    def _snapshot_ids(self):
        names = ("objects", "meshes", "curves", "materials", "node_groups", "images",
                 "cameras", "lights", "lightprobes", "speakers", "textures", "collections")
        return {n: set(getattr(bpy.data, n)) for n in names}

    def _cleanup_orphans(self, new_ids, keep=()):
        for coll_name in ("meshes", "curves", "materials", "images", "textures",
                          "cameras", "lights", "lightprobes", "speakers"):
            coll = getattr(bpy.data, coll_name)
            for idb in new_ids.get(coll_name, []):
                if idb in keep:
                    continue
                try:
                    if idb.users == 0 or (idb.use_fake_user and idb.users == 1):
                        coll.remove(idb)
                except ReferenceError:
                    pass

    # -- main ----------------------------------------------------------------
    def execute(self, context):
        meta = read_attr_clipboard_meta()
        blend_path, _meta_path = get_attr_clipboard_paths()
        kind = meta.get("kind")
        if not kind or not os.path.exists(blend_path):
            self.report({'WARNING'}, "Nothing copied yet. Right-click an object and choose Copy Modifiers, Copy Materials or Copy Settings.")
            return {'CANCELLED'}

        same = self._is_same_project(context, meta)
        if kind == 'MODIFIERS':
            return self._paste_modifiers(context, meta, blend_path, same)
        if kind == 'MATERIALS':
            return self._paste_materials(context, meta, blend_path, same)
        return self._paste_settings(context, meta, blend_path, same)

    def _paste_modifiers(self, context, meta, blend_path, same):
        # Always from the copied file: the object itself may have changed since the copy.
        source_name = meta.get("object", "")
        before = self._snapshot_ids()
        reuse = ("objects", "collections", "node_groups", "textures") if same else ()
        existing = {coll: {block.name: block for block in getattr(bpy.data, coll)} for coll in reuse}
        try:
            with bpy.data.libraries.load(blend_path, link=False) as (data_from, data_to):
                data_to.objects = [source_name] if source_name in data_from.objects else []
                for coll in reuse:
                    names = [n for n in getattr(data_from, coll) if n != source_name or coll != "objects"]
                    if coll == "objects":
                        names = list(data_to.objects) + names
                    setattr(data_to, coll, names)
                loaded_names = {coll: list(getattr(data_to, coll)) for coll in reuse}
        except Exception as exc:
            self.report({'ERROR'}, f"Could not read the copied modifiers: {exc}")
            return {'CANCELLED'}
        src = data_to.objects[0] if data_to.objects else None
        if src is None or not src.modifiers:
            self.report({'ERROR'}, "The copied modifiers could not be loaded.")
            return {'CANCELLED'}
        # In the same project the modifiers keep using its own objects and node groups.
        for coll in reuse:
            for name, block in zip(loaded_names[coll], getattr(data_to, coll)):
                own = existing[coll].get(name)
                if block is None or block is src or own is None or own == block:
                    continue
                block.use_fake_user = False
                block.user_remap(own)
                getattr(bpy.data, coll).remove(block)
        new_ids = self._new_ids(before)

        targets = self._targets(context)
        original = bpy.data.objects.get(source_name) if same else None
        if original in targets and len(targets) > 1:
            targets.remove(original)
        if not targets:
            self._remove_temp_object(src, new_ids)
            self.report({'WARNING'}, "Select the objects to paste onto.")
            return {'CANCELLED'}

        failed = 0
        override = dict(
            active_object=src, object=src,
            selected_objects=[src] + targets, selected_editable_objects=[src] + targets,
        )
        with context.temp_override(**override):
            if self.mode == 'REPLACE':
                bpy.ops.object.make_links_data(type='MODIFIERS')
            else:
                for mod in src.modifiers:
                    try:
                        bpy.ops.object.modifier_copy_to_selected(modifier=mod.name)
                    except RuntimeError:
                        failed += 1

        # Objects the modifiers point at (Boolean cutters, mirror centers...) came along: put them in
        # the scene so they can be seen and edited, with their parents.
        needed = {o for o in modifier_dependencies(src) if isinstance(o, bpy.types.Object)}
        for obj in list(needed):
            while obj.parent:
                obj = obj.parent
                needed.add(obj)
        collection = get_safe_target_collection(context)
        for dep in new_ids.get("objects", []):
            if dep in needed and dep != src and not dep.users_collection:
                collection.objects.link(dep)
        self._remove_temp_object(src, new_ids)

        count = len(meta.get("items", []))
        msg = f"Pasted {count} modifier(s) onto {len(targets)} object(s)."
        if failed:
            msg += f" {failed} could not be added to some object types."
        self.report({'INFO'}, msg)
        return {'FINISHED'}

    def _remove_temp_object(self, src, new_ids):
        others = [o for o in new_ids.get("objects", []) if o != src and not o.users_collection]
        bpy.data.objects.remove(src)
        tidy_hidden_objects(others)
        self._cleanup_orphans(new_ids)

    def _paste_materials(self, context, meta, blend_path, same):
        names = meta.get("items", [])
        if same and all(not n or n in bpy.data.materials for n in names):
            mats = [bpy.data.materials.get(n) if n else None for n in names]
        else:
            existing = {m.name: m for m in bpy.data.materials}
            wanted = [n for n in names if n]
            try:
                with bpy.data.libraries.load(blend_path, link=False) as (data_from, data_to):
                    data_to.materials = [n for n in data_from.materials if n in wanted]
                    loaded_names = list(data_to.materials)
            except Exception as exc:
                self.report({'ERROR'}, f"Could not read the copied materials: {exc}")
                return {'CANCELLED'}
            by_name = {}
            for orig, mat in zip(loaded_names, data_to.materials):
                if mat is None:
                    continue
                if self.reuse_existing and orig in existing and existing[orig] is not mat:
                    mat.use_fake_user = False
                    mat.user_remap(existing[orig])
                    bpy.data.materials.remove(mat)
                    by_name[orig] = existing[orig]
                else:
                    mat.use_fake_user = False
                    by_name[orig] = mat
            mats = [by_name.get(n) if n else None for n in names]

        targets = [o for o in context.selected_editable_objects
                   if o.data is not None and hasattr(o.data, "materials") and o.data.is_editable]
        if not targets:
            self.report({'WARNING'}, "None of the selected objects can hold materials.")
            return {'CANCELLED'}

        # Slot by slot, so every face keeps its slot number. A mesh shared by several objects once.
        for data in {o.data for o in targets}:
            slots = data.materials
            if self.mode == 'ADD':
                for mat in mats:
                    slots.append(mat)
                continue
            for i, mat in enumerate(mats):
                if i < len(slots):
                    slots[i] = mat
                else:
                    slots.append(mat)
            while len(slots) > len(mats):
                slots.pop(index=len(slots) - 1)
        if self.mode == 'REPLACE':
            for obj in targets:
                for slot in obj.material_slots:
                    slot.link = 'DATA'
        self.report({'INFO'}, f"Pasted {len(mats)} material(s) onto {len(targets)} object(s).")
        return {'FINISHED'}

    def _paste_settings(self, context, meta, blend_path, same):
        obj_type = meta.get("obj_type", "")
        label, coll_name = SETTINGS_TYPES.get(obj_type, ("", None))
        targets = [o for o in context.selected_editable_objects if o.type == obj_type]
        if not targets:
            self.report({'WARNING'}, f"Select {label.lower()} objects to paste {label} settings onto.")
            return {'CANCELLED'}

        before = self._snapshot_ids()
        src = None
        if obj_type == 'EMPTY':
            src = bpy.data.objects.get(meta.get("object", "")) if same else None
            temp = False
            if src is None:
                with bpy.data.libraries.load(blend_path, link=False) as (data_from, data_to):
                    data_to.objects = [n for n in data_from.objects if n == meta.get("object")]
                src = data_to.objects[0] if data_to.objects else None
                temp = True
        else:
            coll = getattr(bpy.data, coll_name)
            src = coll.get(meta.get("data", "")) if same else None
            if src is None:
                with bpy.data.libraries.load(blend_path, link=False) as (data_from, data_to):
                    setattr(data_to, coll_name, [n for n in getattr(data_from, coll_name) if n == meta.get("data")])
                loaded = getattr(data_to, coll_name)
                src = loaded[0] if loaded else None
                temp = True
            else:
                temp = False
        if src is None:
            self.report({'ERROR'}, "The copied settings could not be loaded.")
            return {'CANCELLED'}

        changed = 0
        for obj in targets:
            if obj_type == 'EMPTY':
                if obj is src:
                    continue
                for pid in EMPTY_SETTING_PROPS:
                    try:
                        setattr(obj, pid, getattr(src, pid))
                    except Exception:
                        pass
                if src.data is not None:
                    obj.data = src.data
                changed += 1
                continue
            dst = obj.data
            if dst is None or dst == src:
                continue
            src_type = getattr(src, "type", None)
            if src_type is not None:
                try:
                    dst.type = src_type
                except Exception:
                    pass
                dst = obj.data  # re-fetch: changing a light's type changes its settings
            copy_rna_settings(src, dst)
            changed += 1

        if temp and src is not None:
            if obj_type == 'EMPTY':
                bpy.data.objects.remove(src)
            else:
                src.use_fake_user = False
                if src.users == 0:
                    getattr(bpy.data, coll_name).remove(src)
            self._cleanup_orphans(self._new_ids(before))

        self.report({'INFO'}, f"Pasted {label} settings onto {changed} object(s).")
        return {'FINISHED'}


class VIEW3D_MT_smart_tabs_copy_paste(bpy.types.Menu):
    bl_label = "Copy / Paste"
    bl_idname = "VIEW3D_MT_smart_tabs_copy_paste"

    def draw(self, context):
        layout = self.layout
        layout.operator_context = 'EXEC_DEFAULT'
        obj = context.active_object
        prefs = get_addon_prefs(context)

        row = layout.row()
        row.enabled = bool(obj and obj.modifiers)
        row.operator("object.smart_tabs_copy_attributes", text="Copy Modifiers", icon='MODIFIER').kind = 'MODIFIERS'
        row = layout.row()
        row.enabled = bool(obj and obj.material_slots)
        row.operator("object.smart_tabs_copy_attributes", text="Copy Materials", icon='MATERIAL').kind = 'MATERIALS'
        if obj and obj.type in SETTINGS_TYPES:
            layout.operator("object.smart_tabs_copy_attributes",
                            text=f"Copy {settings_label(obj)} Settings", icon='PROPERTIES').kind = 'SETTINGS'

        meta = read_attr_clipboard_meta()
        kind = meta.get("kind")
        if kind:
            layout.separator()
            items = [i for i in meta.get("items", []) if i]
            if kind == 'SETTINGS':
                text = f"Paste {items[0] if items else ''} Settings"
            else:
                preview = ", ".join(items[:3]) + ("…" if len(items) > 3 else "")
                text = f"Paste {kind.title()}" + (f" ({preview})" if preview else "")
            layout.operator_context = 'INVOKE_DEFAULT'
            layout.operator("object.smart_tabs_paste_attributes", text=text, icon='PASTEDOWN')
            layout.operator_context = 'EXEC_DEFAULT'

        layout.separator()
        layout.operator("smart_tabs.copy_tab_data", text="Copy Objects", icon='COPYDOWN')
        op = layout.operator("smart_tabs.paste_tab_data", text="Paste Objects", icon='PASTEDOWN')
        if prefs:
            op.reuse_existing = prefs.reuse_existing_materials
            op.paste_at_cursor = prefs.paste_at_cursor
            op.apply_world = prefs.include_world
            op.link_from_source = prefs.link_from_source


def draw_object_context_copy_paste(self, context):
    layout = self.layout
    layout.separator()
    layout.menu(VIEW3D_MT_smart_tabs_copy_paste.bl_idname, icon='DUPLICATE')


# -------------------------------------------------------------------
# Operators: Project Tab Switching, New, Duplicate, Rename, Open, Close
# -------------------------------------------------------------------

class SMART_TABS_OT_new_project_tab(bpy.types.Operator):
    """Create a new 'Untitled' project tab in the top bar"""
    bl_idname = "smart_tabs.new_project_tab"
    bl_label = "New Project Tab"

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}
        if is_rendering(self):
            return {'CANCELLED'}

        prefs.tab_mode = 'FILES'
        save_current_viewport_to_tab(context)

        try:
            stash_active_tab(prefs)
        except Exception as exc:
            self.report({'ERROR'}, f"Could not keep the current tab's changes, no new tab was opened: {exc}")
            return {'CANCELLED'}

        try:
            open_tab_item_in_window(prefs, tab_by_uid(prefs, add_tab(prefs)))
        except RuntimeError as exc:
            self.report({'ERROR'}, f"Could not open a new project: {exc}")
        return {'FINISHED'}


class SMART_TABS_OT_duplicate_project_tab(bpy.types.Operator):
    """Clone a project or Scene tab into a new independent tab"""
    bl_idname = "smart_tabs.duplicate_project_tab"
    bl_label = "Duplicate Tab"

    index: IntProperty(
        name="Tab Index",
        description="Index of the tab to duplicate (-1 for currently active tab)",
        default=-1,
    )

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}

        if prefs.tab_mode == 'SCENES':
            if bpy.ops.scene.new.poll():
                bpy.ops.scene.new(type='FULL_COPY')
                self.report({'INFO'}, f"Duplicated scene to '{context.window.scene.name}'.")
                return {'FINISHED'}
            return {'CANCELLED'}

        active_item, active_idx = get_active_tab_item(prefs)
        target_idx = self.index if (0 <= self.index < len(prefs.open_files)) else active_idx
        if not (0 <= target_idx < len(prefs.open_files)):
            return {'CANCELLED'}

        src_item = prefs.open_files[target_idx]
        src_uid = src_item.uid
        is_duplicating_active = bool(active_item and src_uid == active_item.uid)
        base_title = src_item.display_name or (os.path.basename(src_item.filepath) if src_item.filepath else "Untitled 1")
        dup_title = generate_duplicate_tab_name(prefs, base_title)
        if is_rendering(self):
            return {'CANCELLED'}

        save_current_viewport_to_tab(context)
        try:
            stash_active_tab(prefs)
        except Exception as exc:
            self.report({'ERROR'}, f"Could not keep the current tab's changes, nothing was duplicated: {exc}")
            return {'CANCELLED'}
        if not is_duplicating_active:
            try:
                open_tab_item_in_window(prefs, tab_by_uid(prefs, src_uid))
            except (OSError, RuntimeError) as exc:
                switch_failed()
                self.report({'ERROR'}, f"Cannot duplicate '{base_title}': {exc}")
                return {'CANCELLED'}
            prefs = get_addon_prefs()

        # The window now shows the source, and its changes are kept. Turn the window into the copy.
        src_idx = find_tab_index_by_uid(prefs, src_uid)
        new_uid = add_tab(prefs, display_name=dup_title, after=src_idx)
        new_item = tab_by_uid(prefs, new_uid)
        new_item.is_virtual_dirty = True
        copy_viewport_state(tab_by_uid(prefs, src_uid), new_item)
        self.report({'INFO'}, f"Duplicated tab as '{dup_title}'.")
        try:
            detach_window_into_tab(prefs, new_uid)
        except (OSError, RuntimeError, ValueError) as exc:
            idx = find_tab_index_by_uid(prefs, new_uid)
            if idx != -1:
                remove_tab_temp_buffer(prefs.open_files[idx])
                prefs.open_files.remove(idx)
            self.report({'ERROR'}, f"Failed to duplicate tab: {exc}")
            try:
                open_tab_item_in_window(prefs, tab_by_uid(prefs, src_uid))     # undo the changed paths
            except (OSError, RuntimeError):
                pass
            return {'CANCELLED'}
        return {'FINISHED'}


class SMART_TABS_OT_rename_project_tab(bpy.types.Operator):
    """Give a project or Scene tab a custom name"""
    bl_idname = "smart_tabs.rename_project_tab"
    bl_label = "Rename Tab"

    index: IntProperty(
        name="Tab Index",
        description="Index of the tab to rename (-1 for currently active tab)",
        default=-1,
        options={'HIDDEN', 'SKIP_SAVE'},
    )
    new_name: StringProperty(
        name="Tab Label",
        description="Custom display name for this tab (leave blank to reset to filename or Untitled)",
        default="",
        options={'SKIP_SAVE'},
    )
    lock_custom_name: BoolProperty(
        name="Keep Custom Label After Saving",
        description="Preserve this custom tab label even when the .blend project is saved to disk",
        default=False,
        options={'SKIP_SAVE'},
    )

    def invoke(self, context, event):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}

        if prefs.tab_mode == 'SCENES':
            if context.window and context.window.scene:
                self.new_name = context.window.scene.name
                return context.window_manager.invoke_props_dialog(self, width=320)
            return {'CANCELLED'}

        _active_item, active_idx = get_active_tab_item(prefs)
        target_idx = self.index if (0 <= self.index < len(prefs.open_files)) else active_idx
        if not (0 <= target_idx < len(prefs.open_files)):
            return {'CANCELLED'}

        self.index = target_idx
        item = prefs.open_files[target_idx]
        self.new_name = item.display_name or (os.path.basename(item.filepath) if item.filepath else "Untitled 1")
        self.lock_custom_name = bool(item.has_custom_label or item.filepath)
        return context.window_manager.invoke_props_dialog(self, width=340)

    def draw(self, context):
        layout = self.layout
        prefs = get_addon_prefs(context)
        col = layout.column(align=True)

        if prefs and prefs.tab_mode == 'SCENES':
            col.label(text="Enter a new name for the active Scene:", icon='SCENE_DATA')
            col.prop(self, "new_name", text="")
            return

        item = prefs.open_files[self.index] if (prefs and 0 <= self.index < len(prefs.open_files)) else None
        col.label(text="Custom Tab Label:", icon='OUTLINER_DATA_FONT')
        col.prop(self, "new_name", text="")
        col.separator()
        col.prop(self, "lock_custom_name")

        if item and item.filepath:
            sub = col.row()
            sub.enabled = False
            sub.label(text=f"File: {os.path.basename(item.filepath)}", icon='FILE_BLEND')
        else:
            sub = col.row()
            sub.enabled = False
            sub.label(text="Leave empty to reset the name.", icon='INFO')

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}

        cleaned = self.new_name.strip()

        if prefs.tab_mode == 'SCENES':
            if context.window and context.window.scene and cleaned:
                old_name = context.window.scene.name
                context.window.scene.name = cleaned
                tag_redraw_all_tab_bars(context)
                self.report({'INFO'}, f"Renamed scene '{old_name}' to '{context.window.scene.name}'.")
                return {'FINISHED'}
            return {'CANCELLED'}

        _active_item, active_idx = get_active_tab_item(prefs)
        target_idx = self.index if (0 <= self.index < len(prefs.open_files)) else active_idx
        if not (0 <= target_idx < len(prefs.open_files)):
            return {'CANCELLED'}

        item = prefs.open_files[target_idx]

        if cleaned:
            item.display_name = cleaned
            item.has_custom_label = bool(self.lock_custom_name or item.filepath)
            self.report({'INFO'}, f"Renamed tab to '{cleaned}'.")
        else:
            item.has_custom_label = False
            if item.filepath:
                item.display_name = os.path.basename(item.filepath)
            else:
                item.display_name = generate_next_untitled_name(prefs, exclude_item=item)
            self.report({'INFO'}, f"Reset tab label to '{item.display_name}'.")

        mark_prefs_dirty(context)
        tag_redraw_all_tab_bars(context)
        return {'FINISHED'}


class SMART_TABS_OT_switch_blend_tab(bpy.types.Operator):
    """Switch to this tab (right-click for more actions)"""
    bl_idname = "smart_tabs.switch_blend_tab"
    bl_label = "Switch Project Tab"

    tab_uid: StringProperty(default="")
    filepath: StringProperty(subtype='FILE_PATH', default="")

    def _resolve_target(self, prefs):
        if self.tab_uid:
            for item in prefs.open_files:
                if item.uid == self.tab_uid:
                    return item
        if self.filepath:
            norm = os.path.normpath(self.filepath)
            for item in prefs.open_files:
                if item.filepath and os.path.normpath(item.filepath) == norm:
                    return item
        return None

    def invoke(self, context, event):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}

        target_item = self._resolve_target(prefs)
        if not target_item:
            self.report({'ERROR'}, "Target tab no longer exists.")
            return {'CANCELLED'}

        if target_item.filepath and not os.path.exists(target_item.filepath) and not has_buffered_changes(target_item):
            self.report({'ERROR'}, f"File not found on disk: {target_item.filepath}")
            return {'CANCELLED'}

        return self.execute(context)

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}

        target_item = self._resolve_target(prefs)
        if not target_item:
            return {'CANCELLED'}

        if target_item.filepath and not os.path.exists(target_item.filepath) and not has_buffered_changes(target_item):
            self.report({'ERROR'}, f"File not found: {target_item.filepath}")
            return {'CANCELLED'}

        active_item, _ = get_active_tab_item(prefs)
        target_uid = target_item.uid
        if active_item and active_item.uid == target_uid:
            return {'FINISHED'}
        if is_rendering(self):
            return {'CANCELLED'}

        save_current_viewport_to_tab(context)
        try:
            stash_active_tab(prefs)
        except Exception as exc:
            self.report({'ERROR'}, f"Could not keep the current tab's changes, switch cancelled: {exc}")
            return {'CANCELLED'}

        mark_prefs_dirty(context)
        target_item = tab_by_uid(prefs, target_uid)
        name = target_item.display_name
        try:
            open_tab_item_in_window(prefs, target_item)
        except (OSError, RuntimeError, ValueError) as exc:
            switch_failed()
            self.report({'ERROR'}, f"Could not open '{name}': {str(exc).removeprefix('Error: ').strip()}")
            return {'CANCELLED'}
        return {'FINISHED'}


class SMART_TABS_OT_close_blend_tab(bpy.types.Operator):
    """Close an individual project tab (prompts to save if the tab has unsaved changes)"""
    bl_idname = "smart_tabs.close_blend_tab"
    bl_label = "Close Project Tab"

    index: IntProperty(default=-1)

    close_action: EnumProperty(
        name="Action",
        items=[
            ('SAVE_CLOSE', "Save & Close", "Save project changes before closing this tab", 'FILE_TICK', 0),
            ('DISCARD_CLOSE', "Don't Save", "Close tab and discard unsaved changes", 'TRASH', 1),
        ],
        default='SAVE_CLOSE',
        options={'SKIP_SAVE'},
    )

    def invoke(self, context, event):
        prefs = get_addon_prefs(context)
        if not prefs or not (0 <= self.index < len(prefs.open_files)):
            return {'CANCELLED'}

        target_item = prefs.open_files[self.index]
        active_item, _ = get_active_tab_item(prefs)
        is_closing_active = bool(active_item and active_item.uid == target_item.uid)
        if is_closing_active and is_rendering(self):
            return {'CANCELLED'}

        if has_unsaved_work(target_item, is_closing_active):
            self.close_action = 'SAVE_CLOSE'
            return context.window_manager.invoke_props_dialog(self, width=360)

        return self.execute(context)

    def draw(self, context):
        layout = self.layout
        prefs = get_addon_prefs(context)
        target_item = prefs.open_files[self.index] if (prefs and 0 <= self.index < len(prefs.open_files)) else None
        name = target_item.display_name if target_item else "Project"
        col = layout.column(align=True)
        col.label(text=f"'{name}' has unsaved changes.", icon='ERROR')
        col.separator()
        col.prop(self, "close_action", expand=True)

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs or not (0 <= self.index < len(prefs.open_files)):
            return {'CANCELLED'}

        target_item = prefs.open_files[self.index]
        target_uid = target_item.uid
        active_item, _ = get_active_tab_item(prefs)
        is_closing_active = bool(active_item and active_item.uid == target_uid)
        saving = has_unsaved_work(target_item, is_closing_active) and self.close_action == 'SAVE_CLOSE'
        needs_window = is_closing_active or (saving and not has_buffered_changes(target_item))
        if needs_window and is_rendering(self):
            return {'CANCELLED'}

        if saving:
            if not is_closing_active and has_buffered_changes(target_item):
                # A saved project with changes kept in the background: write them to its
                # real file without loading it.
                try:
                    write_tab_buffer_to_file(target_item)
                except (OSError, RuntimeError, ValueError) as exc:
                    self.report({'ERROR'}, f"Save failed, tab kept open: {exc}")
                    return {'CANCELLED'}
            elif not is_closing_active:
                # The background tab has to be loaded before it can be saved. Protect the
                # current tab's work first, exactly as a normal tab switch would.
                save_current_viewport_to_tab(context)
                try:
                    stash_active_tab(prefs)
                except Exception as exc:
                    self.report({'ERROR'}, f"Could not keep the current tab's changes: {exc}")
                    return {'CANCELLED'}
                try:
                    open_tab_item_in_window(prefs, tab_by_uid(prefs, target_uid))
                except (OSError, RuntimeError, ValueError) as exc:
                    switch_failed()
                    self.report({'ERROR'}, f"Could not open the tab to save it: {exc}")
                    return {'CANCELLED'}
                # Open the Save As browser only after the file load has fully finished.
                call_deferred(lambda: bpy.ops.smart_tabs.save_as_and_close_tab('INVOKE_DEFAULT', tab_uid=target_uid))
                return {'FINISHED'}

            elif target_item.filepath:
                try:
                    kept.save_painted_images()
                    save_active_tab_to_disk(prefs)
                except RuntimeError as exc:
                    self.report({'ERROR'}, f"Save failed, tab kept open: {exc}")
                    return {'CANCELLED'}
            else:
                # Untitled/duplicated tab: the close happens only if the Save As completes.
                bpy.ops.smart_tabs.save_as_and_close_tab('INVOKE_DEFAULT', tab_uid=target_uid)
                return {'FINISHED'}

        if is_closing_active:
            # Open a neighbour first: this tab is removed only after another one is in the window.
            open_neighbour_tab(prefs, target_uid)
            prefs = get_addon_prefs()

        idx = find_tab_index_by_uid(prefs, target_uid)
        if idx != -1:
            remember_closed_tab(prefs.open_files[idx])
            remove_tab_temp_buffer(prefs.open_files[idx])
            prefs.open_files.remove(idx)
        mark_prefs_dirty(context)
        return {'FINISHED'}


def open_neighbour_tab(prefs, uid):
    """Show the tab after (or before) this one, or a new Untitled project if none can be opened."""
    idx = find_tab_index_by_uid(prefs, uid)
    uids = [item.uid for item in prefs.open_files]
    failed = []
    for other in uids[idx + 1:] + uids[:idx][::-1]:
        item = tab_by_uid(prefs, other)
        name = item.display_name
        try:
            open_tab_item_in_window(prefs, item)
            break
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"[{ADDON_NAME}] could not open '{name}': {exc}")
            failed.append(name)
            prefs = get_addon_prefs()
    else:
        name = generate_next_untitled_name(prefs, exclude_item=tab_by_uid(prefs, uid))
        open_tab_item_in_window(prefs, tab_by_uid(prefs, add_tab(prefs, display_name=name)))
    if failed:
        notify("Could not open: " + ", ".join(failed[:3]), 'ERROR')


class SMART_TABS_OT_save_as_and_close_tab(bpy.types.Operator):
    """Save the active unsaved tab to a new .blend file, then close it (cancelling keeps the tab open)"""
    bl_idname = "smart_tabs.save_as_and_close_tab"
    bl_label = "Save & Close Tab"

    tab_uid: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    filepath: StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: StringProperty(default="*.blend", options={'HIDDEN'})
    check_existing: BoolProperty(default=True, options={'HIDDEN'})

    def invoke(self, context, event):
        if is_rendering(self):
            return {'CANCELLED'}
        prefs = get_addon_prefs(context)
        idx = find_tab_index_by_uid(prefs, self.tab_uid)
        name = prefs.open_files[idx].display_name if idx != -1 else ""
        for ch in '/\\:*?"<>|':
            name = name.replace(ch, "_")
        name = bpy.path.ensure_ext(name.strip() or "untitled", ".blend")

        cur = bpy.data.filepath
        if cur and not is_temp_buffer_path(cur):
            base_dir = os.path.dirname(cur)
        else:
            base_dir = os.path.expanduser("~")
        self.filepath = os.path.join(base_dir, name)
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}
        active_item, _ = get_active_tab_item(prefs)
        if not active_item or active_item.uid != self.tab_uid:
            self.report({'ERROR'}, "The tab to save is no longer the active tab; nothing was closed.")
            return {'CANCELLED'}
        if not self.filepath:
            return {'CANCELLED'}

        filepath = bpy.path.ensure_ext(self.filepath, ".blend")
        try:
            kept.save_painted_images()
            bpy.ops.wm.save_as_mainfile(filepath=filepath)
        except RuntimeError as exc:
            self.report({'ERROR'}, f"Save failed, tab kept open: {exc}")
            return {'CANCELLED'}

        # on_file_saved has re-pointed the tab at the new file (possibly merging it into an
        # existing tab for that path), so close whatever tab is active now.
        close_tab_by_uid_deferred(prefs.active_tab_uid)
        return {'FINISHED'}


class SMART_TABS_OT_discard_tab_changes(bpy.types.Operator):
    """Throw away this tab's unsaved changes and go back to the saved .blend file"""
    bl_idname = "smart_tabs.discard_tab_changes"
    bl_label = "Discard Unsaved Changes"

    index: IntProperty(default=-1)

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs or not (0 <= self.index < len(prefs.open_files)):
            return {'CANCELLED'}
        item = prefs.open_files[self.index]
        if not item.filepath or not os.path.exists(item.filepath):
            self.report({'ERROR'}, "This tab has no saved file to go back to.")
            return {'CANCELLED'}
        active_item, _ = get_active_tab_item(prefs)
        is_active = bool(active_item and active_item.uid == item.uid)
        uid, name = item.uid, item.display_name
        if is_active and is_rendering(self):
            return {'CANCELLED'}
        if is_active:
            # The kept copy goes only after the saved file has opened.
            try:
                open_saved_file(prefs, item)
            except RuntimeError as exc:
                self.report({'ERROR'}, f"The saved file can't be opened, nothing was discarded: {exc}")
                return {'CANCELLED'}
        clear_kept_copy(tab_by_uid(get_addon_prefs(), uid))
        mark_prefs_dirty(context)
        self.report({'INFO'}, f"Discarded unsaved changes in '{name}'.")
        return {'FINISHED'}


class SMART_TABS_OT_save_all_tabs(bpy.types.Operator):
    """Save every tab with unsaved changes to its .blend file. Untitled tabs need a first Save As and are skipped"""
    bl_idname = "smart_tabs.save_all_tabs"
    bl_label = "Save All Tabs"

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}
        active_item, _ = get_active_tab_item(prefs)
        active_uid = active_item.uid if active_item else ""

        saved, untitled, failed = 0, [], []
        for item in list(prefs.open_files):
            is_active = item.uid == active_uid
            if not has_unsaved_work(item, is_active):
                continue
            if not item.filepath:
                untitled.append(item.display_name)
                continue
            if is_active:
                continue
            try:
                if not has_buffered_changes(item):
                    raise OSError("its kept changes can't be found")
                write_tab_buffer_to_file(item)
                saved += 1
            except Exception as exc:
                failed.append(f"{item.display_name}: {exc}")

        if active_item and active_item.filepath and has_unsaved_work(active_item, True):
            name = active_item.display_name
            try:
                kept.save_painted_images()
                save_active_tab_to_disk(prefs)
                saved += 1
            except Exception as exc:
                failed.append(f"{name}: {exc}")

        mark_prefs_dirty(context)
        tag_redraw_all_tab_bars(context)

        if failed:
            self.report({'ERROR'}, f"Saved {saved} tab(s). Could not save: " + "; ".join(failed))
            return {'FINISHED'}
        msg = f"Saved {saved} tab(s)." if saved else "Nothing to save."
        if untitled:
            msg += f" {len(untitled)} Untitled tab(s) need Save As first: " + ", ".join(untitled[:3])
        self.report({'WARNING'} if untitled else {'INFO'}, msg)
        return {'FINISHED'}


class SMART_TABS_OT_reopen_closed_tab(bpy.types.Operator):
    """Open the most recently closed project tab again"""
    bl_idname = "smart_tabs.reopen_closed_tab"
    bl_label = "Reopen Closed Tab"

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}
        if is_rendering(self):
            return {'CANCELLED'}
        open_paths = {os.path.normcase(os.path.normpath(i.filepath)) for i in prefs.open_files if i.filepath}
        entries = load_closed_tabs()
        entry = None
        while entries:
            candidate = entries.pop()
            fp = candidate.get("filepath", "")
            if fp and os.path.exists(fp) and os.path.normcase(os.path.normpath(fp)) not in open_paths:
                entry = candidate
                break
        save_closed_tabs(entries)
        if not entry:
            self.report({'INFO'}, "No closed tabs to reopen.")
            return {'CANCELLED'}

        prefs.tab_mode = 'FILES'
        item = prefs.open_files.add()
        item.uid = uuid.uuid4().hex[:8]
        item.filepath = entry["filepath"]
        item.has_custom_label = bool(entry.get("has_custom_label"))
        item.display_name = (entry.get("display_name") if item.has_custom_label else "") or os.path.basename(entry["filepath"])
        item.is_pinned = bool(entry.get("is_pinned"))
        mark_prefs_dirty(context)
        uid = item.uid
        try:
            show_tab(prefs, uid)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, f"Could not open '{os.path.basename(entry['filepath'])}': {str(exc).removeprefix('Error: ').strip()}")
            return {'CANCELLED'}
        return {'FINISHED'}


class SMART_TABS_OT_unsaved_projects(bpy.types.Operator):
    """Projects that were not saved before Blender closed. They were kept automatically"""
    bl_idname = "smart_tabs.unsaved_projects"
    bl_label = "Unsaved Projects"

    @classmethod
    def poll(cls, context):
        return bool(_UNSAVED_PROJECTS)

    def invoke(self, context, event):
        refresh_unsaved_projects(get_addon_prefs(context))
        return context.window_manager.invoke_popup(self, width=380)

    def draw(self, context):
        layout = self.layout
        layout.label(text="Unsaved Projects", icon='RECOVER_LAST')
        if not _UNSAVED_PROJECTS:
            layout.label(text="Nothing here. Everything is saved.")
            return
        col = layout.column(align=True)
        for entry in _UNSAVED_PROJECTS[:20]:
            row = col.row(align=True)
            when = time.strftime("%d %b, %H:%M", time.localtime(entry["time"]))
            row.operator("smart_tabs.open_unsaved_project", text=f"{entry['name']}   ({when})",
                         icon='FILE_BLEND' if entry["project"] else 'FILE_NEW').path = entry["path"]
            row.operator("smart_tabs.delete_unsaved_project", text="", icon='TRASH').path = entry["path"]
        if len(_UNSAVED_PROJECTS) > 20:
            layout.label(text=f"And {len(_UNSAVED_PROJECTS) - 20} older ones")

    def execute(self, context):
        return {'FINISHED'}


class SMART_TABS_OT_open_unsaved_project(bpy.types.Operator):
    """Open this project with its unsaved changes"""
    bl_idname = "smart_tabs.open_unsaved_project"
    bl_label = "Open Unsaved Project"

    path: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs or is_rendering(self):
            return {'CANCELLED'}
        info = next((i for p, i in unclaimed_kept_copies(prefs) if is_same_path(p, self.path)), None)
        if info is None:
            refresh_unsaved_projects(prefs)
            self.report({'WARNING'}, "This project is open already, or it was saved or deleted.")
            return {'CANCELLED'}
        prefs.tab_mode = 'FILES'
        try:
            show_tab(prefs, claim_kept_copy(prefs, self.path, info, prefs.active_tab_uid))
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, f"Could not open the project: {str(exc).removeprefix('Error: ').strip()}")
            return {'CANCELLED'}
        finally:
            refresh_unsaved_projects(get_addon_prefs())
        return {'FINISHED'}


class SMART_TABS_OT_delete_unsaved_project(bpy.types.Operator):
    """Delete these unsaved changes. The saved project itself is not touched"""
    bl_idname = "smart_tabs.delete_unsaved_project"
    bl_label = "Delete Unsaved Project"

    path: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(
            self, event, title="Delete Unsaved Project", confirm_text="Delete", icon='WARNING',
            message="Delete these unsaved changes? This can't be undone.")

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if any(is_same_path(p, self.path) for p, _info in unclaimed_kept_copies(prefs)):
            kept.delete(self.path)
        refresh_unsaved_projects(prefs)
        return {'FINISHED'}


class SMART_TABS_OT_save_tab_aware(bpy.types.Operator):
    """Save active .blend project (opens Save As dialog automatically for Untitled or Duplicated tabs)"""
    bl_idname = "smart_tabs.save_tab_aware"
    bl_label = "Save Project Tab"

    def execute(self, context):
        prefs = get_addon_prefs(context)
        active_item, _ = get_active_tab_item(prefs) if prefs else (None, -1)

        if active_item and active_item.filepath and is_temp_buffer_path(bpy.data.filepath):
            save_active_tab_to_disk(prefs)
            return {'FINISHED'}
        if not bpy.data.filepath or is_temp_buffer_path(bpy.data.filepath):
            operator, call = bpy.ops.wm.save_as_mainfile, 'INVOKE_DEFAULT'
        else:
            # Like Blender's own shortcut, which also asks about changed images and newer files.
            operator, call = bpy.ops.wm.save_mainfile, 'EXEC_DEFAULT' if bpy.app.background else 'INVOKE_DEFAULT'
        options = {}
        if "show_save_modified_images_dialog" in operator.get_rna_type().properties and call == 'INVOKE_DEFAULT':
            options["show_save_modified_images_dialog"] = True
        result = operator(call, **options)
        return {'CANCELLED'} if result == {'CANCELLED'} else {'FINISHED'}


# -------------------------------------------------------------------
# Operators: Tab Context Menu, Support Utilities & Batch Actions
# -------------------------------------------------------------------

class SMART_TABS_OT_open_tabs_config_folder(bpy.types.Operator):
    """Open the folder where this extension stores sessions, the tab clipboard and unsaved tabs"""
    bl_idname = "smart_tabs.open_tabs_config_folder"
    bl_label = "Open Data Folder"

    def execute(self, context):
        cfg_dir = get_config_dir()
        bpy.ops.wm.path_open(filepath=cfg_dir)
        return {'FINISHED'}


class _BulkCloseTabsMixin:
    """Shared logic for closing several tabs at once without silently losing unsaved work.

    Subclasses implement _collect_targets(prefs) -> (target_uids, fallback_uid). If any target
    has unsaved changes, invoke() asks first; the default keeps those tabs open.
    """

    unsaved_action: EnumProperty(
        name="Unsaved Tabs",
        description="What to do with tabs that have unsaved changes",
        items=[
            ('KEEP', "Keep Unsaved Tabs Open", "Close only tabs without unsaved changes", 'LOCKED', 0),
            ('DISCARD', "Discard Unsaved Changes", "Close every tab and permanently lose unsaved changes", 'TRASH', 1),
        ],
        default='KEEP',
        options={'SKIP_SAVE'},
    )

    def _collect_targets(self, prefs):
        raise NotImplementedError

    def _dirty_targets(self, prefs, target_uids):
        active_item, _ = get_active_tab_item(prefs)
        active_uid = active_item.uid if active_item else ""
        return [
            item for item in prefs.open_files
            if item.uid in target_uids and has_unsaved_work(item, item.uid == active_uid)
        ]

    def invoke(self, context, event):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}
        target_uids, _fallback = self._collect_targets(prefs)
        if self._dirty_targets(prefs, target_uids):
            self.unsaved_action = 'KEEP'
            return context.window_manager.invoke_props_dialog(self, width=380)
        return self.execute(context)

    def draw(self, context):
        prefs = get_addon_prefs(context)
        layout = self.layout
        col = layout.column(align=True)
        if prefs:
            target_uids, _fallback = self._collect_targets(prefs)
            dirty = self._dirty_targets(prefs, target_uids)
            col.label(text=f"{len(dirty)} tab(s) have unsaved changes:", icon='ERROR')
            for item in dirty[:8]:
                col.label(text=f"    {item.display_name}")
            if len(dirty) > 8:
                col.label(text=f"    ...and {len(dirty) - 8} more")
        col.separator()
        col.prop(self, "unsaved_action", expand=True)

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}

        target_uids, fallback_uid = self._collect_targets(prefs)
        if target_uids is None:
            return {'CANCELLED'}

        kept_dirty = 0
        if self.unsaved_action != 'DISCARD':
            dirty_uids = {item.uid for item in self._dirty_targets(prefs, target_uids)}
            kept_dirty = len(dirty_uids)
            target_uids = target_uids - dirty_uids

        active_item, _ = get_active_tab_item(prefs)
        active_uid = active_item.uid if active_item else ""

        if active_uid and active_uid in target_uids:
            fallback = tab_by_uid(prefs, fallback_uid)
            if not fallback:
                return {'CANCELLED'}
            try:
                open_tab_item_in_window(prefs, fallback)
            except (OSError, RuntimeError, ValueError) as exc:
                self.report({'ERROR'}, f"Could not open the tab to keep, nothing was closed: {exc}")
                return {'CANCELLED'}
            prefs = get_addon_prefs()

        removed = 0
        for idx in range(len(prefs.open_files) - 1, -1, -1):
            item = prefs.open_files[idx]
            if item.uid in target_uids:
                remember_closed_tab(item)
                remove_tab_temp_buffer(item)
                prefs.open_files.remove(idx)
                removed += 1

        if removed:
            mark_prefs_dirty(context)

        msg = f"Closed {removed} tab(s)."
        if kept_dirty:
            msg += f" Kept {kept_dirty} tab(s) with unsaved changes."
        self.report({'INFO'}, msg)
        return {'FINISHED'}


class SMART_TABS_OT_close_other_tabs(_BulkCloseTabsMixin, bpy.types.Operator):
    """Close all unpinned project tabs except the specified tab"""
    bl_idname = "smart_tabs.close_other_tabs"
    bl_label = "Close Other Tabs"

    index: IntProperty(default=-1)

    def _collect_targets(self, prefs):
        _active_item, active_idx = get_active_tab_item(prefs)
        keep_idx = self.index if (0 <= self.index < len(prefs.open_files)) else active_idx
        if not (0 <= keep_idx < len(prefs.open_files)):
            return None, ""
        keep_uid = prefs.open_files[keep_idx].uid
        targets = {item.uid for item in prefs.open_files if item.uid != keep_uid and not item.is_pinned}
        return targets, keep_uid


class SMART_TABS_OT_close_tabs_to_right(_BulkCloseTabsMixin, bpy.types.Operator):
    """Close all unpinned project tabs to the right of the specified tab"""
    bl_idname = "smart_tabs.close_tabs_to_right"
    bl_label = "Close Tabs to the Right"

    index: IntProperty(default=-1)

    def _collect_targets(self, prefs):
        _active_item, active_idx = get_active_tab_item(prefs)
        pivot_idx = self.index if (0 <= self.index < len(prefs.open_files)) else active_idx
        if not (0 <= pivot_idx < len(prefs.open_files)):
            return None, ""
        pivot_uid = prefs.open_files[pivot_idx].uid
        targets = {
            item.uid for idx, item in enumerate(prefs.open_files)
            if idx > pivot_idx and not item.is_pinned
        }
        return targets, pivot_uid


class SMART_TABS_OT_copy_tab_filepath(bpy.types.Operator):
    """Copy the full .blend file path of this tab to the system clipboard"""
    bl_idname = "smart_tabs.copy_tab_filepath"
    bl_label = "Copy File Path"

    index: IntProperty(default=-1)

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}

        _active_item, active_idx = get_active_tab_item(prefs)
        target_idx = self.index if (0 <= self.index < len(prefs.open_files)) else active_idx
        if not (0 <= target_idx < len(prefs.open_files)):
            return {'CANCELLED'}

        item = prefs.open_files[target_idx]
        if not item.filepath:
            self.report({'WARNING'}, f"'{item.display_name}' has not been saved to disk yet.")
            return {'CANCELLED'}

        norm_path = os.path.normpath(item.filepath)
        context.window_manager.clipboard = norm_path
        self.report({'INFO'}, f"Copied path: {norm_path}")
        return {'FINISHED'}


class SMART_TABS_OT_open_tab_folder(bpy.types.Operator):
    """Open the folder containing this tab's .blend file in the system file browser"""
    bl_idname = "smart_tabs.open_tab_folder"
    bl_label = "Open Containing Folder"

    index: IntProperty(default=-1)

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}

        _active_item, active_idx = get_active_tab_item(prefs)
        target_idx = self.index if (0 <= self.index < len(prefs.open_files)) else active_idx
        if not (0 <= target_idx < len(prefs.open_files)):
            return {'CANCELLED'}

        item = prefs.open_files[target_idx]
        if not item.filepath or not os.path.exists(item.filepath):
            self.report({'WARNING'}, f"'{item.display_name}' is not saved on disk yet.")
            return {'CANCELLED'}

        folder_path = os.path.dirname(os.path.normpath(item.filepath))
        bpy.ops.wm.path_open(filepath=folder_path)
        return {'FINISHED'}


def draw_tab_context_menu_items(layout, prefs, tab_index):
    """Populate a menu layout with context actions for a specific tab index."""
    if not prefs or not (0 <= tab_index < len(prefs.open_files)):
        return

    layout.operator_context = 'INVOKE_DEFAULT'

    item = prefs.open_files[tab_index]
    total = len(prefs.open_files)

    ren_op = layout.operator("smart_tabs.rename_project_tab", text="Rename Tab...", icon='OUTLINER_DATA_FONT')
    ren_op.index = tab_index

    dup_op = layout.operator("smart_tabs.duplicate_project_tab", text="Duplicate Tab", icon='DUPLICATE')
    dup_op.index = tab_index

    pin_label = "Unpin Tab" if item.is_pinned else "Pin Tab"
    pin_icon = 'UNPINNED' if item.is_pinned else 'PINNED'
    pin_op = layout.operator("smart_tabs.toggle_pin_blend_tab", text=pin_label, icon=pin_icon)
    pin_op.index = tab_index

    layout.separator()

    row_left = layout.row()
    row_left.enabled = (tab_index > 0)
    left_op = row_left.operator("smart_tabs.move_blend_tab", text="Move Tab Left", icon='TRIA_LEFT')
    left_op.index = tab_index
    left_op.direction = -1

    row_right = layout.row()
    row_right.enabled = (tab_index < total - 1)
    right_op = row_right.operator("smart_tabs.move_blend_tab", text="Move Tab Right", icon='TRIA_RIGHT')
    right_op.index = tab_index
    right_op.direction = 1

    layout.separator()

    row_path = layout.row()
    row_path.enabled = bool(item.filepath)
    copy_path_op = row_path.operator("smart_tabs.copy_tab_filepath", text="Copy File Path", icon='COPYDOWN')
    copy_path_op.index = tab_index

    row_folder = layout.row()
    row_folder.enabled = bool(item.filepath and os.path.exists(item.filepath))
    folder_op = row_folder.operator("smart_tabs.open_tab_folder", text="Open Containing Folder", icon='FILE_FOLDER')
    folder_op.index = tab_index

    active_item, _ = get_active_tab_item(prefs)
    is_active = bool(active_item and active_item.uid == item.uid)
    row_discard = layout.row()
    row_discard.enabled = bool(item.filepath and is_tab_item_dirty(item, is_active))
    discard_op = row_discard.operator("smart_tabs.discard_tab_changes", text="Discard Unsaved Changes", icon='LOOP_BACK')
    discard_op.index = tab_index

    layout.separator()

    other_op = layout.operator("smart_tabs.close_other_tabs", text="Close Other Tabs", icon='PANEL_CLOSE')
    other_op.index = tab_index

    right_close_row = layout.row()
    right_close_row.enabled = (tab_index < total - 1)
    close_right_op = right_close_row.operator("smart_tabs.close_tabs_to_right", text="Close Tabs to the Right", icon='TRIA_RIGHT_BAR')
    close_right_op.index = tab_index

    layout.operator("smart_tabs.close_unpinned_tabs", text="Close Unpinned Inactive Tabs", icon='BRUSH_DATA')

    layout.separator()
    close_op = layout.operator("smart_tabs.close_blend_tab", text="Close Tab", icon='X')
    close_op.index = tab_index


class SMART_TABS_OT_tab_context_menu(bpy.types.Operator):
    """Open the Project Tab Context Menu for this tab"""
    bl_idname = "smart_tabs.tab_context_menu"
    bl_label = "Tab Context Menu"

    index: IntProperty(default=-1)

    def invoke(self, context, event):
        return self.execute(context)

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}

        _active_item, active_idx = get_active_tab_item(prefs)
        target_idx = self.index if (0 <= self.index < len(prefs.open_files)) else active_idx
        if not (0 <= target_idx < len(prefs.open_files)):
            return {'CANCELLED'}

        tab_title = prefs.open_files[target_idx].display_name or "Project Tab"

        def draw_popup(menu_self, _menu_context):
            draw_tab_context_menu_items(menu_self.layout, prefs, target_idx)

        context.window_manager.popup_menu(draw_popup, title=f"Tab: {tab_title}", icon='FILE_BLEND')
        return {'FINISHED'}


def draw_button_context_menu_tab_actions(self, context):
    """Inject Project Tab Context Menu options when right-clicking any project tab button."""
    button_op = getattr(context, "button_operator", None)
    if not button_op:
        return

    prefs = get_addon_prefs(context)
    if not prefs or prefs.tab_mode != 'FILES':
        return

    tab_idx = -1
    if isinstance(button_op, SMART_TABS_OT_switch_blend_tab):
        tab_idx = find_tab_index_by_uid(prefs, getattr(button_op, "tab_uid", ""))
    elif isinstance(
        button_op,
        (
            SMART_TABS_OT_close_blend_tab,
            SMART_TABS_OT_toggle_pin_blend_tab,
            SMART_TABS_OT_tab_context_menu,
            SMART_TABS_OT_rename_project_tab,
            SMART_TABS_OT_duplicate_project_tab,
        ),
    ):
        idx_val = getattr(button_op, "index", -1)
        if 0 <= idx_val < len(prefs.open_files):
            tab_idx = idx_val

    if tab_idx == -1:
        return

    layout = self.layout
    layout.separator()
    item = prefs.open_files[tab_idx]
    layout.label(text=f"Tab: {item.display_name}", icon='FILE_BLEND')
    draw_tab_context_menu_items(layout, prefs, tab_idx)
    layout.separator()


# -------------------------------------------------------------------
# Operators: Search & Tab Cycling
# -------------------------------------------------------------------

def get_searchable_tabs_items(self, context):
    """Build dynamic Enum items for the Quick Search popup with global caching."""
    global _SEARCH_ENUM_CACHE
    _SEARCH_ENUM_CACHE.clear()

    prefs = get_addon_prefs(context)
    if not prefs:
        _SEARCH_ENUM_CACHE.append(('NONE', "No Open Tabs", "", 'INFO', 0))
        return _SEARCH_ENUM_CACHE

    if prefs.tab_mode == 'FILES':
        active_item, _ = get_active_tab_item(prefs)
        for idx, item in enumerate(prefs.open_files):
            is_act = bool(active_item and active_item.uid == item.uid)
            dirty_star = "*" if is_tab_item_dirty(item, is_act) else ""
            pin_prefix = "[Pinned] " if item.is_pinned else ""
            desc = item.filepath if item.filepath else "Unsaved Project Tab"
            _SEARCH_ENUM_CACHE.append(
                (item.uid, f"{pin_prefix}{item.display_name}{dirty_star}", desc, 'FILE_BLEND', idx)
            )
    else:
        for idx, scene in enumerate(bpy.data.scenes):
            _SEARCH_ENUM_CACHE.append(
                (scene.name, f"Scene: {scene.name}", f"Switch to {scene.name}", 'SCENE_DATA', idx)
            )

    if not _SEARCH_ENUM_CACHE:
        _SEARCH_ENUM_CACHE.append(('NONE', "No Open Tabs", "", 'INFO', 0))
    return _SEARCH_ENUM_CACHE


class SMART_TABS_OT_search_tabs_popup(bpy.types.Operator):
    """Search and switch to any open tab"""
    bl_idname = "smart_tabs.search_tabs_popup"
    bl_label = "Switch Project Tab..."
    bl_property = "target_tab"

    target_tab: EnumProperty(
        name="Open Projects",
        items=get_searchable_tabs_items,
    )

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        if not self.target_tab or self.target_tab == 'NONE':
            return {'CANCELLED'}

        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}

        if prefs.tab_mode == 'FILES':
            if is_rendering(self):
                return {'CANCELLED'}
            bpy.ops.smart_tabs.switch_blend_tab('INVOKE_DEFAULT', tab_uid=self.target_tab)
        else:
            bpy.ops.smart_tabs.switch_scene_tab(scene_name=self.target_tab)
        return {'FINISHED'}


class SMART_TABS_OT_cycle_tabs(bpy.types.Operator):
    """Cycle forward or backward through open project or Scene tabs"""
    bl_idname = "smart_tabs.cycle_tabs"
    bl_label = "Cycle Project/Scene Tabs"

    delta: IntProperty(
        name="Direction",
        description="1 for Next Tab, -1 for Previous Tab",
        default=1,
    )

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}

        if prefs.tab_mode == 'FILES':
            total = len(prefs.open_files)
            if total <= 1:
                return {'FINISHED'}
            if is_rendering(self):
                return {'CANCELLED'}

            _active_item, idx = get_active_tab_item(prefs)
            if idx == -1:
                idx = -1 if self.delta > 0 else 0
            missing = []
            for _step in range(total):
                idx = (idx + self.delta) % total
                item = prefs.open_files[idx]
                if item.uid == prefs.active_tab_uid:
                    break
                if item.filepath and not os.path.exists(item.filepath) and not has_buffered_changes(item):
                    missing.append(item.display_name)
                    continue
                try:
                    result = bpy.ops.smart_tabs.switch_blend_tab('INVOKE_DEFAULT', tab_uid=item.uid)
                except RuntimeError as exc:
                    self.report({'ERROR'}, str(exc).removeprefix("Error: ").strip())
                    return {'CANCELLED'}
                if missing:
                    notify("Skipped, file not found: " + ", ".join(missing[:3]))
                return {'FINISHED'} if result == {'FINISHED'} else {'CANCELLED'}
            if missing:
                self.report({'WARNING'}, "No other tab can be opened, files not found: " + ", ".join(missing[:3]))
            return {'CANCELLED'}

        elif prefs.tab_mode == 'SCENES':
            scenes = list(bpy.data.scenes)
            if len(scenes) <= 1:
                return {'FINISHED'}

            active_scene = context.window.scene
            current_idx = scenes.index(active_scene) if active_scene in scenes else 0
            next_idx = (current_idx + self.delta) % len(scenes)
            context.window.scene = scenes[next_idx]
            return {'FINISHED'}

        return {'CANCELLED'}


# -------------------------------------------------------------------
# Operators: Tab Management (Open, Pin, Reorder, Clean, Sessions)
# -------------------------------------------------------------------

class SMART_TABS_OT_add_blend_tab(bpy.types.Operator):
    """Open an existing .blend file in a new project tab"""
    bl_idname = "smart_tabs.add_blend_tab"
    bl_label = "Open Project in New Tab..."

    filepath: StringProperty(subtype='FILE_PATH')
    filter_glob: StringProperty(default="*.blend", options={'HIDDEN'})
    switch_immediately: BoolProperty(
        name="Switch to File Immediately",
        default=True,
    )

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs or not self.filepath:
            return {'CANCELLED'}
        if self.switch_immediately and is_rendering(self):
            return {'CANCELLED'}

        if self.switch_immediately:
            try:
                open_project_in_tab(prefs, self.filepath)
            except (OSError, RuntimeError, ValueError) as exc:
                self.report({'ERROR'}, f"Could not open '{os.path.basename(self.filepath)}': {str(exc).removeprefix('Error: ').strip()}")
                return {'CANCELLED'}
            return {'FINISHED'}

        prefs.tab_mode = 'FILES'
        norm_target = os.path.normpath(self.filepath)
        target_item = None

        for item in prefs.open_files:
            if item.filepath and os.path.normpath(item.filepath) == norm_target:
                target_item = item
                break

        if not target_item:
            target_item = prefs.open_files.add()
            target_item.uid = uuid.uuid4().hex[:8]
            target_item.filepath = self.filepath
            target_item.display_name = os.path.basename(self.filepath)
            target_item.has_custom_label = False
            mark_prefs_dirty(context)

        return {'FINISHED'}


class SMART_TABS_OT_toggle_pin_blend_tab(bpy.types.Operator):
    """Toggle pin lock on a project tab to protect it from bulk closing"""
    bl_idname = "smart_tabs.toggle_pin_blend_tab"
    bl_label = "Pin / Unpin Project Tab"

    index: IntProperty()

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if prefs and 0 <= self.index < len(prefs.open_files):
            item = prefs.open_files[self.index]
            item.is_pinned = not item.is_pinned
            mark_prefs_dirty(context)
        return {'FINISHED'}


class SMART_TABS_OT_move_blend_tab(bpy.types.Operator):
    """Reorder a project tab left/up or right/down in the tab bar"""
    bl_idname = "smart_tabs.move_blend_tab"
    bl_label = "Move Project Tab"

    index: IntProperty()
    direction: IntProperty(default=-1)

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}
        new_index = self.index + self.direction
        if 0 <= self.index < len(prefs.open_files) and 0 <= new_index < len(prefs.open_files):
            prefs.open_files.move(self.index, new_index)
            mark_prefs_dirty(context)
        return {'FINISHED'}


class SMART_TABS_OT_close_unpinned_tabs(_BulkCloseTabsMixin, bpy.types.Operator):
    """Close all unpinned inactive tabs"""
    bl_idname = "smart_tabs.close_unpinned_tabs"
    bl_label = "Close Other Unpinned Tabs"

    def _collect_targets(self, prefs):
        active_item, _ = get_active_tab_item(prefs)
        active_uid = active_item.uid if active_item else ""
        targets = {item.uid for item in prefs.open_files if not item.is_pinned and item.uid != active_uid}
        return targets, active_uid


class SMART_TABS_OT_clean_missing_tabs(bpy.types.Operator):
    """Remove tabs whose .blend file no longer exists. The open tab and tabs with unsaved changes stay"""
    bl_idname = "smart_tabs.clean_missing_tabs"
    bl_label = "Clean Missing File Tabs"

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}

        active_item, _ = get_active_tab_item(prefs)
        active_uid = active_item.uid if active_item else ""
        removed = stayed = 0
        for idx in range(len(prefs.open_files) - 1, -1, -1):
            item = prefs.open_files[idx]
            if item.filepath and not os.path.exists(item.filepath):
                if item.uid == active_uid or item.is_virtual_dirty:
                    stayed += 1
                    continue
                prefs.open_files.remove(idx)
                removed += 1

        if removed:
            mark_prefs_dirty(context)
        msg = f"Removed {removed} missing file tab(s)."
        if stayed:
            msg += f" {stayed} stayed because they are open or have unsaved changes."
        self.report({'INFO'}, msg)
        return {'FINISHED'}


class SMART_TABS_OT_save_tab_session(bpy.types.Operator):
    """Save the current list of open .blend tabs as a named session preset"""
    bl_idname = "smart_tabs.save_tab_session"
    bl_label = "Save Tab Session"

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs:
            return {'CANCELLED'}

        session_name = prefs.session_name_input.strip()
        if not session_name:
            self.report({'WARNING'}, "Enter a session name first.")
            return {'CANCELLED'}

        saved_items = [
            {
                "filepath": item.filepath,
                "display_name": item.display_name,
                "has_custom_label": item.has_custom_label,
                "is_pinned": item.is_pinned,
            }
            for item in prefs.open_files
            if item.filepath
        ]
        if not saved_items:
            self.report({'WARNING'}, "Save your projects to disk before saving a session.")
            return {'CANCELLED'}

        try:
            try:
                data = read_sessions()
            except ValueError:      # damaged: keep it for a repair and start a new file
                os.replace(get_sessions_filepath(), get_sessions_filepath() + ".damaged")
                data = {}
            data[session_name] = saved_items
            write_sessions(data)
        except Exception as exc:
            self.report({'ERROR'}, f"Failed to save session: {exc}")
            return {'CANCELLED'}

        self.report({'INFO'}, f"Saved session '{session_name}' ({len(saved_items)} projects).")
        return {'FINISHED'}


class SMART_TABS_OT_load_tab_session(bpy.types.Operator):
    """Load a saved group of .blend project tabs"""
    bl_idname = "smart_tabs.load_tab_session"
    bl_label = "Load Tab Session"

    replace_current: BoolProperty(
        name="Replace Current Tabs",
        default=True,
    )

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs or prefs.selected_session == 'NONE':
            self.report({'WARNING'}, "No saved session selected.")
            return {'CANCELLED'}

        try:
            entries = read_sessions().get(prefs.selected_session, [])
        except Exception as exc:
            self.report({'ERROR'}, f"Could not read sessions file: {exc}")
            return {'CANCELLED'}
        if not entries:
            self.report({'WARNING'}, "This session has no projects. Your tabs stay as they are.")
            return {'CANCELLED'}
        if self.replace_current:
            # Replace saved project tabs only. Keep the active tab (it is still open in the
            # window) and any Untitled/duplicated tab, whose work exists only in its buffer.
            active_item, _ = get_active_tab_item(prefs)
            active_uid = active_item.uid if active_item else ""
            for idx in range(len(prefs.open_files) - 1, -1, -1):
                item = prefs.open_files[idx]
                if item.filepath and item.uid != active_uid and not item.is_virtual_dirty:
                    prefs.open_files.remove(idx)

        existing_paths = {os.path.normpath(i.filepath) for i in prefs.open_files if i.filepath}
        added = 0
        for entry in entries:
            fp = entry.get("filepath", "")
            if fp and os.path.normpath(fp) not in existing_paths:
                item = prefs.open_files.add()
                item.uid = uuid.uuid4().hex[:8]
                item.filepath = fp
                custom_lbl = entry.get("display_name", "")
                has_custom = bool(entry.get("has_custom_label", False))
                item.has_custom_label = has_custom
                item.display_name = custom_lbl if (has_custom and custom_lbl) else os.path.basename(fp)
                item.is_pinned = bool(entry.get("is_pinned", False))
                existing_paths.add(os.path.normpath(fp))
                added += 1

        mark_prefs_dirty(context)
        self.report({'INFO'}, f"Loaded {added} tab(s) from session '{prefs.selected_session}'.")
        return {'FINISHED'}


class SMART_TABS_OT_delete_tab_session(bpy.types.Operator):
    """Delete the selected saved tab session preset"""
    bl_idname = "smart_tabs.delete_tab_session"
    bl_label = "Delete Saved Session"

    def invoke(self, context, event):
        prefs = get_addon_prefs(context)
        if not prefs or prefs.selected_session == 'NONE':
            self.report({'WARNING'}, "No saved session selected.")
            return {'CANCELLED'}
        return context.window_manager.invoke_confirm(
            self, event, title="Delete Session", confirm_text="Delete", icon='WARNING',
            message=f"Delete the session '{prefs.selected_session}'? Its projects are not deleted.")

    def execute(self, context):
        prefs = get_addon_prefs(context)
        if not prefs or prefs.selected_session == 'NONE':
            return {'CANCELLED'}
        removed_name = prefs.selected_session
        try:
            data = read_sessions()
            data.pop(removed_name, None)
            write_sessions(data)
        except Exception as exc:
            self.report({'ERROR'}, f"Failed to delete session: {exc}")
            return {'CANCELLED'}
        self.report({'INFO'}, f"Deleted session '{removed_name}'.")
        return {'FINISHED'}


class SMART_TABS_OT_switch_scene_tab(bpy.types.Operator):
    """Switch active Scene in the current window"""
    bl_idname = "smart_tabs.switch_scene_tab"
    bl_label = "Switch Scene Tab"

    scene_name: StringProperty()

    def execute(self, context):
        target_scene = bpy.data.scenes.get(self.scene_name)
        if target_scene:
            context.window.scene = target_scene
            return {'FINISHED'}
        return {'CANCELLED'}


# -------------------------------------------------------------------
# Automatic Tab Synchronization Handlers
# -------------------------------------------------------------------

def ensure_initial_tab_exists():
    """Start with one tab: the file Blender was opened with, or a new project.

    When the add-on is updated or switched on in a running Blender, the tabs stay as they are.
    """
    global _STARTED
    prefs = get_addon_prefs(bpy.context)
    if not prefs:
        return None
    _STARTED = True
    try:
        if remap_legacy_buffer_paths(prefs):
            mark_prefs_dirty(bpy.context)
        # Forget kept copies that are really gone, but not while their drive is unplugged. An
        # Untitled tab without one never held any work.
        for idx in range(len(prefs.open_files) - 1, -1, -1):
            item = prefs.open_files[idx]
            if has_kept_copy(item) or is_kept_folder_missing(item):
                continue
            item.temp_filepath = ""
            item.is_virtual_dirty = False
        if _AT_LAUNCH:
            start_with_clean_tabs(prefs)
            refresh_unsaved_projects(prefs)
        else:
            recover_kept_copies(prefs)
    except Exception as exc:
        print(f"[{ADDON_NAME}] could not look for unsaved work: {exc}")
    if handover.ACTIVE and not bpy.app.background:
        kept.hold_lock()
        if not bpy.app.timers.is_registered(look_for_sent_files):
            bpy.app.timers.register(look_for_sent_files, first_interval=handover.LOOK_EVERY, persistent=True)

    current_fp = bpy.data.filepath
    if current_fp:
        show_loaded_file(prefs, current_fp, at_start=True)
        return None

    for idx in range(len(prefs.open_files) - 1, -1, -1):
        item = prefs.open_files[idx]
        if not item.filepath and not item.temp_filepath:
            prefs.open_files.remove(idx)
    prefs.active_tab_uid = add_tab(prefs)
    return None


def show_loaded_file(prefs, path, at_start=False, recovered=False):
    """Make the tab of the file in the window the active one, without losing its kept changes."""
    global _UNSAVED_WINDOW
    if is_temp_buffer_path(path):
        # A kept copy was opened as a normal file: open it again as the project it belongs to.
        item = next((i for i in prefs.open_files if is_same_path(i.temp_filepath, path)), None)
        if not item:
            item = tab_by_uid(prefs, add_tab(prefs, display_name=f"{os.path.splitext(os.path.basename(path))[0]} (Recovered)"))
            item.temp_filepath = path
            item.is_virtual_dirty = True
        prefs.active_tab_uid = item.uid
        open_kept_changes_deferred(item.uid, "")
        return

    item = next((i for i in prefs.open_files if is_same_path(i.filepath, path)), None)
    if not item:
        active, _ = get_active_tab_item(prefs)
        if not at_start and active and not active.filepath and not active.is_virtual_dirty and not active.temp_filepath:
            item = active       # an empty Untitled tab: use it
            item.filepath = path
            if not (item.has_custom_label and item.display_name):
                item.display_name = os.path.basename(path)
        else:
            item = tab_by_uid(prefs, add_tab(prefs, path))
        mark_prefs_dirty(bpy.context)
    elif item.temp_filepath or item.is_virtual_dirty:
        if not item.temp_filepath or not (has_kept_copy(item) or is_kept_folder_missing(item)):
            item.temp_filepath = ""
            item.is_virtual_dirty = False
        elif (recovered or is_kept_folder_missing(item) or is_copy_outdated(item)
                or (not at_start and prefs.active_tab_uid == item.uid)
                or (at_start and not _LOADED_AT_START and bpy.data.is_dirty)):
            # The window shows another version on purpose (File > Revert, a recovered file, or a
            # project that was saved again elsewhere), or it was edited before the add-on was
            # switched on: the kept changes get a tab of their own.
            uid = item.uid
            split_kept_copy(prefs, item, "kept changes")
            item = tab_by_uid(prefs, uid)
            notify(f"The kept changes of '{item.display_name}' are now in the tab next to it.")
        else:
            open_kept_changes_deferred(item.uid, f"'{item.display_name}' has unsaved changes. They are shown now.")
        mark_prefs_dirty(bpy.context)
    if recovered:
        _UNSAVED_WINDOW = True
    prefs.active_tab_uid = item.uid
    tell_about_unsaved_changes(path)


def open_kept_changes_deferred(uid, message):
    """Load a tab's kept copy right after the user opened the file it belongs to."""
    def _open():
        prefs = get_addon_prefs(bpy.context)
        item = tab_by_uid(prefs, uid)
        if not item or prefs.active_tab_uid != uid:
            return
        try:
            open_tab_item_in_window(prefs, item)
            if message:
                notify(message)
        except (OSError, RuntimeError, ValueError) as exc:
            # The window shows the saved file, so the kept changes must not stay in this tab.
            prefs = get_addon_prefs(bpy.context)
            item = tab_by_uid(prefs, uid)
            if item and item.filepath and item.temp_filepath:
                split_kept_copy(prefs, item, "kept changes")
            notify(f"The kept changes could not be opened: {exc}", 'ERROR')
    call_deferred(_open, delay=0.02)


@persistent
def on_file_loaded(loaded_path=None, _unused=None):
    """Sync tab strip whenever a .blend file or new scene is opened."""
    global _LAST_LOAD_UI, _UNSAVED_WINDOW, _PACKED_IMAGES, _LOADED_AT_START
    _UNSAVED_WINDOW = False
    _PACKED_IMAGES = []
    prefs = get_addon_prefs(bpy.context)
    if not prefs:
        return
    if prefs.remember_viewport_state and (_OPENING_UID or bpy.data.filepath):
        bpy.app.timers.register(restore_viewport_from_active_tab, first_interval=0.05)
    if _OPENING_UID:
        prefs.active_tab_uid = _OPENING_UID
        return
    _LAST_LOAD_UI = None
    if not _STARTED and not bpy.app.background:
        _LOADED_AT_START = True
        return      # ensure_initial_tab_exists does this once the start-up is finished

    current_fp = bpy.data.filepath
    if current_fp:
        recovered = isinstance(loaded_path, str) and bool(loaded_path) and not is_same_path(loaded_path, current_fp)
        show_loaded_file(prefs, current_fp, recovered=recovered)
        return

    active_item, _ = get_active_tab_item(prefs)
    if active_item and not active_item.filepath and not active_item.temp_filepath:
        active_item.is_virtual_dirty = False        # Blender has asked about its changes already
    else:
        prefs.active_tab_uid = add_tab(prefs)


@persistent
def on_before_save(_path=None, _unused=None):
    global _DIRTY_BEFORE_SAVE
    _DIRTY_BEFORE_SAVE = bpy.data.is_dirty or _UNSAVED_WINDOW


@persistent
def on_file_saved(saved_path=None, _unused=None):
    """Keep the tab bar in step with saves. Kept light, because Ctrl+S is pressed constantly.

    A normal save of the file the active tab already shows changes nothing, so it returns at
    once. Only Save As, saving an Untitled tab, or saving kept changes updates the tabs.
    Viewport state is stored on tab switch, not here.
    """
    global _UNSAVED_WINDOW
    if _INTERNAL_SAVE_DEPTH:
        # The add-on wrote a kept copy or a version; the tabs are unchanged.
        return
    current_fp = bpy.data.filepath
    if isinstance(saved_path, str) and saved_path != current_fp and not is_same_path(saved_path, current_fp):
        # Save Copy or Save Startup File: the project itself was not saved.
        if _DIRTY_BEFORE_SAVE:
            stay_marked_as_changed()
        return
    if not current_fp:
        return
    _UNSAVED_WINDOW = False

    prefs = get_addon_prefs(bpy.context)
    if not prefs:
        return

    active_item, _ = get_active_tab_item(prefs)
    if (active_item and active_item.filepath and not active_item.temp_filepath
            and not active_item.is_virtual_dirty and active_item.filepath == current_fp):
        return

    if is_temp_buffer_path(current_fp):
        # The window shows a hidden file under its own path, for example one opened by hand.
        # Save the real project right away: when Blender quits there is no later.
        if active_item and active_item.filepath and not is_temp_buffer_path(active_item.filepath):
            bpy.ops.wm.save_as_mainfile(filepath=active_item.filepath, relative_remap=True)
        elif active_item:
            uid = active_item.uid
            if not has_kept_copy(active_item):
                active_item.temp_filepath = current_fp
            active_item.is_virtual_dirty = True
            mark_prefs_dirty(bpy.context)

            def _ask():
                if get_addon_prefs(bpy.context).active_tab_uid == uid:
                    bpy.ops.wm.save_as_mainfile('INVOKE_DEFAULT')
            call_deferred(_ask)
        return

    # Removing a tab moves the others, so look the tab up again by its uid afterwards.
    target = next((i for i in prefs.open_files if is_same_path(i.filepath, current_fp)), None)
    if target and active_item and active_item.uid != target.uid and not active_item.filepath:
        target_uid = target.uid
        if active_item.has_custom_label and active_item.display_name:
            target.display_name = active_item.display_name
            target.has_custom_label = True
        remove_tab_temp_buffer(active_item)
        prefs.open_files.remove(find_tab_index_by_uid(prefs, active_item.uid))
        target = tab_by_uid(prefs, target_uid)
    if not target:
        target = active_item or tab_by_uid(prefs, add_tab(prefs, current_fp))
        target.filepath = current_fp

    clear_kept_copy(target)
    if not (target.has_custom_label and target.display_name):
        target.display_name = os.path.basename(current_fp)
    prefs.active_tab_uid = target.uid
    mark_prefs_dirty(bpy.context)


# -------------------------------------------------------------------
# UI: Project Tab Strip, Menu, N-Panel, & About/Support Sub-Panel
# -------------------------------------------------------------------

class VIEW3D_MT_smart_tabs_menu(bpy.types.Menu):
    """Smart Tabs dropdown menu"""
    bl_label = "Smart Tabs"
    bl_idname = "VIEW3D_MT_smart_tabs_menu"

    def draw(self, context):
        layout = self.layout
        layout.operator_context = 'INVOKE_DEFAULT'
        prefs = get_addon_prefs(context)

        layout.operator("smart_tabs.new_project_tab", text="New Tab", icon='FILE_NEW')
        dup_op = layout.operator("smart_tabs.duplicate_project_tab", text="Duplicate Tab", icon='DUPLICATE')
        dup_op.index = -1
        ren_op = layout.operator("smart_tabs.rename_project_tab", text="Rename Tab...", icon='OUTLINER_DATA_FONT')
        ren_op.index = -1
        layout.operator("smart_tabs.add_blend_tab", text="Open in New Tab...", icon='FILE_FOLDER')
        layout.operator("smart_tabs.search_tabs_popup", text="Search Tabs...", icon='VIEWZOOM')
        row = layout.row()
        row.enabled = bool(load_closed_tabs())
        row.operator("smart_tabs.reopen_closed_tab", text="Reopen Closed Tab", icon='LOOP_BACK')
        layout.operator("smart_tabs.unsaved_projects", text="Unsaved Projects...", icon='RECOVER_LAST')
        layout.operator("smart_tabs.save_all_tabs", text="Save All Tabs", icon='FILE_TICK')
        layout.separator()

        if prefs and prefs.tab_mode == 'FILES':
            _active_item, active_idx = get_active_tab_item(prefs)
            if active_idx != -1:
                ctx_op = layout.operator("smart_tabs.tab_context_menu", text="Active Tab Actions...", icon='PREFERENCES')
                ctx_op.index = active_idx
                layout.separator()

        layout.operator("smart_tabs.copy_tab_data", text="Copy to Tab Clipboard", icon='COPYDOWN')
        layout.operator("smart_tabs.paste_tab_data", text="Paste from Tab Clipboard", icon='PASTEDOWN')
        layout.separator()

        if prefs:
            layout.prop(prefs, "tab_mode", text="Mode")
            layout.prop(prefs, "keep_current_ui")
            layout.prop(prefs, "remember_viewport_state")
            layout.prop(prefs, "reuse_existing_materials")
            layout.separator()

        layout.operator("smart_tabs.close_other_tabs", text="Close Other Tabs", icon='PANEL_CLOSE').index = -1
        layout.operator("smart_tabs.close_unpinned_tabs", text="Close Unpinned Inactive Tabs", icon='BRUSH_DATA')
        layout.operator("smart_tabs.clean_missing_tabs", text="Clean Missing File Tabs", icon='TRASH')


def render_project_tab_strip(layout, context, prefs):
    """Draw the cohesive top-bar Project Tab Strip."""
    row = layout.row(align=True)
    row.separator(factor=1.0)

    if prefs.tab_mode == 'FILES':
        active_item, _ = get_active_tab_item(prefs)

        for idx, item in enumerate(prefs.open_files):
            is_active = bool(active_item and item.uid == active_item.uid)
            dirty_star = "*" if is_tab_item_dirty(item, is_active) else ""
            base_title = item.display_name or (os.path.basename(item.filepath) if item.filepath else "Untitled 1")
            tab_label = f" {base_title}{dirty_star} "

            tab_unit = row.row(align=True)
            tab_icon = (
                'PINNED'
                if item.is_pinned
                else ('FILE_BLEND' if item.filepath else 'FILE_NEW')
            )

            switch_op = tab_unit.operator(
                "smart_tabs.switch_blend_tab",
                text=tab_label,
                depress=is_active,
                emboss=True,
                icon=tab_icon,
            )
            switch_op.tab_uid = item.uid
            switch_op.filepath = item.filepath

            close_op = tab_unit.operator(
                "smart_tabs.close_blend_tab",
                text="",
                icon='X',
                depress=is_active,
                emboss=True,
            )
            close_op.index = idx

            row.separator(factor=0.3)

        active_uid = active_item.uid if active_item else ""
        unsaved = [it for it in prefs.open_files if is_tab_item_dirty(it, it.uid == active_uid)]
        if any(it.uid != active_uid for it in unsaved):
            row.operator("smart_tabs.save_all_tabs", text=f"{len(unsaved)} unsaved", icon='ERROR')
            row.separator(factor=0.3)

        row.operator("smart_tabs.new_project_tab", text="", icon='ADD', emboss=True)
        dup_top = row.operator("smart_tabs.duplicate_project_tab", text="", icon='DUPLICATE', emboss=True)
        dup_top.index = -1
        if _UNSAVED_PROJECTS:
            row.operator("smart_tabs.unsaved_projects", text=str(len(_UNSAVED_PROJECTS)), icon='RECOVER_LAST')
        row.menu("VIEW3D_MT_smart_tabs_menu", text="", icon='DOWNARROW_HLT')

    elif prefs.tab_mode == 'SCENES':
        active_scene = context.window.scene
        for scene in bpy.data.scenes:
            is_active = (scene == active_scene)
            op = row.operator(
                "smart_tabs.switch_scene_tab",
                text=f" {scene.name} ",
                depress=is_active,
                emboss=True,
                icon='SCENE_DATA',
            )
            op.scene_name = scene.name
            row.separator(factor=0.3)

        row.operator("scene.new", text="", icon='ADD', emboss=True)
        dup_scn = row.operator("smart_tabs.duplicate_project_tab", text="", icon='DUPLICATE', emboss=True)
        dup_scn.index = -1
        row.menu("VIEW3D_MT_smart_tabs_menu", text="", icon='DOWNARROW_HLT')


def draw_view3d_smart_tabs(self, context):
    prefs = get_addon_prefs(context)
    if not prefs:
        return
    render_project_tab_strip(self.layout, context, prefs)


def draw_window_menu_tabs(self, context):
    """List all open project tabs in Blender's top 'Window' menu."""
    prefs = get_addon_prefs(context)
    if not prefs or len(prefs.open_files) == 0:
        return

    layout = self.layout
    layout.separator()
    active_item, _ = get_active_tab_item(prefs)

    for item in prefs.open_files:
        is_active = bool(active_item and item.uid == active_item.uid)
        star = "*" if is_tab_item_dirty(item, is_active) else ""
        op = layout.operator(
            "smart_tabs.switch_blend_tab",
            text=f"{item.display_name}{star}",
            icon='CHECKMARK' if is_active else 'FILE_BLEND',
        )
        op.tab_uid = item.uid
        op.filepath = item.filepath


class VIEW3D_PT_smart_tabs_panel(bpy.types.Panel):
    """Sidebar panel for managing project tabs, context actions, clipboard options, and sessions"""
    bl_label = "Smart Tabs"
    bl_idname = "VIEW3D_PT_smart_tabs_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Smart Tabs"

    def draw_header_preset(self, context):
        row = self.layout.row(align=True)
        title_buttons.draw(row, ADDON_SUPPORT_URL, ADDON_GUIDE_URL)

    def draw(self, context):
        layout = self.layout
        prefs = get_addon_prefs(context)
        if not prefs:
            layout.label(text="Enable as an Extension to access preferences.", icon='INFO')
            return

        gt_updates.draw_notice(layout)  # github build only
        row = layout.row(align=True)
        row.scale_y = 1.2
        row.operator("smart_tabs.new_project_tab", text="New", icon='FILE_NEW')
        row.operator("smart_tabs.add_blend_tab", text="Open", icon='FILE_FOLDER')
        row.operator("smart_tabs.search_tabs_popup", text="", icon='VIEWZOOM')

        if prefs.tab_mode == 'SCENES':
            col = layout.column(align=True)
            for scene in bpy.data.scenes:
                col.operator("smart_tabs.switch_scene_tab", text=scene.name, icon='SCENE_DATA',
                             depress=scene == context.scene).scene_name = scene.name
        else:
            self.draw_tabs(layout, prefs)

        row = layout.row(align=True)
        row.operator("smart_tabs.copy_tab_data", text="Copy", icon='COPYDOWN')
        row.operator("smart_tabs.paste_tab_data", text="Paste", icon='PASTEDOWN')

    def draw_tabs(self, layout, prefs):
        """One row per tab. Rename, duplicate, pin and the rest are in its arrow menu."""
        active_item, _ = get_active_tab_item(prefs)
        col = layout.column(align=True)
        for idx, item in enumerate(prefs.open_files):
            is_active = bool(active_item and item.uid == active_item.uid)
            star = "*" if is_tab_item_dirty(item, is_active) else ""
            row = col.row(align=True)
            switch_op = row.operator(
                "smart_tabs.switch_blend_tab",
                text=f"{item.display_name}{star}",
                icon='PINNED' if item.is_pinned else 'FILE_BLEND' if item.filepath else 'FILE_NEW',
                depress=is_active,
            )
            switch_op.tab_uid = item.uid
            switch_op.filepath = item.filepath
            row.operator("smart_tabs.tab_context_menu", text="", icon='DOWNARROW_HLT').index = idx
            row.operator("smart_tabs.close_blend_tab", text="", icon='X').index = idx

        row = layout.row(align=True)
        row.operator("smart_tabs.save_all_tabs", text="Save All", icon='FILE_TICK')
        reopen = row.row(align=True)
        reopen.enabled = bool(load_closed_tabs())
        reopen.operator("smart_tabs.reopen_closed_tab", text="Reopen", icon='LOOP_BACK')
        if _UNSAVED_PROJECTS:
            layout.operator("smart_tabs.unsaved_projects", text=f"Unsaved Projects ({len(_UNSAVED_PROJECTS)})",
                            icon='RECOVER_LAST')


class _SmartTabsSubPanel:
    bl_parent_id = "VIEW3D_PT_smart_tabs_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Smart Tabs"
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return get_addon_prefs(context) is not None


class VIEW3D_PT_smart_tabs_sessions(_SmartTabsSubPanel, bpy.types.Panel):
    """Save the open tabs as a group and open them again later"""
    bl_label = "Sessions"
    bl_idname = "VIEW3D_PT_smart_tabs_sessions"

    def draw(self, context):
        layout = self.layout
        prefs = get_addon_prefs(context)
        row = layout.row(align=True)
        row.prop(prefs, "session_name_input", text="")
        row.operator("smart_tabs.save_tab_session", text="Save", icon='FILE_TICK')
        row = layout.row(align=True)
        row.prop(prefs, "selected_session", text="")
        row.operator("smart_tabs.load_tab_session", text="Load", icon='IMPORT')
        row.operator("smart_tabs.delete_tab_session", text="", icon='TRASH')


class VIEW3D_PT_smart_tabs_settings(_SmartTabsSubPanel, bpy.types.Panel):
    """How tabs switch and what Copy takes along"""
    bl_label = "Settings"
    bl_idname = "VIEW3D_PT_smart_tabs_settings"

    def draw(self, context):
        layout = self.layout
        prefs = get_addon_prefs(context)
        col = layout.column(align=True)
        col.label(text="Tabs Show")
        col.row(align=True).prop(prefs, "tab_mode", expand=True)
        col = layout.column(align=True)
        col.label(text="Switching Tabs")
        col.prop(prefs, "auto_save_on_switch", text="Auto-Save on Switch")
        col.prop(prefs, "keep_current_ui", text="Keep My Workspace")
        col.prop(prefs, "remember_viewport_state", text="Remember View per Tab")
        col = layout.column(align=True)
        col.label(text="Copy & Paste")
        col.prop(prefs, "override_standard_copy_paste", text="Use Ctrl+C / Ctrl+V")
        col.prop(prefs, "reuse_existing_materials", text="Reuse Same Materials")
        col.prop(prefs, "include_modifier_targets", text="Include Helper Objects")
        col.prop(prefs, "include_all_materials", text="Include All Materials")
        col.prop(prefs, "include_world", text="Include World")
        col.prop(prefs, "paste_at_cursor", text="Paste at 3D Cursor")
        col.prop(prefs, "link_from_source", text="Link Instead of Append")


# -------------------------------------------------------------------
# Keymaps & Registration
# -------------------------------------------------------------------

addon_keymaps = []

# Friendly names for the shortcut editor, by operator id (and a property for the two-way ones)
SHORTCUT_LABELS = {
    "smart_tabs.cycle_tabs": lambda p: "Next Tab" if getattr(p, "delta", 1) > 0 else "Previous Tab",
    "smart_tabs.search_tabs_popup": lambda p: "Search Tabs",
    "smart_tabs.new_project_tab": lambda p: "New Tab",
    "smart_tabs.duplicate_project_tab": lambda p: "Duplicate Tab",
    "smart_tabs.rename_project_tab": lambda p: "Rename Tab",
    "smart_tabs.add_blend_tab": lambda p: "Open in New Tab",
    "smart_tabs.save_tab_aware": lambda p: "Save",
    "smart_tabs.save_all_tabs": lambda p: "Save All Tabs",
    "smart_tabs.reopen_closed_tab": lambda p: "Reopen Closed Tab",
    "smart_tabs.copy_tab_data": lambda p: "Copy to Tab Clipboard",
    "smart_tabs.paste_tab_data": lambda p: "Paste from Tab Clipboard",
}


def _kmi_props_equal(a, b):
    """True if two keymap items run their operator with the same settings."""
    try:
        for prop in a.properties.bl_rna.properties:
            pid = prop.identifier
            if pid == "rna_type":
                continue
            if getattr(a.properties, pid, None) != getattr(b.properties, pid, None):
                return False
    except Exception:
        return False
    return True


def _same_key(a, b):
    return (a.type, a.value, a.ctrl, a.shift, a.alt, a.oskey) == (b.type, b.value, b.ctrl, b.shift, b.alt, b.oskey)


def find_user_keymap_items(context):
    """Pair each shortcut the add-on registers with its item in the USER keyconfig.

    Only user-keyconfig edits are saved by Blender, so the editor changes those. Items with the
    same operator and settings (Next Tab is on Ctrl+Tab and Ctrl+PgDn) are told apart by key:
    first every unchanged item is matched to its original key, then edited items fill the rest
    in order. Returns a list of (keymap name, user keymap, user keymap item), in add-on order.
    """
    kc = context.window_manager.keyconfigs.user
    if not kc:
        return []
    slots = [None] * len(addon_keymaps)
    used = set()
    users = []
    for km_addon, kmi_addon in addon_keymaps:
        try:
            users.append(kc.keymaps.get(km_addon.name))
        except ReferenceError:
            users.append(None)

    def candidates(i):
        km_addon, kmi_addon = addon_keymaps[i]
        km_user = users[i]
        if not km_user:
            return []
        return [k for k in km_user.keymap_items
                if (km_user.name, k.id) not in used and k.idname == kmi_addon.idname and _kmi_props_equal(k, kmi_addon)]

    for exact in (True, False):
        for i, (km_addon, kmi_addon) in enumerate(addon_keymaps):
            if slots[i] is not None:
                continue
            found = [k for k in candidates(i) if not exact or _same_key(k, kmi_addon)]
            if found:
                used.add((users[i].name, found[0].id))
                slots[i] = (km_addon.name, users[i], found[0])
    return [s for s in slots if s is not None]


def shortcut_label(km_name, kmi):
    fn = SHORTCUT_LABELS.get(kmi.idname)
    label = fn(kmi.properties) if fn else kmi.name
    if km_name != "Window":
        label += f" ({km_name})"
    return label


def draw_shortcut_editor(layout, context):
    box = layout.box()
    box.label(text="Shortcuts:", icon='KEYINGSET')
    pairs = find_user_keymap_items(context)
    if not pairs:
        box.label(text="Shortcuts show up here once Blender's keymap has loaded.", icon='INFO')
        return
    col = box.column(align=True)
    for km_name, km_user, kmi in pairs:
        row = col.row(align=True)
        row.prop(kmi, "active", text="")
        row.label(text=shortcut_label(km_name, kmi))
        row.prop(kmi, "type", text="", full_event=True)
        if kmi.is_user_modified:
            sub = row.row(align=True)
            sub.context_pointer_set("keymap", km_user)
            sub.operator("preferences.keyitem_restore", text="", icon='BACK').item_id = kmi.id
    box.label(text="Click a shortcut and press the new keys. Changes are saved with your preferences.")

classes = (
    TAB_PG_file_item,
    TAB_AddonPreferences,
    SMART_TABS_OT_copy_tab_data,
    SMART_TABS_OT_paste_tab_data,
    SMART_TABS_OT_new_project_tab,
    SMART_TABS_OT_duplicate_project_tab,
    SMART_TABS_OT_rename_project_tab,
    SMART_TABS_OT_switch_blend_tab,
    OBJECT_OT_smart_tabs_copy_attributes,
    OBJECT_OT_smart_tabs_paste_attributes,
    VIEW3D_MT_smart_tabs_copy_paste,
    SMART_TABS_OT_discard_tab_changes,
    SMART_TABS_OT_close_blend_tab,
    SMART_TABS_OT_save_as_and_close_tab,
    SMART_TABS_OT_save_tab_aware,
    SMART_TABS_OT_open_tabs_config_folder,
    SMART_TABS_OT_close_other_tabs,
    SMART_TABS_OT_close_tabs_to_right,
    SMART_TABS_OT_copy_tab_filepath,
    SMART_TABS_OT_open_tab_folder,
    SMART_TABS_OT_tab_context_menu,
    SMART_TABS_OT_search_tabs_popup,
    SMART_TABS_OT_cycle_tabs,
    SMART_TABS_OT_add_blend_tab,
    SMART_TABS_OT_toggle_pin_blend_tab,
    SMART_TABS_OT_move_blend_tab,
    SMART_TABS_OT_close_unpinned_tabs,
    SMART_TABS_OT_clean_missing_tabs,
    SMART_TABS_OT_save_all_tabs,
    SMART_TABS_OT_reopen_closed_tab,
    SMART_TABS_OT_unsaved_projects,
    SMART_TABS_OT_open_unsaved_project,
    SMART_TABS_OT_delete_unsaved_project,
    SMART_TABS_OT_save_tab_session,
    SMART_TABS_OT_load_tab_session,
    SMART_TABS_OT_delete_tab_session,
    SMART_TABS_OT_switch_scene_tab,
    VIEW3D_MT_smart_tabs_menu,
    VIEW3D_PT_smart_tabs_panel,
    *arrange.classes,
    *origin.classes,
    *cleanup.classes,
    *versions.classes,
    *batch.classes,
    VIEW3D_PT_smart_tabs_sessions,
    VIEW3D_PT_smart_tabs_settings,
)


def register_keymaps():
    wm = bpy.context.window_manager
    kc = wm.keyconfigs.addon
    if not kc:
        return

    km_win = kc.keymaps.new(name='Window', space_type='EMPTY')

    kmi_next = km_win.keymap_items.new(SMART_TABS_OT_cycle_tabs.bl_idname, 'TAB', 'PRESS', ctrl=True)
    kmi_next.properties.delta = 1
    addon_keymaps.append((km_win, kmi_next))

    kmi_pgdn = km_win.keymap_items.new(SMART_TABS_OT_cycle_tabs.bl_idname, 'PAGE_DOWN', 'PRESS', ctrl=True)
    kmi_pgdn.properties.delta = 1
    addon_keymaps.append((km_win, kmi_pgdn))

    kmi_prev = km_win.keymap_items.new(SMART_TABS_OT_cycle_tabs.bl_idname, 'TAB', 'PRESS', ctrl=True, shift=True)
    kmi_prev.properties.delta = -1
    addon_keymaps.append((km_win, kmi_prev))

    kmi_pgup = km_win.keymap_items.new(SMART_TABS_OT_cycle_tabs.bl_idname, 'PAGE_UP', 'PRESS', ctrl=True)
    kmi_pgup.properties.delta = -1
    addon_keymaps.append((km_win, kmi_pgup))

    kmi_search = km_win.keymap_items.new(SMART_TABS_OT_search_tabs_popup.bl_idname, 'T', 'PRESS', ctrl=True, shift=True)
    addon_keymaps.append((km_win, kmi_search))

    kmi_altv = km_win.keymap_items.new(SMART_TABS_OT_search_tabs_popup.bl_idname, 'V', 'PRESS', alt=True)
    addon_keymaps.append((km_win, kmi_altv))

    kmi_new_tab = km_win.keymap_items.new(SMART_TABS_OT_new_project_tab.bl_idname, 'N', 'PRESS', ctrl=True, alt=True)
    addon_keymaps.append((km_win, kmi_new_tab))

    kmi_dup_tab = km_win.keymap_items.new(SMART_TABS_OT_duplicate_project_tab.bl_idname, 'D', 'PRESS', ctrl=True, alt=True)
    kmi_dup_tab.properties.index = -1
    addon_keymaps.append((km_win, kmi_dup_tab))

    kmi_ren_tab = km_win.keymap_items.new(SMART_TABS_OT_rename_project_tab.bl_idname, 'R', 'PRESS', ctrl=True, alt=True)
    kmi_ren_tab.properties.index = -1
    addon_keymaps.append((km_win, kmi_ren_tab))

    kmi_open_tab = km_win.keymap_items.new(SMART_TABS_OT_add_blend_tab.bl_idname, 'O', 'PRESS', ctrl=True, shift=True)
    addon_keymaps.append((km_win, kmi_open_tab))

    kmi_save = km_win.keymap_items.new(SMART_TABS_OT_save_tab_aware.bl_idname, 'S', 'PRESS', ctrl=True)
    addon_keymaps.append((km_win, kmi_save))

    kmi_save_all = km_win.keymap_items.new(SMART_TABS_OT_save_all_tabs.bl_idname, 'S', 'PRESS', ctrl=True, alt=True, shift=True)
    addon_keymaps.append((km_win, kmi_save_all))

    kmi_reopen = km_win.keymap_items.new(SMART_TABS_OT_reopen_closed_tab.bl_idname, 'T', 'PRESS', ctrl=True, alt=True)
    addon_keymaps.append((km_win, kmi_reopen))

    kmi_alt_copy = km_win.keymap_items.new(SMART_TABS_OT_copy_tab_data.bl_idname, 'C', 'PRESS', ctrl=True, alt=True)
    addon_keymaps.append((km_win, kmi_alt_copy))

    kmi_alt_paste = km_win.keymap_items.new(SMART_TABS_OT_paste_tab_data.bl_idname, 'V', 'PRESS', ctrl=True, alt=True)
    addon_keymaps.append((km_win, kmi_alt_paste))

    km_3d = kc.keymaps.new(name='3D View', space_type='VIEW_3D')
    kmi_3d_copy = km_3d.keymap_items.new(SMART_TABS_OT_copy_tab_data.bl_idname, 'C', 'PRESS', ctrl=True)
    addon_keymaps.append((km_3d, kmi_3d_copy))

    kmi_3d_paste = km_3d.keymap_items.new(SMART_TABS_OT_paste_tab_data.bl_idname, 'V', 'PRESS', ctrl=True)
    addon_keymaps.append((km_3d, kmi_3d_paste))

    km_out = kc.keymaps.new(name='Outliner', space_type='OUTLINER')
    kmi_out_copy = km_out.keymap_items.new(SMART_TABS_OT_copy_tab_data.bl_idname, 'C', 'PRESS', ctrl=True)
    addon_keymaps.append((km_out, kmi_out_copy))

    kmi_out_paste = km_out.keymap_items.new(SMART_TABS_OT_paste_tab_data.bl_idname, 'V', 'PRESS', ctrl=True)
    addon_keymaps.append((km_out, kmi_out_paste))


def unregister_keymaps():
    for km, kmi in addon_keymaps:
        try:
            km.keymap_items.remove(kmi)
        except Exception:
            pass
    addon_keymaps.clear()


def register():
    global _AT_LAUNCH
    _AT_LAUNCH = is_called_by("_initialize_once")
    if _AT_LAUNCH and handover.hand_over():
        handover.leave()
    for cls in classes:
        bpy.utils.register_class(cls)

    batch.register_properties()
    bpy.types.NODE_MT_node.append(arrange.draw_arrange_nodes)
    node_preview.register()
    bpy.types.VIEW3D_HT_header.append(draw_view3d_smart_tabs)
    bpy.types.TOPBAR_MT_window.append(draw_window_menu_tabs)
    if hasattr(bpy.types, "UI_MT_button_context_menu"):
        bpy.types.UI_MT_button_context_menu.append(draw_button_context_menu_tab_actions)
    bpy.types.VIEW3D_MT_object_context_menu.append(draw_object_context_copy_paste)
    bpy.types.OUTLINER_MT_object.append(draw_object_context_copy_paste)
    register_keymaps()

    if on_file_loaded not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(on_file_loaded)
    if on_before_save not in bpy.app.handlers.save_pre:
        bpy.app.handlers.save_pre.append(on_before_save)
    if on_file_saved not in bpy.app.handlers.save_post:
        bpy.app.handlers.save_post.append(on_file_saved)
    if hasattr(bpy.app.handlers, "exit_pre") and keep_work_at_quit not in bpy.app.handlers.exit_pre:
        bpy.app.handlers.exit_pre.append(keep_work_at_quit)

    bpy.app.timers.register(ensure_initial_tab_exists, first_interval=0.1, persistent=True)
    gt_updates.register(__package__)  # github build only


def unregister():
    if is_called_by("disable_all"):
        keep_work_at_quit()     # Blender 4.2 has no other sign that it closes
    if hasattr(bpy.app.handlers, "exit_pre") and keep_work_at_quit in bpy.app.handlers.exit_pre:
        bpy.app.handlers.exit_pre.remove(keep_work_at_quit)
    if bpy.app.timers.is_registered(look_for_sent_files):
        bpy.app.timers.unregister(look_for_sent_files)
    gt_updates.unregister()  # github build only
    title_buttons.unregister()
    if bpy.app.timers.is_registered(ensure_initial_tab_exists):
        bpy.app.timers.unregister(ensure_initial_tab_exists)
    kept.release_lock()
    unregister_keymaps()
    bpy.types.OUTLINER_MT_object.remove(draw_object_context_copy_paste)
    bpy.types.VIEW3D_MT_object_context_menu.remove(draw_object_context_copy_paste)

    if on_file_saved in bpy.app.handlers.save_post:
        bpy.app.handlers.save_post.remove(on_file_saved)
    if on_before_save in bpy.app.handlers.save_pre:
        bpy.app.handlers.save_pre.remove(on_before_save)
    if on_file_loaded in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(on_file_loaded)

    if hasattr(bpy.types, "UI_MT_button_context_menu"):
        bpy.types.UI_MT_button_context_menu.remove(draw_button_context_menu_tab_actions)
    bpy.types.TOPBAR_MT_window.remove(draw_window_menu_tabs)
    bpy.types.VIEW3D_HT_header.remove(draw_view3d_smart_tabs)

    node_preview.unregister()
    bpy.types.NODE_MT_node.remove(arrange.draw_arrange_nodes)
    batch.unregister_properties()
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
