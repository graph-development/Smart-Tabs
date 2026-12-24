# SPDX-FileCopyrightText: 2026 Graph Dev
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy
from bpy.props import EnumProperty
from mathutils import Matrix, Vector

from .batch import editable, object_selection


# Where each side is in the box around the object: -1 low, 0 middle, 1 high on X, Y and Z.
SIDES = {
    'CENTER': (0, 0, 0), 'TOP': (0, 0, 1), 'BOTTOM': (0, 0, -1), 'FRONT': (0, -1, 0),
    'BACK': (0, 1, 0), 'LEFT': (-1, 0, 0), 'RIGHT': (1, 0, 0),
}


# Only allow modifiers whose result translates with the input geometry.
_TRANSLATABLE = {'BEVEL', 'SUBSURF', 'SOLIDIFY', 'TRIANGULATE', 'EDGE_SPLIT',
                 'WEIGHTED_NORMAL', 'SMOOTH', 'WELD', 'WIREFRAME'}


def _supported(obj, children):
    if (obj.type not in {'MESH', 'CURVE', 'SURFACE'} or not editable(obj)
            or not editable(obj.data) or obj.constraints or obj.animation_data
            or obj.rigid_body or obj.instance_type != 'NONE'
            or any(mod.type not in _TRANSLATABLE for mod in obj.modifiers)):
        return False
    if obj.type == 'CURVE' and obj.data.dimensions == '2D':
        return False
    return all(editable(child) and child.parent_type == 'OBJECT' for child in children)


def _offset(obj, depsgraph, side, space):
    """The point in the middle of a side, in the object's own coordinates."""
    evaluated = obj.evaluated_get(depsgraph)
    turn = evaluated.matrix_world.copy() if space == 'WORLD' else Matrix.Identity(4)
    inverse = turn.inverted()
    mesh = evaluated.to_mesh()
    try:
        if not mesh or not mesh.vertices:
            return None
        low = turn @ mesh.vertices[0].co
        high = low.copy()
        for vertex in mesh.vertices:
            for axis, value in enumerate(turn @ vertex.co):
                low[axis] = min(low[axis], value)
                high[axis] = max(high[axis], value)
        return inverse @ Vector([(a + b + (b - a) * k) / 2 for a, b, k in zip(low, high, SIDES[side])])
    finally:
        evaluated.to_mesh_clear()


def _move(obj, children, offset):
    # Work in local coordinates to preserve the original rotation, scale,
    # delta transforms and any shear inherited from a parent.
    old_location = obj.location.copy()
    new_location = old_location + obj.matrix_basis.to_3x3() @ offset
    inverses = [(child, child.matrix_parent_inverse.copy()) for child in children]
    shift = Matrix.Translation(-offset)
    original = obj.data
    data = original.copy() if original.users > 1 else original
    shifted = False
    try:
        data.transform(shift, shape_keys=True)
        shifted = True
        if data != original:
            obj.data = data
        obj.location = new_location
        for child, inverse in inverses:
            child.matrix_parent_inverse = shift @ inverse
        if obj.type == 'MESH':
            data.update()
    except (RuntimeError, TypeError, ValueError, AttributeError):
        obj.location = old_location
        for child, inverse in inverses:
            child.matrix_parent_inverse = inverse
        if data != original:
            obj.data = original
            collection = bpy.data.meshes if obj.type == 'MESH' else bpy.data.curves
            collection.remove(data)
        elif shifted:
            data.transform(Matrix.Translation(offset), shape_keys=True)
        raise


class SMART_TABS_OT_origin_to(bpy.types.Operator):
    """Move the origin of the selected objects. The objects stay where they are"""
    bl_idname = "smart_tabs.origin_to"
    bl_label = "Origin To"
    bl_options = {'REGISTER', 'UNDO'}

    side: EnumProperty(name="Side", items=[
        (side, side.title(), "") for side in SIDES], options={'SKIP_SAVE'})
    space: EnumProperty(name="Sides Of", items=[
        ('WORLD', "World", "Front is the side you see in the front view"),
        ('LOCAL', "Object", "The object's own sides, also when it is turned"),
    ], options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        where = "center" if properties.side == 'CENTER' else f"middle of the {properties.side.lower()} side"
        return f"Move the origin to the {where} of each selected object. The object stays where it is"

    @classmethod
    def poll(cls, context):
        return object_selection(context) and any(
            obj.type in {'MESH', 'CURVE', 'SURFACE'} for obj in context.selected_objects)

    def execute(self, context):
        selected = list(context.selected_objects)
        depsgraph = context.evaluated_depsgraph_get()
        # Measure everything before changing parents or shared meshes.
        plans, there = [], 0
        children = {obj: [] for obj in selected}
        for child in bpy.data.objects:
            if child.parent in children:
                children[child.parent].append(child)
        for obj in selected:
            if not _supported(obj, children[obj]):
                continue
            try:
                offset = _offset(obj, depsgraph, self.side, self.space)
                if offset is not None and offset.length > 1e-7:
                    plans.append((obj, children[obj], offset))
                elif offset is not None:
                    there += 1
            except (RuntimeError, ValueError, TypeError):
                continue

        moved = 0
        for plan in plans:
            try:
                _move(*plan)
                moved += 1
            except (RuntimeError, TypeError, ValueError, AttributeError):
                continue
        skipped = len(selected) - moved - there
        if skipped:
            self.report({'WARNING'}, f"Moved {moved} of {len(selected)} origins. Skipped {skipped}: "
                        "rigs, animated objects, text, or modifiers that need the old origin")
        elif moved:
            self.report({'INFO'}, f"Moved {moved} origin{'s' if moved > 1 else ''} to the {self.side.lower()}")
        else:
            self.report({'INFO'}, "The origin is already there")
        return {'FINISHED'} if moved or there else {'CANCELLED'}


classes = (SMART_TABS_OT_origin_to,)
