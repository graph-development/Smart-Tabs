# SPDX-FileCopyrightText: 2026 Graph Dev
# SPDX-License-Identifier: GPL-3.0-or-later

"""Small pictures above the shader nodes of a material.

A copy of the open material is written to a temporary folder and rendered by a second, hidden
Blender (node_preview_worker.py). Nothing is ever added to or changed in the user's project.
Every picture is stored under a fingerprint of its node and everything wired into it, so only
nodes that really changed are rendered again, and undo brings pictures back at once.
"""
from collections import OrderedDict
import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import bpy
import gpu
from bpy.app.handlers import persistent
from gpu_extras.batch import batch_for_shader

SIZES = {'SMALL': 70, 'MEDIUM': 100, 'LARGE': 140}
PICTURE = 192
GAP = 6
CACHE_LIMIT = 600
IDLE_SECONDS = 120
SKIP = {
    "NodeFrame", "NodeReroute", "NodeGroupInput", "NodeGroupOutput", "ShaderNodeValue",
    "ShaderNodeScript", "ShaderNodeOutputAOV", "ShaderNodeOutputWorld", "ShaderNodeOutputLight",
    "ShaderNodeOutputLineStyle",
}
SHOWN_SOCKETS = {'RGBA', 'VALUE', 'VECTOR', 'INT', 'BOOLEAN', 'SHADER'}
_BASE_PROPS = set(bpy.types.Node.bl_rna.properties.keys())

_pictures = OrderedDict()  # fingerprint -> pixel bytes, GPU texture, or None when it failed
_views = {}                # (material, steps) -> view: what an open Shader Editor shows
_state = {"dirty": True, "handle": None, "last_scan": 0.0, "scan_cost": 0.0, "seen": 0.0, "error": ""}
_worker = None


def _prefs():
    addon = bpy.context.preferences.addons.get(__package__)
    return addon.preferences if addon else None


def enabled():
    prefs = _prefs()
    return bool(prefs and prefs.node_preview)


def picture_size():
    prefs = _prefs()
    return SIZES[prefs.node_preview_size] if prefs else SIZES['MEDIUM']


# -------------------------------------------------------------------
# Fingerprints
# -------------------------------------------------------------------

def _digest(value):
    return hashlib.sha1(repr(value).encode("utf-8", "replace")).hexdigest()[:20]


def _plain(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, set):
        return sorted(value)
    if isinstance(value, bpy.types.ColorRamp):
        return (value.interpolation, value.color_mode, value.hue_interpolation,
                [(e.position, tuple(e.color)) for e in value.elements])
    if isinstance(value, bpy.types.CurveMapping):
        return (value.use_clip, value.extend, tuple(value.black_level), tuple(value.white_level),
                [[(tuple(p.location), p.handle_type) for p in c.points] for c in value.curves])
    if isinstance(value, bpy.types.Image):
        path = bpy.path.abspath(value.filepath, library=value.library)
        try:
            stamp = os.path.getmtime(path) if path else 0
        except OSError:
            stamp = 0
        return (value.name, path, stamp, value.source, value.colorspace_settings.name, value.alpha_mode,
                tuple(value.generated_color) if value.source == 'GENERATED' else None)
    if isinstance(value, bpy.types.ID):
        return (value.bl_rna.identifier, value.name)
    try:
        return tuple(_plain(v) for v in value)
    except TypeError:
        return None


class _Scan:
    """Fingerprints of the nodes in one pass over the trees."""

    def __init__(self):
        self.nodes = {}
        self.trees = {}
        self.props = {}

    def inputs(self, node):
        found = []
        for socket in node.inputs:
            if not socket.enabled:
                continue
            link = next((k for k in socket.links if not k.is_muted), None) if socket.is_linked else None
            if link:
                found.append((socket.identifier, self.node(link.from_node), link.from_socket.identifier))
            else:
                found.append((socket.identifier, _plain(getattr(socket, "default_value", None))))
        return found

    def node(self, node):
        key = node.as_pointer()
        done = self.nodes.get(key)
        if done:
            return done
        self.nodes[key] = "loop"
        names = self.props.get(node.bl_idname)
        if names is None:
            names = self.props[node.bl_idname] = [
                p.identifier for p in node.bl_rna.properties
                if p.identifier not in _BASE_PROPS and p.type != 'COLLECTION' and p.identifier != "node_tree"]
        parts = [node.bl_idname, node.mute, [(n, _plain(getattr(node, n, None))) for n in names]]
        if node.bl_idname in {"ShaderNodeRGB", "ShaderNodeValue", "ShaderNodeNormal"}:
            parts.append([_plain(s.default_value) for s in node.outputs])
        tree = getattr(node, "node_tree", None)
        if tree:
            parts.append(self.tree(tree))
        parts.append(self.inputs(node))
        done = self.nodes[key] = _digest(parts)
        return done

    def tree(self, tree):
        key = tree.as_pointer()
        if key not in self.trees:
            self.trees[key] = "loop"
            self.trees[key] = _digest(sorted(self.node(n) for n in tree.nodes))
        return self.trees[key]


def _shown_output(node):
    """The output to picture: the first one in use, otherwise the first one."""
    usable = [s for s in node.outputs if s.enabled and not s.hide and s.type in SHOWN_SOCKETS]
    return next((s for s in usable if s.is_linked), usable[0] if usable else None)


def has_picture(node):
    if node.bl_idname in SKIP or node.hide:
        return False
    return node.bl_idname == "ShaderNodeOutputMaterial" or _shown_output(node) is not None


def _walk(material, steps):
    """The tree at the end of a chain of group nodes, and those group nodes."""
    tree, groups = material.node_tree, []
    for name in steps:
        node = tree.nodes.get(name) if tree else None
        if not node or not getattr(node, "node_tree", None):
            return None, []
        groups.append(node)
        tree = node.node_tree
    return tree, groups


def scan(material, steps):
    """[(node name, output identifier or None, fingerprint)] for every node that gets a picture."""
    tree, groups = _walk(material, steps)
    if not tree:
        return []
    marks = _Scan()
    outside = [marks.inputs(g) for g in groups]
    found = []
    for node in tree.nodes:
        if not has_picture(node):
            continue
        socket = None if node.bl_idname == "ShaderNodeOutputMaterial" else _shown_output(node)
        output = socket.identifier if socket else None
        found.append((node.name, output, _digest((outside, marks.node(node), output))))
    return found


# -------------------------------------------------------------------
# The hidden Blender
# -------------------------------------------------------------------

class _Worker:
    def __init__(self):
        self.folder = tempfile.mkdtemp(prefix="smart_tabs_nodes_")
        self.results = queue.Queue()
        self.job = 0
        self.busy = 0
        self.wanted = set()
        env = dict(os.environ)
        # Its own empty settings folder: it must never touch the user's Blender setup.
        home = os.path.join(self.folder, "settings")
        os.makedirs(os.path.join(home, "extensions"))
        env.update(BLENDER_USER_RESOURCES=home, BLENDER_USER_EXTENSIONS=os.path.join(home, "extensions"),
                   PYTHONDONTWRITEBYTECODE="1")
        for name in ("BLENDER_USER_CONFIG", "BLENDER_USER_SCRIPTS", "BLENDER_USER_DATAFILES"):
            env.pop(name, None)
        extra = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "node_preview_worker.py")
        self.process = subprocess.Popen(
            [bpy.app.binary_path, "--background", "--factory-startup", "--disable-autoexec", "-noaudio",
             "--python-exit-code", "1", "--python", script, "--", self.folder],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, **extra)
        threading.Thread(target=self._listen, daemon=True).start()

    def _listen(self):
        # Always read to the end: a full pipe would stop the hidden Blender.
        for line in self.process.stdout:
            words = line.decode("utf-8", "replace").split()
            if len(words) != 3 or words[0] != "@ST":
                continue
            data = None
            if words[1] == "done":
                path = os.path.join(self.folder, words[2])
                try:
                    with open(path, "rb") as f:
                        data = f.read()
                    os.remove(path)
                except OSError:
                    words[1] = "fail"
            self.results.put((words[1], words[2], data))

    def alive(self):
        return self.process.poll() is None

    def send(self, material, steps, nodes):
        self.job += 1
        old = os.path.join(self.folder, f"{self.job - 2}.blend")
        if os.path.exists(old):
            os.remove(old)
        blend = os.path.join(self.folder, f"{self.job}.blend")
        # Writes a copy only. The project and its data stay as they are.
        bpy.data.libraries.write(blend, {material}, path_remap='ABSOLUTE', fake_user=True)
        job = {"id": self.job, "blend": blend, "material": material.name, "path": list(steps),
               "size": PICTURE, "nodes": nodes}
        self.process.stdin.write((json.dumps(job) + "\n").encode("utf-8"))
        self.process.stdin.flush()
        self.busy = self.job

    def stop(self):
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        shutil.rmtree(self.folder, ignore_errors=True)


def stop_worker():
    global _worker
    if _worker:
        worker, _worker = _worker, None
        worker.stop()


# -------------------------------------------------------------------
# Keeping the pictures up to date
# -------------------------------------------------------------------

def _redraw():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'NODE_EDITOR':
                area.tag_redraw()


def _collect():
    """Take finished pictures from the hidden Blender."""
    news = False
    while _worker and not _worker.results.empty():
        kind, sig, data = _worker.results.get()
        if kind == "idle":
            if int(sig) == _worker.busy:
                _worker.busy = 0
                _state["dirty"] = True  # Look right away for anything still missing.
        elif kind in {"done", "fail"}:
            _pictures[sig] = data
            _pictures.move_to_end(sig)
            news = True
    if news:
        wanted = {sig for view in _views.values() for sig in (*view["now"].values(), *view["shown"].values())}
        for sig in list(_pictures):
            if len(_pictures) <= CACHE_LIMIT:
                break
            if sig not in wanted:
                del _pictures[sig]
    return news


def _update():
    global _worker
    now = time.monotonic()
    news = _collect()
    if now - _state["seen"] > 1.5:
        # No Shader Editor on screen.
        if _worker and now - _state["seen"] > IDLE_SECONDS:
            stop_worker()
        return news

    # Most edits announce themselves. The slow check catches the few that do not.
    wait = max(0.12, _state["scan_cost"] * 8) if _state["dirty"] else max(2.0, _state["scan_cost"] * 60)
    if now - _state["last_scan"] < wait:
        return news
    screen = getattr(bpy.context, "screen", None)
    if screen and screen.is_animation_playing:
        return news

    _state["dirty"] = False
    _state["last_scan"] = now
    jobs = []
    for key, view in list(_views.items()):
        if now - view["seen"] > 3:
            del _views[key]
            continue
        material = bpy.data.materials.get(key[0]) if not key[2] else None
        if key[2]:
            material = next((m for m in bpy.data.materials if m.name == key[0] and m.library
                             and m.library.filepath == key[2]), None)
        if not material or not material.node_tree:
            continue
        nodes = scan(material, key[1])
        fresh = {name: sig for name, _output, sig in nodes}
        news = news or fresh != view["now"]
        view["now"] = fresh
        missing = [n for n in nodes if n[2] not in _pictures]
        if missing:
            jobs.append((material, key[1], missing))
    _state["scan_cost"] = time.monotonic() - now

    if jobs:
        if _worker and not _worker.alive():
            stop_worker()
            _state["error"] = "Node previews stopped. Turn them off and on to try again"
        if _state["error"]:
            return news
        if not _worker:
            _worker = _Worker()
        # One material at a time; the others follow when this one is done.
        wanted = {n[2] for n in jobs[0][2]}
        if not _worker.busy or not wanted <= _worker.wanted:
            _worker.wanted = wanted
            _worker.send(*jobs[0])
        _state["dirty"] = len(jobs) > 1
        _state["scan_cost"] = max(_state["scan_cost"], (time.monotonic() - now) / 2)
    return news


def _tick():
    if not enabled():
        return None
    try:
        if _update():
            _redraw()
    except Exception as exc:
        _state["error"] = f"Node previews stopped: {exc}"
        print(f"[Smart Tabs] {_state['error']}")
        stop_worker()
    if _state["error"]:
        _redraw()
        return None
    return 0.05 if _worker and _worker.busy or _state["dirty"] else 0.2


@persistent
def _on_change(_scene, depsgraph):
    if not _state["dirty"] and (depsgraph.id_type_updated('MATERIAL') or depsgraph.id_type_updated('NODETREE')
                                or depsgraph.id_type_updated('IMAGE')):
        _state["dirty"] = True


@persistent
def _on_load(*_args):
    _views.clear()
    _state["dirty"] = True


# -------------------------------------------------------------------
# Drawing
# -------------------------------------------------------------------

def _steps(space):
    """Names of the group nodes that lead to the tree being edited."""
    trees = [p.node_tree for p in space.path]
    steps = []
    for outer, inner in zip(trees, trees[1:]):
        active = outer.nodes.active
        if active and getattr(active, "node_tree", None) == inner:
            steps.append(active.name)
        else:
            node = next((n for n in outer.nodes if getattr(n, "node_tree", None) == inner), None)
            if not node:
                return None
            steps.append(node.name)
    return tuple(steps)


def _absolute(node):
    if hasattr(node, "location_absolute"):
        return node.location_absolute
    point = node.location.copy()
    while node.parent:
        node = node.parent
        point += node.location
    return point


def _texture(sig):
    found = _pictures.get(sig)
    if isinstance(found, bytes):
        import numpy as np
        pixels = np.frombuffer(found, dtype=np.uint8).astype(np.float32) / 255
        found = gpu.types.GPUTexture((PICTURE, PICTURE), format='RGBA8',
                                     data=gpu.types.Buffer('FLOAT', len(pixels), pixels))
        _pictures[sig] = found
    return found


def _draw():
    space = bpy.context.space_data
    if space.tree_type != 'ShaderNodeTree' or not isinstance(space.id, bpy.types.Material) or not enabled():
        return
    if not space.edit_tree or _state["error"]:
        return
    steps = _steps(space)
    if steps is None:
        return
    material = space.id
    key = (material.name, steps, material.library.filepath if material.library else "")
    view = _views.get(key)
    if view is None:
        view = _views[key] = {"now": {}, "shown": {}, "seen": 0.0}
        _state["dirty"] = True
    view["seen"] = _state["seen"] = time.monotonic()

    scale = bpy.context.preferences.system.ui_scale
    side = picture_size()
    # The backdrop layer is below the grid, links and nodes. It is drawn in region pixels.
    region = bpy.context.region
    left, low = region.view2d.region_to_view(0, 0)
    right, high = region.view2d.region_to_view(region.width, region.height)
    if right <= left or high <= low:
        return
    zoom_x, zoom_y = region.width / (right - left), region.height / (high - low)
    image_shader = gpu.shader.from_builtin('IMAGE')
    plain_shader = gpu.shader.from_builtin('UNIFORM_COLOR')
    gpu.state.blend_set('ALPHA')
    for node in space.edit_tree.nodes:
        sig = view["now"].get(node.name)
        if not sig or not has_picture(node):
            continue
        x, y = _absolute(node)
        width = min(side, node.width)
        x0, y0 = (x * scale - left) * zoom_x, ((y + GAP) * scale - low) * zoom_y
        x1, y1 = x0 + width * scale * zoom_x, y0 + width * scale * zoom_y
        if x1 < 0 or x0 > region.width or y1 < 0 or y0 > region.height:
            continue
        texture = _texture(sig)
        if texture:
            view["shown"][node.name] = sig
        elif sig in _pictures:
            continue  # This node could not be pictured.
        else:
            texture = _texture(view["shown"].get(node.name))
        edge = scale * zoom_x
        frame = batch_for_shader(plain_shader, 'TRI_FAN', {"pos": (
            (x0 - edge, y0 - edge), (x1 + edge, y0 - edge), (x1 + edge, y1 + edge), (x0 - edge, y1 + edge))})
        plain_shader.bind()
        plain_shader.uniform_float("color", (0, 0, 0, 0.55 if texture else 0.25))
        frame.draw(plain_shader)
        if texture:
            batch = batch_for_shader(image_shader, 'TRI_FAN', {
                "pos": ((x0, y0), (x1, y0), (x1, y1), (x0, y1)), "texCoord": ((0, 0), (1, 0), (1, 1), (0, 1))})
            image_shader.bind()
            image_shader.uniform_sampler("image", texture)
            batch.draw(image_shader)
    gpu.state.blend_set('NONE')


def header_button(self, context):
    space = context.space_data
    if space.tree_type != 'ShaderNodeTree' or space.shader_type != 'OBJECT':
        return
    prefs = _prefs()
    if not prefs:
        return
    row = self.layout.row(align=True)
    row.prop(prefs, "node_preview", text="Previews", icon='NODE_MATERIAL', toggle=True)
    if prefs.node_preview:
        row.prop(prefs, "node_preview_size", text="")
        if _state["error"]:
            row.label(text=_state["error"], icon='ERROR')


# -------------------------------------------------------------------
# On, off
# -------------------------------------------------------------------

def start():
    _state.update(dirty=True, error="", last_scan=0.0, scan_cost=0.0)
    if _state["handle"] is None and not bpy.app.background:
        _state["handle"] = bpy.types.SpaceNodeEditor.draw_handler_add(_draw, (), 'WINDOW', 'BACKDROP')
    if _on_change not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_on_change)
    if _on_load not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load)
    if not bpy.app.timers.is_registered(_tick):
        bpy.app.timers.register(_tick, first_interval=0.1, persistent=True)


def stop():
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    for handlers, func in ((bpy.app.handlers.depsgraph_update_post, _on_change),
                           (bpy.app.handlers.load_post, _on_load)):
        if func in handlers:
            handlers.remove(func)
    if _state["handle"] is not None:
        bpy.types.SpaceNodeEditor.draw_handler_remove(_state["handle"], 'WINDOW')
        _state["handle"] = None
    stop_worker()
    _views.clear()
    _pictures.clear()


def on_toggle(self, _context):
    if self.node_preview:
        start()
    else:
        stop()
    _redraw()


def on_size(_self, _context):
    _redraw()


def register():
    bpy.types.NODE_HT_header.append(header_button)
    if enabled():
        start()


def unregister():
    bpy.types.NODE_HT_header.remove(header_button)
    stop()
