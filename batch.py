# SPDX-FileCopyrightText: 2026 Graph Dev
# SPDX-License-Identifier: GPL-3.0-or-later

import bpy
from bpy.props import (
    BoolProperty, CollectionProperty, EnumProperty, FloatProperty,
    FloatVectorProperty, IntProperty, PointerProperty,
)
from mathutils import Quaternion

# Each modifier setting targets the first matching modifier in stack order.
_MODIFIERS = {
    'BEVEL_WIDTH': ('BEVEL', 'width', "Bevel Width"),
    'BEVEL_SEGMENTS': ('BEVEL', 'segments', "Bevel Segments"),
    'SUBDIV': ('SUBSURF', 'levels', "Subdivision Levels"),
    'SUBDIV_RENDER': ('SUBSURF', 'render_levels', "Render Levels"),
    'SOLIDIFY': ('SOLIDIFY', 'thickness', "Solidify Thickness"),
    'ARRAY': ('ARRAY', 'count', "Array Count"),
    'DISPLACE': ('DISPLACE', 'strength', "Displace Strength"),
}
_DATA = {
    'POWER': ('LIGHT', 'energy', "Light Power"),
    'COLOR': ('LIGHT', 'color', "Light Color"),
    'LENS': ('CAMERA', 'lens', "Camera Lens"),
    'SIZE': ('FONT', 'size', "Text Size"),
    'SMOOTH': ('MESH', None, "Shade Smooth"),
}
_COLLECTIONS = {'LIGHT': "lights", 'MESH': "meshes", 'FONT': "curves", 'CAMERA': "cameras"}
_FLAGS = {
    'show_in_front': "In Front", 'show_wire': "Wireframe", 'show_name': "Show Name",
    'hide_viewport': "Disable in Viewports", 'hide_render': "Hide in Render",
    'hide_select': "Disable Selection",
}
_DISPLAY = ('BOUNDS', 'WIRE', 'SOLID', 'TEXTURED')
_TRANSFORMS = ('location', 'rotation', 'scale')
_SETTINGS = (
    [(key, key.title(), "Change one local axis") for key in _TRANSFORMS]
    + [None, ('display_type', "Display As", "Change the viewport drawing style")]
    + [(key, label, "") for key, label in _FLAGS.items()]
    + [None] + [(key, label, "") for key, (_, _, label) in _DATA.items()]
    + [None] + [(key, label, "Change the first matching modifier")
                for key, (_, _, label) in _MODIFIERS.items()]
)


def editable(block):
    return (block is not None and not block.library and not block.override_library
            and getattr(block, "is_editable", True))


def object_selection(context):
    return context.mode == 'OBJECT' and bool(getattr(context, "selected_objects", None))


def _transform(obj, op):
    axis = 'XYZ'.index(op.axis)
    rotation = op.setting == 'rotation'
    mode = obj.rotation_mode
    if rotation:
        if mode == 'QUATERNION':
            vector = obj.rotation_quaternion.to_euler()
        elif mode == 'AXIS_ANGLE':
            angle, *direction = obj.rotation_axis_angle
            vector = Quaternion(direction, angle).to_euler()
        else:
            vector = obj.rotation_euler.copy()
    else:
        vector = getattr(obj, op.setting).copy()
    before = vector[axis]
    vector[axis] = op.adjust(before, op.angle if rotation else op.value)
    if vector[axis] == before:
        return False
    if not rotation:
        setattr(obj, op.setting, vector)
    elif mode == 'QUATERNION':
        obj.rotation_quaternion = vector.to_quaternion()
    elif mode == 'AXIS_ANGLE':
        direction, angle = vector.to_quaternion().to_axis_angle()
        obj.rotation_axis_angle = (angle, *direction)
    else:
        obj.rotation_euler = vector
    return True


def _apply(target, prop, op):
    key = op.setting
    if key in _TRANSFORMS:
        return _transform(target, op)
    if key == 'SMOOTH':
        faces = target.polygons
        old = [False] * len(faces)
        faces.foreach_get("use_smooth", old)
        new = ([not flag for flag in old] if op.mode == 'OFFSET'
               else [op.enabled] * len(old))
        if new == old:
            return False
        faces.foreach_set("use_smooth", new)
        target.update()
        return True
    if not hasattr(target, prop) or target.is_property_readonly(prop):
        return False
    old = getattr(target, prop)
    if key == 'COLOR':
        old = tuple(old)
        new = tuple(op.adjust(v, c) for v, c in zip(old, op.delta if op.mode == 'OFFSET' else op.color))
    elif key in _FLAGS:
        new = not old if op.mode == 'OFFSET' else op.enabled
    elif key == 'display_type':
        new = (_DISPLAY[(_DISPLAY.index(old) + op.steps) % len(_DISPLAY)]
               if op.mode == 'OFFSET' else op.display)
    else:
        new = op.adjust(old, op.steps if isinstance(old, int) else op.value)
    if new == old:
        return False
    setattr(target, prop, new)
    current = getattr(target, prop)
    return (tuple(current) if key == 'COLOR' else current) != old


def _targets(objects, key):
    groups = {}
    for obj in objects:
        if not editable(obj):
            continue
        if key in _DATA:
            kind, prop, _ = _DATA[key]
            if obj.type != kind or not editable(obj.data):
                continue
            groups.setdefault(obj.data, []).append(obj)
        elif key in _MODIFIERS:
            kind, prop, _ = _MODIFIERS[key]
            mod = next((m for m in obj.modifiers if m.type == kind), None)
            if mod:
                yield mod, prop, [obj]
        else:
            yield obj, key, [obj]
    for data, owners in groups.items():
        yield data, _DATA[key][1], owners


class SMART_TABS_OT_multi_edit(bpy.types.Operator):
    """Change a setting on selected objects that have it, once per shared data block"""
    bl_idname = "smart_tabs.multi_edit"
    bl_label = "Multi-edit"
    bl_options = {'REGISTER', 'UNDO'}

    setting: EnumProperty(name="Setting", items=_SETTINGS)
    mode: EnumProperty(name="Mode", items=[
        ('SET', "Set", "Use the same value on every object"),
        ('OFFSET', "Offset", "Add to each value, or invert each switch"),
    ])
    axis: EnumProperty(name="Axis", items=[(a, a, "") for a in 'XYZ'])
    angle: FloatProperty(name="Angle", subtype='ANGLE')
    value: FloatProperty(name="Value", precision=4)
    steps: IntProperty(name="Steps", default=1)
    enabled: BoolProperty(name="Enabled", default=True)
    display: EnumProperty(name="Display", items=[(k, k.title(), "") for k in _DISPLAY])
    color: FloatVectorProperty(name="Color", subtype='COLOR', min=0, max=1, default=(1, 1, 1))
    delta: FloatVectorProperty(name="RGB Offset", min=-1, max=1)

    @classmethod
    def poll(cls, context):
        return object_selection(context)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=310)

    def draw(self, context):
        layout = self.layout
        key = self.setting
        layout.prop(self, "setting")
        layout.prop(self, "mode", expand=True)
        if key in _TRANSFORMS:
            layout.prop(self, "axis", expand=True)
        if key in _FLAGS or key == 'SMOOTH':
            if self.mode == 'OFFSET':
                layout.label(text="Invert each current switch")
            else:
                layout.prop(self, "enabled")
        elif key == 'COLOR':
            layout.prop(self, "delta" if self.mode == 'OFFSET' else "color")
        elif key == 'display_type':
            layout.prop(self, "steps" if self.mode == 'OFFSET' else "display")
        elif key in {'SUBDIV', 'SUBDIV_RENDER', 'BEVEL_SEGMENTS', 'ARRAY'}:
            layout.prop(self, "steps", text="Value")
        else:
            layout.prop(self, "angle" if key == 'rotation' else "value")
        if key in _MODIFIERS:
            layout.label(text="First matching modifier per object")

    def adjust(self, old, amount):
        return old + amount if self.mode == 'OFFSET' else amount

    def execute(self, context):
        objects = list(context.selected_objects)
        changed = failed = 0
        for target, prop, owners in _targets(objects, self.setting):
            private = None
            try:
                if self.setting in _DATA and target.users > len(owners):
                    private = target.copy()
                if _apply(private or target, prop, self):
                    for obj in owners:
                        if private:
                            obj.data = private
                        changed += 1
            except (AttributeError, TypeError, ValueError, RuntimeError, OverflowError):
                failed += 1
            finally:
                if private and not private.users:
                    getattr(bpy.data, _COLLECTIONS[owners[0].type]).remove(private)
        message = f"Changed {changed} of {len(objects)} selected objects"
        if failed:
            message += f". Could not edit {failed} settings"
        elif not changed:
            message += ". No matching values needed a change"
        self.report({'INFO'} if changed and not failed else {'WARNING'}, message)
        return {'FINISHED'} if changed else {'CANCELLED'}


class TAB_PG_solo_item(bpy.types.PropertyGroup):
    obj: PointerProperty(type=bpy.types.Object)
    hidden: BoolProperty()


class SMART_TABS_OT_solo(bpy.types.Operator):
    """Show only selected objects in this view layer, or restore its previous eye switches"""
    bl_idname = "smart_tabs.solo"
    bl_label = "Toggle Solo"
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return (context.mode == 'OBJECT' and editable(context.scene)
                and (bool(context.view_layer.smart_tabs_solo) or object_selection(context)))

    def execute(self, context):
        layer = context.view_layer
        snapshot = layer.smart_tabs_solo
        restoring = bool(snapshot)
        if not restoring:
            selected = set(context.selected_objects)
            try:
                for obj in layer.objects:
                    entry = snapshot.add()
                    entry.obj = obj
                    entry.hidden = obj.hide_get(view_layer=layer)
            except (RuntimeError, AttributeError, TypeError):
                snapshot.clear()
                self.report({'WARNING'}, "Could not store visibility for this view layer")
                return {'CANCELLED'}

        members = set(layer.objects)
        skipped = 0
        for entry in snapshot:
            obj = entry.obj
            if obj not in members:
                continue
            try:
                hide = entry.hidden if restoring else obj not in selected
                if obj.hide_get(view_layer=layer) != hide:
                    obj.hide_set(hide, view_layer=layer)
            except RuntimeError:
                skipped += 1
        if restoring and not skipped:
            snapshot.clear()
        if skipped:
            self.report({'WARNING'}, f"Could not change {skipped} objects. Press Restore to retry")
        return {'FINISHED'}


class VIEW3D_PT_smart_tabs_tools(bpy.types.Panel):
    bl_label = "Tools"
    bl_parent_id = "VIEW3D_PT_smart_tabs_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Smart Tabs"

    def draw(self, context):
        layout = self.layout
        row = layout.row(align=True)
        row.operator("smart_tabs.multi_edit", text="Multi-edit", icon='PREFERENCES')
        restore = bool(context.view_layer.smart_tabs_solo)
        row.operator("smart_tabs.solo", text="Restore" if restore else "Solo",
                     icon='HIDE_OFF' if restore else 'HIDE_ON', depress=restore)
        col = layout.column(align=True)
        split = col.split(factor=1 / 3, align=True)
        split.label(text="Origin to")
        split.operator("smart_tabs.origin_to", text="Center", icon='OBJECT_ORIGIN').side = 'CENTER'
        for sides in (('TOP', 'FRONT', 'LEFT'), ('BOTTOM', 'BACK', 'RIGHT')):
            row = col.row(align=True)
            for side in sides:
                row.operator("smart_tabs.origin_to", text=side.title()).side = side
        layout.operator("smart_tabs.clean_duplicates", icon='TRASH')
        row = layout.row(align=True)
        row.operator("smart_tabs.save_version", icon='FILE_TICK')
        row.menu("VIEW3D_MT_smart_tabs_versions", text="Versions", icon='FILE_FOLDER')


classes = (
    TAB_PG_solo_item,
    SMART_TABS_OT_solo,
    SMART_TABS_OT_multi_edit,
    VIEW3D_PT_smart_tabs_tools,
)


def register_properties():
    bpy.types.ViewLayer.smart_tabs_solo = CollectionProperty(type=TAB_PG_solo_item, options={'HIDDEN'})


def unregister_properties():
    del bpy.types.ViewLayer.smart_tabs_solo
