# SPDX-FileCopyrightText: 2026 Graph Dev
# SPDX-License-Identifier: GPL-3.0-or-later

from collections import defaultdict, deque

import bpy

from . import node_preview
from .batch import editable


def _size(node):
    if node.bl_idname == 'NodeReroute':
        return 24, 24
    # Dimensions can be zero until the editor has drawn. Normalize measured
    # heights by width to account for scaling on high-DPI displays.
    width = max(node.width, 100)
    measured = node.dimensions
    if measured.x and measured.y:
        height = measured.y * width / measured.x
    else:
        sockets = sum(not s.hide and s.enabled for s in (*node.inputs, *node.outputs))
        height = 110 + sockets * 24
    return width, 44 if node.hide else max(90, height)


def _columns(nodes, incoming, outgoing):
    remaining = {node: len(incoming[node]) for node in nodes}
    ready = deque(n for n in nodes if not remaining[n])
    ranks = dict.fromkeys(nodes, 0)
    columns = defaultdict(list)
    while remaining:
        if not ready:
            # A feedback loop or a link crossing a frame twice. Break the
            # tie for layout only, leaving all real links intact.
            ready.append(min(remaining, key=remaining.get))
        node = ready.popleft()
        del remaining[node]
        columns[ranks[node]].append(node)
        for peer in outgoing[node]:
            if peer in remaining:
                ranks[peer] = max(ranks[peer], ranks[node] + 1)
                remaining[peer] -= 1
                if not remaining[peer]:
                    ready.append(peer)
    return [columns[i] for i in sorted(columns)]


def _pack(nodes, sizes, incoming, outgoing):
    columns = _columns(nodes, incoming, outgoing)
    # Keep nearby branches together. Unconnected nodes follow wired inputs.
    order = {n: i for i, n in enumerate(nodes)}
    for sweep, neighbors in ((columns, incoming), (reversed(columns), outgoing)):
        for column in sweep:
            def priority(node):
                peers = neighbors[node]
                if not peers:
                    return (not (incoming[node] or outgoing[node]), order[node])
                return (False, sum(order[p] for p in peers) / len(peers))

            column.sort(key=priority)
            order.update((n, i) for i, n in enumerate(column))

    positions = {}
    x = 0
    for column in columns:
        y = 0
        width = max(sizes[node][0] for node in column)
        for node in column:
            w, h = sizes[node]
            if node.bl_idname == 'NodeReroute':
                positions[node] = (x + width / 2, y - 38)
                h = 56
            else:
                positions[node] = (x, y)
            y -= h + 64
        x += width + 100
    return positions, x - 100, max(-y + sizes[n][1] for n, (_, y) in positions.items())


def _path(node):
    path = [node]
    while node.parent:
        node = node.parent
        path.append(node)
    path.reverse()
    return path


def _absolute(node):
    if hasattr(node, "location_absolute"):
        return node.location_absolute.copy()
    point = node.location.copy()
    while node.parent:
        node = node.parent
        point += node.location
    return point


def arrange_tree(tree):
    nodes = list(tree.nodes)
    if not nodes:
        return
    children = defaultdict(list)
    paths = {}
    incoming, outgoing = defaultdict(dict), defaultdict(dict)
    for node in nodes:
        children[node.parent].append(node)
        paths[node] = _path(node)
    # Project each link onto the two siblings in its nearest shared frame.
    for link in tree.links:
        for src, dst in zip(paths[link.from_node], paths[link.to_node]):
            if src != dst:
                outgoing[src][dst] = None
                incoming[dst][src] = None
                break

    sizes, offsets, above = {}, {}, {}
    previews = tree.bl_idname == 'ShaderNodeTree' and node_preview.enabled()
    ordered = sorted(nodes, key=lambda n: len(paths[n]))
    for node in reversed(ordered):
        if not children[node]:
            w, h = _size(node)
            if previews and node_preview.has_picture(node):
                # Leave room for the picture that sits on top of the node.
                above[node] = min(node_preview.picture_size(), node.width) + node_preview.GAP
            sizes[node] = (w, h + above.get(node, 0))
            continue
        local, w, h = _pack(children[node], sizes, incoming, outgoing)
        top = max(60, getattr(node, "label_size", 20) + 36)
        for child, (x, y) in local.items():
            offsets[child] = (x + 42, y - top - above.get(child, 0))
        sizes[node] = (w + 84, h + top + 42)
        if not getattr(node, "shrink", True):
            sizes[node] = (max(node.width, w + 84), max(node.height, h + top + 42))

    top_level, _, _ = _pack(children[None], sizes, incoming, outgoing)
    offsets.update((n, (x, y - above.get(n, 0))) for n, (x, y) in top_level.items())
    # Anchor an output so arranging does not send the graph off screen.
    anchor = next((n for n in nodes if getattr(n, "is_active_output", False)), nodes[0])
    origin = _absolute(anchor)
    for ancestor in paths[anchor]:
        origin.x -= offsets[ancestor][0]
        origin.y -= offsets[ancestor][1]
    absolute = {None: origin}
    for node in ordered:
        x, y = offsets[node]
        point = absolute[node.parent].copy()
        point.x += x
        point.y += y
        absolute[node] = point
        if hasattr(node, "location_absolute") and not node.is_property_readonly("location_absolute"):
            node.location_absolute = point
        else:
            node.location = (x, y) if node.parent else point


class SMART_TABS_OT_arrange_nodes(bpy.types.Operator):
    """Arrange the current tree from inputs to outputs while keeping frames and links intact"""
    bl_idname = "smart_tabs.arrange_nodes"
    bl_label = "Auto-Arrange Nodes"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        space = context.space_data
        return bool(space and space.type == 'NODE_EDITOR' and editable(space.edit_tree)
                    and len(space.edit_tree.nodes) > 1)

    def execute(self, context):
        tree = context.space_data.edit_tree
        try:
            arrange_tree(tree)
        except (AttributeError, TypeError, RuntimeError, ValueError) as exc:
            self.report({'WARNING'}, f"Could not arrange this tree: {exc}")
            return {'CANCELLED'}
        self.report({'INFO'}, f"Arranged {len(tree.nodes)} nodes")
        return {'FINISHED'}


def draw_arrange_nodes(self, context):
    self.layout.separator()
    self.layout.operator("smart_tabs.arrange_nodes", icon='NODETREE')


classes = (SMART_TABS_OT_arrange_nodes,)
