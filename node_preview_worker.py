# SPDX-FileCopyrightText: 2026 Graph Dev
# SPDX-License-Identifier: GPL-3.0-or-later

"""Runs inside a second, hidden Blender started by node_preview.py.

It reads one JSON job per line from stdin, renders a small picture of each listed shader node from
a copy of the material, and reports each finished picture on stdout. It ends when stdin closes, so
it never outlives the Blender that started it.
"""
import json
import os
import queue
import sys
import threading

import bpy

FOLDER = sys.argv[sys.argv.index("--") + 1]
SOCKET = "Smart Tabs Preview"
MAX_IMAGE = 512
# These depend on the surface direction, so a flat plane would show one flat color.
ROUND = {
    "ShaderNodeFresnel", "ShaderNodeLayerWeight", "ShaderNodeNewGeometry", "ShaderNodeNormal",
    "ShaderNodeNormalMap", "ShaderNodeBump", "ShaderNodeBevel", "ShaderNodeAmbientOcclusion",
    "ShaderNodeTangent", "ShaderNodeCameraData",
}
_images = {}


def say(kind, sig):
    print(f"@ST {kind} {sig}", flush=True)


def make_scene():
    scene = bpy.context.scene
    for obj in list(scene.collection.all_objects):
        bpy.data.objects.remove(obj)
    bpy.ops.mesh.primitive_plane_add(size=2)
    plane = bpy.context.object
    bpy.ops.mesh.primitive_uv_sphere_add(segments=48, ring_count=24, radius=0.92)
    ball = bpy.context.object
    ball.data.polygons.foreach_set("use_smooth", [True] * len(ball.data.polygons))

    def camera(name, location, rotation, scale):
        data = bpy.data.cameras.new(name)
        data.type = 'ORTHO'
        data.ortho_scale = scale
        obj = bpy.data.objects.new(name, data)
        obj.location, obj.rotation_euler = location, rotation
        scene.collection.objects.link(obj)
        return obj

    top = camera("Top", (0, 0, 5), (0, 0, 0), 2)
    front = camera("Front", (0, -5, 0), (1.5708, 0, 0), 2.1)
    for name, energy, rotation in (("Key", 3.2, (0.9, 0, -0.7)), ("Rim", 1.4, (1.9, 0, 2.4))):
        data = bpy.data.lights.new(name, 'SUN')
        data.energy, data.angle = energy, 0.35
        obj = bpy.data.objects.new(name, data)
        obj.rotation_euler = rotation
        scene.collection.objects.link(obj)

    # A soft light-to-dark sky gives metal and glass something to reflect.
    world = scene.world or bpy.data.worlds.new("World")
    scene.world = world
    if not world.node_tree:
        world.use_nodes = True
    nodes, links = world.node_tree.nodes, world.node_tree.links
    nodes.clear()
    coord = nodes.new("ShaderNodeTexCoord")
    split = nodes.new("ShaderNodeSeparateXYZ")
    fit = nodes.new("ShaderNodeMapRange")
    ramp = nodes.new("ShaderNodeValToRGB")
    back = nodes.new("ShaderNodeBackground")
    out = nodes.new("ShaderNodeOutputWorld")
    fit.inputs[1].default_value = -1
    ramp.color_ramp.elements[0].color = (0.03, 0.03, 0.035, 1)
    ramp.color_ramp.elements[1].color = (0.75, 0.78, 0.82, 1)
    ramp.color_ramp.elements[0].position = 0.35
    links.new(coord.outputs["Generated"], split.inputs[0])
    links.new(split.outputs["Z"], fit.inputs[0])
    links.new(fit.outputs[0], ramp.inputs[0])
    links.new(ramp.outputs[0], back.inputs[0])
    links.new(back.outputs[0], out.inputs[0])

    render = scene.render
    render.engine = 'CYCLES'
    render.resolution_percentage = 100
    render.image_settings.file_format = 'PNG'
    render.image_settings.color_mode = 'RGB'
    render.threads_mode = 'FIXED'
    render.threads = max(1, (os.cpu_count() or 2) // 2)
    scene.cycles.device = 'CPU'
    scene.cycles.use_denoising = False
    scene.cycles.use_adaptive_sampling = False
    scene.cycles.max_bounces = 6
    scene.view_settings.view_transform = 'Standard'
    scene.view_settings.look = 'None'
    return scene, plane, ball, top, front


def shrink_images(images):
    """Use one small shared copy of every picture, so big textures load only once."""
    for image in images:
        if image.source != 'FILE':
            continue
        path = bpy.path.abspath(image.filepath)
        packed = image.packed_file
        try:
            stamp = packed.size if packed else os.path.getmtime(path)
        except OSError:
            continue
        key = (image.name if packed else path, stamp, image.colorspace_settings.name, image.alpha_mode)
        small = _images.get(key)
        if small is None:
            width, height = image.size
            if not width or not height:
                continue
            if max(width, height) > MAX_IMAGE:
                factor = MAX_IMAGE / max(width, height)
                image.scale(max(1, round(width * factor)), max(1, round(height * factor)))
            image.use_fake_user = True
            _images[key] = image
        else:
            image.user_remap(small)
    while len(_images) > 60:
        bpy.data.images.remove(_images.pop(next(iter(_images))))


def upstream(node):
    seen, todo = set(), [node]
    while todo:
        node = todo.pop()
        if node.name in seen:
            continue
        seen.add(node.name)
        yield node
        for socket in node.inputs:
            todo.extend(link.from_node for link in socket.links)


def replace_link(tree, source, target):
    for link in list(target.links):
        tree.links.remove(link)
    tree.links.new(source, target)


def lead_out(trees, steps, source, kind):
    """Carry a socket inside nested groups up to the material's own node tree."""
    for depth in range(len(steps) - 1, -1, -1):
        inner, outer = trees[depth + 1], trees[depth]
        name = f"{SOCKET} {kind}"
        item = next((i for i in inner.interface.items_tree
                     if i.item_type == 'SOCKET' and i.in_out == 'OUTPUT' and i.name == name), None)
        if item is None:
            item = inner.interface.new_socket(
                name, in_out='OUTPUT',
                socket_type='NodeSocketShader' if kind == 'SHADER' else 'NodeSocketColor')
        end = next((n for n in inner.nodes if n.bl_idname == "NodeGroupOutput" and n.is_active_output), None)
        if end is None:
            end = inner.nodes.new("NodeGroupOutput")
            end.is_active_output = True
        replace_link(inner, source, next(s for s in end.inputs if s.identifier == item.identifier))
        source = next(s for s in outer.nodes[steps[depth]].outputs if s.identifier == item.identifier)
    return source


def main():
    scene, plane, ball, top, front = make_scene()
    render = scene.render
    keep = {id_.as_pointer() for id_ in bpy.data.user_map()}
    picture = os.path.join(FOLDER, "picture.png")
    render.filepath = picture

    jobs = queue.Queue()

    def listen():
        for line in sys.stdin:
            jobs.put(line)
        jobs.put(None)

    threading.Thread(target=listen, daemon=True).start()
    say("ready", "-")

    def shoot(node_kind):
        flat = node_kind == 'FLAT'
        plane.hide_render, ball.hide_render = not flat, flat
        scene.camera = top if flat else front
        scene.cycles.samples = {'FLAT': 4, 'ROUND': 4, 'LIT': 24}[node_kind]
        bpy.ops.render.render(write_still=True)

    def save(sig, size):
        import numpy as np
        image = bpy.data.images.load(picture)
        try:
            pixels = np.empty(size * size * 4, dtype=np.float32)
            image.pixels.foreach_get(pixels)
        finally:
            bpy.data.images.remove(image)
        path = os.path.join(FOLDER, sig)
        with open(path + ".part", "wb") as f:
            f.write((pixels * 255 + 0.5).astype(np.uint8).tobytes())
        os.replace(path + ".part", path)
        say("done", sig)

    def run(job):
        with bpy.data.libraries.load(job["blend"]) as (_, wanted):
            wanted.materials = [job["material"]]
        material = wanted.materials[0]
        shrink_images([i for i in bpy.data.images if i.as_pointer() not in keep and i not in _images.values()])
        for obj in (plane, ball):
            obj.data.materials.clear()
            obj.data.materials.append(material)

        root = material.node_tree
        steps = job["path"]
        trees = [root]
        for name in steps:
            trees.append(trees[-1].nodes[name].node_tree)
        tree = trees[-1]
        for node in tree.nodes:
            uv = getattr(node, "uv_map", "")
            if uv:
                for obj in (plane, ball):
                    if uv not in obj.data.uv_layers and len(obj.data.uv_layers) < 8:
                        obj.data.uv_layers.new(name=uv)

        glow = root.nodes.new("ShaderNodeEmission")
        end = root.nodes.new("ShaderNodeOutputMaterial")
        render.resolution_x = render.resolution_y = job["size"]

        for name, output, sig in job["nodes"]:
            if not jobs.empty():
                return  # The tree changed again. The next job lists what is still missing.
            try:
                node = tree.nodes[name]
                if output is None:
                    node.is_active_output = True
                    shoot('LIT')
                    save(sig, job["size"])
                    continue
                socket = next(s for s in node.outputs if s.identifier == output)
                above = {n.bl_idname for n in upstream(node)}
                shader = socket.type == 'SHADER'
                source = lead_out(trees, steps, socket, 'SHADER' if shader else 'COLOR')
                for target in (end.inputs["Surface"], end.inputs["Volume"]):
                    for link in list(target.links):
                        root.links.remove(link)
                if shader:
                    volume = any(i.startswith("ShaderNodeVolume") for i in above)
                    root.links.new(source, end.inputs["Volume" if volume else "Surface"])
                else:
                    replace_link(root, source, glow.inputs["Color"])
                    root.links.new(glow.outputs[0], end.inputs["Surface"])
                end.is_active_output = True
                shoot('LIT' if shader else 'ROUND' if above & ROUND else 'FLAT')
                save(sig, job["size"])
            except Exception as exc:
                print(f"{name}: {exc}", flush=True)
                say("fail", sig)

    while True:
        line = jobs.get()
        while line is not None and not jobs.empty():
            line = jobs.get()
        if line is None:
            return
        job = json.loads(line)
        try:
            run(job)
        except Exception as exc:
            print(f"job: {exc}", flush=True)
            for _name, _output, sig in job["nodes"]:
                say("fail", sig)
        finally:
            for obj in (plane, ball):
                obj.data.materials.clear()
            cached = {i.as_pointer() for i in _images.values()}
            extra = [i for i in bpy.data.user_map()
                     if i.as_pointer() not in keep and i.as_pointer() not in cached]
            # Linked-in data comes with its library, which goes away with its last user.
            bpy.data.batch_remove([i for i in extra if not isinstance(i, bpy.types.Library)])
            say("idle", job["id"])


main()
