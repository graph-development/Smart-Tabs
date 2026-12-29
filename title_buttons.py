"""The two buttons in the panel title of every Graph Dev add-on: report a bug, and the user guide.

The same file is in every add-on; change it in "Shared Design" and copy it. The icons are Material Symbols
by Google (Apache License 2.0, see title_icons/).
"""

import os

import bpy
import bpy.utils.previews

_folder = os.path.join(os.path.dirname(__file__), "title_icons")
_previews = None


def _icon(name, fallback):
    global _previews
    text = bpy.context.preferences.themes[0].user_interface.wcol_tool.text
    key = name + "_dark" if sum(text) / 3 < 0.5 else name       # dark icons for a light theme
    path = os.path.join(_folder, key + ".png")
    if not os.path.isfile(path):
        return {"icon": fallback}
    if _previews is None:
        _previews = bpy.utils.previews.new()
    if key not in _previews:
        _previews.load(key, path, 'IMAGE').icon_size[:]         # reading the size loads it now, so nothing blinks
    return {"icon_value": _previews[key].icon_id}


def draw(row, bug_url, guide_url):
    """Both buttons, then room before Blender's dots. Give it a row with align=True."""
    row.operator("wm.url_open", text="", emboss=False, **_icon("bug_report", 'URL')).url = bug_url
    row.operator("wm.url_open", text="", emboss=False, **_icon("help", 'QUESTION')).url = guide_url
    row.separator(factor=0.7)


def unregister():
    global _previews
    if _previews is not None:
        bpy.utils.previews.remove(_previews)
    _previews = None
