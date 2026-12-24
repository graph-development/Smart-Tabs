# SPDX-FileCopyrightText: 2026 Graph Dev
# SPDX-License-Identifier: GPL-3.0-or-later

from array import array
import re

import bpy

from .batch import editable


def _eligible(block):
    return (editable(block) and not block.asset_data
            and not getattr(block, "animation_data", None)
            and not getattr(block, "is_missing", False))


def _pairs(collection):
    local = {item.name: item for item in collection if _eligible(item)}
    for name, item in local.items():
        match = re.fullmatch(r"(.+)\.[0-9]{3,}", name)
        if match and match[1] in local:
            yield local[match[1]], item


# Compare stored values, excluding ID bookkeeping and computed UI state.
_ID_SKIP = {p.identifier for p in bpy.types.ID.bl_rna.properties}
_NODE_SKIP = {'dimensions', 'select', 'internal_links', 'parent', 'inputs', 'outputs'}
# The last ones are worked out by Blender from the node's other settings, sometimes later.
_SOCKET_SKIP = {'node', 'links', 'is_linked', 'enabled', 'is_unavailable', 'is_inactive', 'is_icon_visible'}


def _same_settings(a, b, skip=(), depth=0):
    if depth > 6 or a.bl_rna.identifier != b.bl_rna.identifier:
        return False
    # Unknown custom properties may carry asset metadata or driver targets.
    try:
        # Blender 4.x also lists registered groups such as Cycles' settings here; those are compared below.
        known = a.bl_rna.properties
        if any(key not in known or not known[key].is_runtime for block in (a, b) for key in block.keys()):
            return False
    except (AttributeError, TypeError):
        pass  # Some nested RNA structs do not support custom properties.
    for prop in a.bl_rna.properties:
        key = prop.identifier
        if key == 'rna_type' or key in skip:
            continue
        x, y = getattr(a, key), getattr(b, key)
        if prop.type == 'COLLECTION':
            if len(x) != len(y) or any(not _same_settings(i, j, depth=depth + 1)
                                      for i, j in zip(x, y)):
                return False
        elif prop.type == 'POINTER' and x is not None and y is not None:
            if isinstance(x, bpy.types.ID):
                if x != y:
                    return False
            elif not _same_settings(x, y, depth=depth + 1):
                return False
        elif getattr(prop, "is_array", False):
            if tuple(x) != tuple(y):
                return False
        elif x != y:
            return False
    return True


def _wiring(tree):
    return [(link.from_node.name, link.from_socket.identifier,
             link.to_node.name, link.to_socket.identifier,
             link.is_muted, link.is_valid, getattr(link, "multi_input_sort_id", 0))
            for link in tree.links]


def _same_material(a, b):
    if getattr(a, "grease_pencil", None) or getattr(b, "grease_pencil", None):
        return False
    if not _same_settings(a, b, _ID_SKIP | {'node_tree', 'texture_paint_images', 'texture_paint_slots'}):
        return False
    left, right = a.node_tree, b.node_tree
    if not left or not right:
        return left == right
    if (left.animation_data or right.animation_data or len(left.keys()) or len(right.keys())
            or len(left.nodes) != len(right.nodes) or _wiring(left) != _wiring(right)):
        return False
    for node in left.nodes:
        other = right.nodes.get(node.name)
        if not other or not (node.bl_idname.startswith("ShaderNode") or
                             node.bl_idname in {'NodeFrame', 'NodeReroute', 'NodeGroupInput', 'NodeGroupOutput'}):
            return False
        if node.bl_idname == 'ShaderNodeScript':
            return False
        if getattr(node.parent, "name", None) != getattr(other.parent, "name", None):
            return False
        if not _same_settings(node, other, _NODE_SKIP):
            return False
        for sockets, peers in ((node.inputs, other.inputs), (node.outputs, other.outputs)):
            if len(sockets) != len(peers):
                return False
            if any(not _same_settings(x, y, _SOCKET_SKIP) for x, y in zip(sockets, peers)):
                return False
    return True


def _pixels(image):
    pixels = array('f', [0]) * len(image.pixels)
    image.pixels.foreach_get(pixels)
    return memoryview(pixels).cast('B')


def _same_image(a, b):
    if (a.source != b.source or a.source not in {'FILE', 'GENERATED'}
            or a.type not in {'IMAGE', 'UV_TEST'} or a.type != b.type
            or any(getattr(image, key, False) for image in (a, b)
                   for key in ('use_multiview', 'is_multiview', 'is_stereo_3d'))):
        return False
    if a.filepath_raw != b.filepath_raw or not len(a.pixels) or len(a.pixels) != len(b.pixels):
        return False
    if len(a.packed_files) != len(b.packed_files) or len(a.packed_files) > 1:
        return False
    if bool(a.packed_file) != bool(b.packed_file):
        return False
    if a.packed_file and (a.packed_files[0].filepath != b.packed_files[0].filepath
                          or a.packed_file.data != b.packed_file.data):
        return False
    skip = _ID_SKIP | {'pixels', 'packed_file', 'packed_files', 'bindcode', 'tiles'}
    return _same_settings(a, b, skip) and _pixels(a) == _pixels(b)


def _merge(collection, same):
    # Keep references valid until comparison is complete. Only merge direct
    # copies into a surviving base, never chain through an already removed ID.
    pairs = list(_pairs(collection))
    if not pairs:
        return 0, 0
    users = bpy.data.user_map(subset=[copy for _, copy in pairs])
    bases = {base for base, _ in pairs}
    safe = [(base, copy) for base, copy in pairs
            if copy not in bases and all(editable(owner) for owner in users.get(copy, ()))]
    count = 0
    for base, copy in safe:
        try:
            if not same(base, copy):
                continue
        except (AttributeError, TypeError, ValueError, RuntimeError, BufferError, MemoryError, IndexError):
            # An unreadable image or unrecognized RNA value is never evidence of equality.
            continue
        try:
            had_users = copy.users > 0
            if copy.use_fake_user:  # pasted blocks have one; the original takes it over
                copy.use_fake_user = False
                base.use_fake_user = True
            copy.user_remap(base)
            if had_users:
                count += 1
            if copy.users == 0:
                collection.remove(copy, do_unlink=False)
                if not had_users:
                    count += 1
        except RuntimeError:
            # Keep undo available even when Blender retained the unused ID.
            continue
    return count, len(pairs) - count


class SMART_TABS_OT_clean_duplicates(bpy.types.Operator):
    """Merge identical numbered copies of local materials and images into their originals"""
    bl_idname = "smart_tabs.clean_duplicates"
    bl_label = "Clean Duplicates"
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and bool(bpy.data.materials or bpy.data.images)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=330)

    def draw(self, context):
        col = self.layout.column(align=True)
        col.label(text="Merge identical .001 copies in this file?")
        col.label(text="Materials and images will share the original.")
        col.label(text="Linked data stays untouched.", icon='INFO')

    def execute(self, context):
        images, kept_images = _merge(bpy.data.images, _same_image)
        materials, kept_materials = _merge(bpy.data.materials, _same_material)
        self.report({'INFO'}, f"Merged {materials} materials and {images} images. "
                    f"Kept {kept_images + kept_materials} other copies")
        return {'FINISHED'} if materials or images else {'CANCELLED'}


classes = (SMART_TABS_OT_clean_duplicates,)
