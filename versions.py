# SPDX-FileCopyrightText: 2026 Graph Dev
# SPDX-License-Identifier: GPL-3.0-or-later

import os
import re
import shutil
import uuid

import bpy


def project_path(context):
    from . import get_active_tab_item, get_addon_prefs, is_loaded_from_buffer, is_temp_buffer_path

    current = bpy.data.filepath
    if not current or not is_temp_buffer_path(current):
        return current
    item, _ = get_active_tab_item(get_addon_prefs(context))
    if item and is_loaded_from_buffer(item) and not is_temp_buffer_path(item.filepath):
        return item.filepath
    return ""


def version_files(path):
    directory, name = os.path.split(path)
    stem = re.sub(r"_v[0-9]{3,}$", "", os.path.splitext(name)[0])
    pattern = re.compile(re.escape(stem) + r"_v([0-9]{3,})\.blend$")
    matches = []
    with os.scandir(directory) as entries:
        for entry in entries:
            match = pattern.fullmatch(entry.name)
            if match and not entry.name.startswith("._") and entry.is_file(follow_symlinks=False):
                matches.append((int(match[1]), entry.path))
    return os.path.join(directory, stem), sorted(matches, reverse=True)


def _publish(source, destination):
    # Hard links publish the finished copy atomically. Some removable disks
    # lack them, so fall back to exclusive creation there.
    try:
        os.link(source, destination)
    except FileExistsError:
        raise
    except OSError:
        with open(source, "rb") as src:
            dst = open(destination, "xb")
            try:
                with dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
            except OSError:
                os.unlink(destination)
                raise


class SMART_TABS_OT_save_version(bpy.types.Operator):
    """Save a numbered copy beside this project and keep working in the current tab"""
    bl_idname = "smart_tabs.save_version"
    bl_label = "Save Version"

    @classmethod
    def poll(cls, context):
        if not project_path(context):
            cls.poll_message_set("Save this project first")
            return False
        return True

    def execute(self, context):
        from . import internal_save_as_copy

        path = project_path(context)
        try:
            base, versions = version_files(path)
            number = versions[0][0] + 1 if versions else 1
            # Save in the same directory so relative paths remain valid. Never
            # give Blender a numbered destination it could silently overwrite.
            temp = os.path.join(os.path.dirname(path), f".smart-tabs-{uuid.uuid4().hex}.blend")
            try:
                if 'FINISHED' not in internal_save_as_copy(temp, relative_remap=True):
                    raise RuntimeError("Blender cancelled the copy")
                while True:
                    destination = f"{base}_v{number:03d}.blend"
                    try:
                        _publish(temp, destination)
                        break
                    except FileExistsError:
                        number += 1
            finally:
                if os.path.isfile(temp):
                    os.unlink(temp)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, f"Could not save a version: {exc}")
            return {'CANCELLED'}
        self.report({'INFO'}, f"Saved {os.path.basename(destination)}")
        return {'FINISHED'}


class VIEW3D_MT_smart_tabs_versions(bpy.types.Menu):
    bl_label = "Open Version"

    def draw(self, context):
        layout = self.layout
        layout.operator_context = 'EXEC_DEFAULT'
        path = project_path(context)
        if not path:
            layout.label(text="Save this project first")
            return
        try:
            _, versions = version_files(path)
        except OSError:
            layout.label(text="Cannot read the project folder", icon='ERROR')
            return
        if not versions:
            layout.label(text="No versions yet")
        for _, filepath in versions:
            row = layout.row()
            row.enabled = filepath != path
            op = row.operator("smart_tabs.add_blend_tab", text=os.path.basename(filepath), icon='FILE_BLEND')
            op.filepath = filepath
            op.switch_immediately = True


classes = (
    SMART_TABS_OT_save_version,
    VIEW3D_MT_smart_tabs_versions,
)
