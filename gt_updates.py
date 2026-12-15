# SPDX-License-Identifier: GPL-2.0-or-later
"""Update popup shared by all Graph Team add-ons.

Once a day, and only when Blender's online access is on, this reads the public Graph Team
add-on list. If it has a newer version, a popup offers to install it. Nothing about the
user is sent. The list and the download must come from Graph Team's own addresses, and the
download must match the checksum in the list.

In the add-on's __init__.py:

    from . import gt_updates
    def register():   ...; gt_updates.register(__package__)    # last line
    def unregister(): gt_updates.unregister(); ...             # first line

In Preferences draw(): gt_updates.draw_preferences(layout)
In the main panel:     gt_updates.draw_notice(layout)          # draws only when there's an update

The manifest needs: [permissions] network = "Check for new versions of this add-on"
Leave this file out of builds for extensions.blender.org: Blender updates those itself.
"""

import hashlib
import json
import os
import queue
import tempfile
import threading
import time
import tomllib
import urllib.request

import bpy
from bpy.props import BoolProperty, StringProperty

INDEX_URL = "https://graph-development.github.io/blender-addon-updates/index.json"
DOWNLOAD_PREFIX = "https://github.com/graph-development/"
CHECK_EVERY = 24 * 60 * 60
START_DELAY = 8.0
MAX_INDEX = 2 * 1024 * 1024
MAX_ZIP = 100 * 1024 * 1024
_LOCK = "graph_team_update_popup"  # so two Graph Team add-ons never open popups together

_package = ""
_id = ""
_name = ""
_version = ""
_update = None      # the list entry for a newer version
_results = queue.Queue()
_busy = False
_message = ""
_classes = []


# ---------------------------------------------------------------- saved state

def _state_path():
    folder = bpy.utils.user_resource('CONFIG', path="graph_team/updates", create=True)
    return os.path.join(folder, _id + ".json")


def _load():
    try:
        with open(_state_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(**changes):
    data = _load()
    data.update(changes)
    try:
        with open(_state_path(), "w", encoding="utf-8") as f:
            json.dump(data, f)
    except OSError:
        pass


# ---------------------------------------------------------------- versions

def _key(text):
    parts = []
    for part in str(text).split("+")[0].split("-")[0].split("."):
        parts.append(int(part) if part.isdigit() else 0)
    return tuple((parts + [0, 0, 0])[:3])


def _find(index):
    for item in index.get("data", ()):
        if not isinstance(item, dict) or item.get("id") != _id:
            continue
        if _key(item.get("version", "0")) <= _key(_version):
            continue
        if _key(item.get("blender_version_min", "4.2.0")) > tuple(bpy.app.version):
            continue
        top = item.get("blender_version_max")
        if top and _key(top) <= tuple(bpy.app.version):
            continue
        if not str(item.get("archive_url", "")).startswith(DOWNLOAD_PREFIX):
            continue
        if not str(item.get("archive_hash", "")).startswith("sha256:"):
            continue
        return item
    return None


def _repo():
    """The extension repository this add-on is installed in, or None."""
    parts = _package.split(".")
    if len(parts) < 3 or parts[0] != "bl_ext":
        return None
    for repo in bpy.context.preferences.extensions.repos:
        if repo.module == parts[1]:
            return repo
    return None


def _managed_by_blender(repo):
    return bool(repo and repo.use_remote_url and "extensions.blender.org" in repo.remote_url)


# ---------------------------------------------------------------- background work (no bpy here)

def _read(url, limit):
    request = urllib.request.Request(url, headers={"User-Agent": "graph-team-addon-updates"})
    with urllib.request.urlopen(request, timeout=20) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("The file is larger than expected")
    return data


def _check_job(results, asked):
    try:
        results.put(("index", json.loads(_read(INDEX_URL, MAX_INDEX)), asked))
    except Exception as error:  # offline, blocked or broken list
        results.put(("check_failed", str(error), asked))


def _download_job(results, item):
    try:
        data = _read(item["archive_url"], MAX_ZIP)
        if "sha256:" + hashlib.sha256(data).hexdigest() != item["archive_hash"]:
            raise ValueError("The download doesn't match its checksum")
        folder = tempfile.mkdtemp(prefix="graph_team_update_")
        path = os.path.join(folder, f"{item['id']}-{item['version']}.zip")
        with open(path, "wb") as f:
            f.write(data)
        results.put(("downloaded", path, item))
    except Exception as error:
        results.put(("download_failed", str(error), item))


def _start(job, *args):
    global _busy
    _busy = True
    threading.Thread(target=job, args=(_results, *args), daemon=True).start()
    if not bpy.app.timers.is_registered(_poll):
        bpy.app.timers.register(_poll, first_interval=0.25, persistent=True)


# ---------------------------------------------------------------- main-thread timers
# All timers are persistent: Blender drops the others when a file is opened.

def _redraw():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type in {'VIEW_3D', 'PREFERENCES'}:
                area.tag_redraw()


def _poll():
    global _busy, _update, _message
    try:
        kind, value, extra = _results.get_nowait()
    except queue.Empty:
        return 0.25
    _busy = False
    if kind == "index":
        _save(checked=time.time())
        _update = _find(value if isinstance(value, dict) else {})
        _message = "" if _update else "You have the latest version"
        if _update and (extra or _load().get("skip") != _update["version"]):
            _schedule(_show_popup, 0.1)
    elif kind == "check_failed":
        _message = "Couldn't check for updates. Try again later" if extra else ""
    elif kind == "downloaded":
        _message = "Installing…"
        _schedule_install(value, extra)
    elif kind == "download_failed":
        _message = f"Update failed: {value}"
        _tell(_id, f"{_name} wasn't updated", f"{value}\nYour current version still works.")
    _redraw()
    return None


def _schedule(function, delay):
    if not bpy.app.timers.is_registered(function):
        bpy.app.timers.register(function, first_interval=delay, persistent=True)


def _first_check():
    if not bpy.app.online_access or not _load().get("notify", True):
        return None
    if time.time() - float(_load().get("checked", 0) or 0) >= CHECK_EVERY and not _busy:
        _start(_check_job, False)
    return None


def _free_window():
    """A window where a popup won't interrupt a drag, a render or playback."""
    if bpy.app.is_job_running('RENDER'):
        return None
    for window in bpy.context.window_manager.windows:
        if window.screen.is_animation_playing or len(window.modal_operators):
            return None
    windows = bpy.context.window_manager.windows
    return windows[0] if windows else None


def _draw_now():
    # Blender doesn't draw a dialog opened from a timer until something else changes,
    # so ask for a redraw once the dialog is in place.
    def draw():
        bpy.ops.wm.redraw_timer(type='DRAW_WIN_SWAP', iterations=2)

    bpy.app.timers.register(draw, first_interval=0.2, persistent=True)


def _show_popup():
    if _update is None:
        return None
    space = bpy.app.driver_namespace
    window = _free_window()
    if window is None or time.time() - space.get(_LOCK, 0) < 30:
        return 5.0
    space[_LOCK] = time.time()
    with bpy.context.temp_override(window=window):
        getattr(bpy.ops, _id).gt_update('INVOKE_DEFAULT')
        _draw_now()
    return None


def _tell(addon_id, title, text):
    """Show a message that stays until the user closes it."""
    print(f"{title}: {text}")
    windows = bpy.context.window_manager.windows
    if bpy.app.background or not windows:
        return
    try:
        with bpy.context.temp_override(window=windows[0]):
            getattr(bpy.ops, addon_id).gt_update_message('INVOKE_DEFAULT', title=title, text=text)
            _draw_now()
    except (AttributeError, RuntimeError) as error:
        print(error)


def _schedule_install(path, item):
    # Installing replaces this module while it runs, so everything needed is kept locally
    # and the work is done from a timer that outlives the old copy.
    repo, name, tell = _repo(), _name, _tell
    module, directory, remote = repo.module, repo.directory, repo.use_remote_url

    def install():
        try:
            if remote:
                bpy.ops.extensions.repo_sync(repo_directory=directory)
                result = bpy.ops.extensions.package_install(
                    repo_directory=directory, pkg_id=item["id"], enable_on_install=True)
            else:
                result = bpy.ops.extensions.package_install_files(
                    filepath=path, repo=module, enable_on_install=True)
            if 'FINISHED' not in result:
                raise RuntimeError("Blender didn't install the update")
            message = (f"{name} {item['version']} is installed",
                       "Save your work and restart Blender\nto finish the update.")
        except Exception as error:
            message = (f"{name} wasn't updated", str(error).strip())
        finally:
            try:
                os.remove(path)
                os.rmdir(os.path.dirname(path))
            except OSError:
                pass
        # A moment later, once Blender has redrawn, the new copy's operator shows it.
        bpy.app.timers.register(lambda: tell(item["id"], *message), first_interval=1.0, persistent=True)
        return None

    bpy.app.timers.register(install, first_interval=0.2, persistent=True)


# ---------------------------------------------------------------- operators

def _make_classes():
    up = _id.upper()

    class Update(bpy.types.Operator):
        bl_idname = f"{_id}.gt_update"
        bl_label = f"Update {_name}"
        bl_description = f"Download and install the newest version of {_name}"
        bl_options = {'INTERNAL'}

        skip: BoolProperty(name="Skip this version", default=False, options={'SKIP_SAVE'},
                           description="Don't show this popup again until the next version")

        @classmethod
        def poll(cls, _context):
            return _update is not None and not _busy

        def invoke(self, context, _event):
            return context.window_manager.invoke_props_dialog(
                self, width=340, title=f"{_name} update", confirm_text="Update")

        def draw(self, _context):
            layout = self.layout
            layout.label(text=f"{_name} {_update['version']} is available.", icon='IMPORT')
            layout.label(text=f"You have {_version}. Restart Blender after updating.")
            layout.prop(self, "skip")

        def execute(self, _context):
            global _message
            if self.skip:
                _save(skip=_update["version"])
                return {'FINISHED'}
            if _repo() is None:
                self.report({'ERROR'}, "Install the new version from GitHub")
                return {'CANCELLED'}
            _message = "Downloading…"
            _start(_download_job, dict(_update))
            return {'FINISHED'}

        def cancel(self, _context):
            if self.skip and _update:
                _save(skip=_update["version"])

    class Check(bpy.types.Operator):
        bl_idname = f"{_id}.gt_check_updates"
        bl_label = "Check for Updates"
        bl_description = "Look for a newer version now"
        bl_options = {'INTERNAL'}

        @classmethod
        def poll(cls, _context):
            if not bpy.app.online_access:
                cls.poll_message_set("Turn on Allow Online Access in Preferences > System")
                return False
            return not _busy

        def execute(self, _context):
            global _message
            _message = "Checking…"
            _start(_check_job, True)
            return {'FINISHED'}

    class Toggle(bpy.types.Operator):
        bl_idname = f"{_id}.gt_toggle_updates"
        bl_label = "Tell Me About Updates"
        bl_description = "Check once a day and show a popup when there is a new version"
        bl_options = {'INTERNAL'}

        def execute(self, _context):
            _save(notify=not _load().get("notify", True))
            return {'FINISHED'}

    class Message(bpy.types.Operator):
        bl_idname = f"{_id}.gt_update_message"
        bl_label = f"{_name} update"
        bl_options = {'INTERNAL'}

        title: StringProperty(options={'SKIP_SAVE'})
        text: StringProperty(options={'SKIP_SAVE'})

        def invoke(self, context, _event):
            return context.window_manager.invoke_props_dialog(
                self, width=340, title=self.title, confirm_text="OK")

        def draw(self, _context):
            for line in self.text.split("\n"):
                self.layout.label(text=line)

        def execute(self, _context):
            return {'FINISHED'}

    Message.__name__ = f"{up}_OT_gt_update_message"
    Update.__name__ = f"{up}_OT_gt_update"
    Check.__name__ = f"{up}_OT_gt_check_updates"
    Toggle.__name__ = f"{up}_OT_gt_toggle_updates"
    return [Update, Check, Toggle, Message]


# ---------------------------------------------------------------- drawing

def draw_preferences(layout):
    if not _classes:
        return
    box = layout.box()
    box.label(text="Updates", icon='FILE_REFRESH')
    row = box.row()
    on = _load().get("notify", True)
    row.operator(f"{_id}.gt_toggle_updates", icon='CHECKBOX_HLT' if on else 'CHECKBOX_DEHLT', depress=on)
    row.operator(f"{_id}.gt_check_updates")
    if not bpy.app.online_access:
        box.label(text="Online access is off in Preferences > System", icon='INFO')
    elif _message:
        box.label(text=_message)
    draw_notice(box)


def draw_notice(layout):
    if _classes and _update is not None:
        layout.operator(f"{_id}.gt_update", text=f"Update to {_update['version']}", icon='IMPORT')


# ---------------------------------------------------------------- register

def register(package):
    global _package, _id, _name, _version, _update, _busy, _message
    _package = package
    with open(os.path.join(os.path.dirname(__file__), "blender_manifest.toml"), "rb") as f:
        manifest = tomllib.load(f)
    _id, _name, _version = manifest["id"], manifest["name"], manifest["version"]
    _update, _busy, _message = None, False, ""
    if _managed_by_blender(_repo()):
        return
    _classes[:] = _make_classes()
    for cls in _classes:
        bpy.utils.register_class(cls)
    if not bpy.app.background:
        bpy.app.timers.register(_first_check, first_interval=START_DELAY, persistent=True)


def unregister():
    for function in (_first_check, _poll, _show_popup):
        if bpy.app.timers.is_registered(function):
            bpy.app.timers.unregister(function)
    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)
    _classes.clear()
