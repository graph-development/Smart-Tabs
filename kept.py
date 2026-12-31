# SPDX-FileCopyrightText: 2026 Graph Dev
# SPDX-License-Identifier: GPL-3.0-or-later
"""Kept copies: the hidden .blend files that hold a tab's unsaved changes.

A kept copy is written the way Blender writes its own auto-save files: it carries the path of
the project it belongs to, and Recover Auto Save opens it as that project. While a kept copy is
in the window, bpy.data.filepath is therefore the real project. Saving, Save As, renders,
simulation caches and relative (//) paths all behave as if the project itself were open.
"""

import fnmatch
import hashlib
import json
import os
import shutil
import struct
import sys
import uuid
from array import array

import bpy

HEAD_SIZE = 1 << 20         # the file's path is stored well within the first megabyte
PATH_OFFSET, PATH_SIZE = 80, 1024   # FileGlobal.filepath, right after the build hash at 64
COMPRESS_FLAG = 1 << 1      # G_FILE_COMPRESS, in FileGlobal.fileflags at 48
MARK = b"\0SmartTabs2\0"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
ZSTD_SEEK_END = b"\xb1\xea\x92\x8f"

# Identifies this running Blender, so a second one never takes over a copy that is in use here.
INSTANCE = uuid.uuid4().hex[:8]
_lock_file = None


# -------------------------------------------------------------------
# The path stored inside a .blend file
# -------------------------------------------------------------------

def _global_block(head):
    """Return the offset and size of the GLOB block's data in an uncompressed .blend."""
    if head[:7] != b"BLENDER":
        raise ValueError("not an uncompressed .blend file")
    if head[7:9] == b"17":
        pos, block, length_at = 17, struct.Struct("<4siQqq"), 3
    else:
        pos, block, length_at = 12, struct.Struct("<4siQii"), 1
    while pos + block.size <= len(head):
        fields = block.unpack_from(head, pos)
        length = fields[length_at]
        pos += block.size
        if fields[0] == b"GLOB":
            if length < PATH_OFFSET + PATH_SIZE or pos + length > len(head):
                break
            return pos, length
        if length < 0:
            break
        pos += length
    raise ValueError("no file information found in the .blend file")


def _stamp(path, project, compress, info):
    """Store the project's path (empty for an Untitled tab) in a copy this Blender just wrote."""
    with open(path, "r+b") as f:
        head = f.read(HEAD_SIZE)
        pos, _length = _global_block(head)
        build = head[pos + 64:pos + PATH_OFFSET].rstrip(b"\0").lower()
        wanted = bpy.app.build_hash
        wanted = (wanted if isinstance(wanted, bytes) else wanted.encode()).lower()
        if build != wanted[:len(build)] or not build:
            raise ValueError("this Blender version stores its files in a way Smart Tabs does not know yet")
        value = os.fsencode(project)
        if len(value) >= PATH_SIZE - 100:
            raise ValueError("the path of the project is too long")
        for keys in (("i", "h", "e", "n", "p"), ("i", "h", "e", "n"), ("i", "h", "e")):
            tail = MARK + json.dumps({k: info[k] for k in keys if info.get(k)}, separators=(",", ":")).encode()
            if len(value) + len(tail) < PATH_SIZE:
                break
        f.seek(pos + PATH_OFFSET)
        f.write((value + tail).ljust(PATH_SIZE, b"\0"))
        flags, = struct.unpack_from("<i", head, pos + 48)
        flags = flags | COMPRESS_FLAG if compress else flags & ~COMPRESS_FLAG
        f.seek(pos + 48)
        f.write(struct.pack("<i", flags))


def describe(path):
    """What a kept copy says about itself, or None for one written before version 1.3.1.

    "project" is the .blend file it belongs to, "n" the tab's name, "i" the Blender that wrote it,
    "h" the settings folder it was written for, "p" the images with unsaved paint and "e" is set
    for a new project nobody has worked in yet.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(HEAD_SIZE)
        pos, _length = _global_block(head)
        project, mark, rest = head[pos + PATH_OFFSET:pos + PATH_OFFSET + PATH_SIZE].partition(MARK)
        if not mark:
            return None
        info = json.loads(rest.rstrip(b"\0").decode())
        info["project"] = os.fsdecode(project)
        return info
    except (OSError, ValueError):
        return None


def is_compressed(path):
    try:
        with open(path, "rb") as f:
            magic = f.read(4)
    except OSError:
        return False
    return magic == ZSTD_MAGIC or magic[:2] == b"\x1f\x8b"


def is_complete(path):
    """True if a .blend file was written to its end (a full disk leaves it cut off)."""
    try:
        with open(path, "rb") as f:
            magic = f.read(7)
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - 64))
            tail = f.read()
    except OSError:
        return False
    if magic == b"BLENDER":
        return b"ENDB" in tail
    if magic[:4] == ZSTD_MAGIC:
        return tail.endswith(ZSTD_SEEK_END)
    return magic[:2] == b"\x1f\x8b"


# -------------------------------------------------------------------
# Writing a kept copy, and writing it into the project
# -------------------------------------------------------------------

def home_id():
    """Short id of this Blender's settings folder (a custom Data Folder can be shared by several)."""
    folder = bpy.utils.user_resource('CONFIG')
    return hashlib.sha256(os.path.normcase(os.path.normpath(folder)).encode()).hexdigest()[:8]


def write(save_copy, folder, uid, project, name, untouched=False):
    """Write the window's content as a new kept copy and return its path.

    Each copy gets a new file name, so the previous one stays intact until this one is complete.
    Raises an error, and leaves the images as they were, if the copy could not be written.
    """
    hold_lock()
    path = os.path.join(folder, f"{uid}-{uuid.uuid4().hex[:4]}.blend")
    painted = pack_painted_images()
    try:
        save_copy(path, relative_remap=False, compress=False)
        if project and os.path.exists(project):
            compress = is_compressed(project)
        else:
            compress = bpy.context.preferences.filepaths.use_file_compression
        info = {"i": INSTANCE, "h": home_id(), "n": name, "p": painted, "e": int(untouched)}
        _stamp(path, project, compress, info)
        if not is_complete(path):
            raise OSError("the copy is not complete, the disk may be full")
    except Exception:
        unpack_painted_images(painted)
        delete(path)
        raise
    return path, painted


def delete(path):
    """Delete a kept copy, and the .blend1 that versions before 1.3.1 left beside it."""
    for p in (path, path + "1"):
        try:
            os.remove(p)
        except OSError:
            pass


def _write_compressed(src, head, dst):
    """Write a .blend the way Blender compresses it: 1 MB Zstandard frames and a seek table."""
    import zstandard

    packer = zstandard.ZstdCompressor(level=3)
    frames = []
    chunk = head
    while chunk:
        packed = packer.compress(chunk)
        dst.write(packed)
        frames.append((len(packed), len(chunk)))
        chunk = src.read(HEAD_SIZE)
    dst.write(struct.pack("<II", 0x184D2A5E, 8 * len(frames) + 9))
    for sizes in frames:
        dst.write(struct.pack("<II", *sizes))
    dst.write(struct.pack("<IB", len(frames), 0) + ZSTD_SEEK_END)


def publish(kept, project, remap_copy):
    """Write a kept copy into its project without opening it.

    The new file is finished and checked beside the project before it takes its place, so a full
    disk or a crash never harms the project. The old version stays as .blend1.
    remap_copy(src, dst) handles copies from before 1.3.1, whose relative paths start elsewhere.
    """
    if not is_complete(kept):
        raise OSError("the kept changes can't be read")
    project = os.path.realpath(project)
    folder = os.path.dirname(project)
    exists = os.path.exists(project)
    if exists and not os.access(project, os.W_OK):
        raise OSError("the file is read-only")
    temp = os.path.join(folder, f".smart-tabs-{uuid.uuid4().hex}.blend")
    try:
        if describe(kept) is None:
            remap_copy(kept, temp)
        else:
            files = bpy.context.preferences.filepaths
            compress = is_compressed(project) if exists else files.use_file_compression
            try:
                import zstandard  # noqa: F401
            except ImportError:
                compress = False
            with open(kept, "rb") as src, open(temp, "wb") as dst:
                head = bytearray(src.read(HEAD_SIZE))
                pos, _length = _global_block(head)
                head[pos + PATH_OFFSET:pos + PATH_OFFSET + PATH_SIZE] = bytes(PATH_SIZE)
                if compress:
                    _write_compressed(src, bytes(head), dst)
                else:
                    dst.write(head)
                    shutil.copyfileobj(src, dst, HEAD_SIZE)
                dst.flush()
                os.fsync(dst.fileno())
        if not is_complete(temp):
            raise OSError("the new file is not complete, the disk may be full")
        if exists:
            shutil.copymode(project, temp)
        _swap_in(temp, project, exists)
    finally:
        delete(temp)


def _swap_in(temp, project, exists):
    backup = project + "1"
    if not exists or bpy.context.preferences.filepaths.save_version < 1:
        os.replace(temp, project)
        return
    os.replace(project, backup)
    try:
        os.replace(temp, project)
    except OSError:
        os.replace(backup, project)
        raise


# -------------------------------------------------------------------
# Opening
# -------------------------------------------------------------------

def script_options(project):
    """Tell Blender whether the next file may run its scripts.

    Without this Blender reuses the answer for the file opened before, so allowing the scripts
    of one project would also allow them for the next tab.
    """
    preferences = bpy.context.preferences
    allowed = preferences.filepaths.use_scripts_auto_execute
    args = sys.argv[:sys.argv.index("--")] if "--" in sys.argv else sys.argv
    for arg in args:
        if arg in {"-y", "--enable-autoexec"}:
            allowed = True
        elif arg in {"-Y", "--disable-autoexec"}:
            allowed = False
    folder = os.path.normcase(os.path.dirname(project)) + os.sep if project else ""
    for entry in preferences.autoexec_paths:
        if not entry.path or not folder:
            continue
        blocked = os.path.normcase(bpy.path.abspath(entry.path))
        if entry.use_glob:
            hit = fnmatch.fnmatch(folder, blocked)
        else:
            hit = folder.startswith(os.path.join(blocked, ""))
        if hit:
            allowed = False
    return {"use_scripts": allowed}


def open_as_project(path, project, load_ui, set_load_ui):
    """Open a kept copy as its project (bpy.data.filepath becomes the project's path)."""
    if set_load_ui:
        # Recover Auto Save has no Load UI option, it goes by the last file that was opened. A
        # file that does not exist sets it without loading anything.
        try:
            bpy.ops.wm.open_mainfile(filepath=path + ".layout", load_ui=load_ui)
        except RuntimeError:
            pass
    bpy.ops.wm.recover_auto_save(filepath=path, **script_options(project))


# -------------------------------------------------------------------
# Unsaved paint: a .blend file stores only packed images
# -------------------------------------------------------------------

def painted_images():
    return [img for img in bpy.data.images
            if img.is_dirty and not img.library and img.source in {'FILE', 'GENERATED', 'TILED'}
            and img.type not in {'RENDER_RESULT', 'COMPOSITING'}]


def pack_painted_images():
    """Pack images with unsaved paint. Returns those whose image file should come back later."""
    external = []
    try:
        for img in painted_images():
            has_file = img.source == 'FILE' and img.filepath and not img.packed_file
            img.pack()
            if has_file:
                external.append(img.name)
    except Exception:
        unpack_painted_images(external)
        raise
    return external


def unpack_painted_images(names):
    """Turn packed paint back into an image file with unsaved changes, as it was before."""
    for name in names or ():
        img = bpy.data.images.get(name)
        if not img or not img.packed_file or not os.path.exists(bpy.path.abspath(img.filepath)):
            continue        # stays packed: the paint is safe in the .blend file
        try:
            size = tuple(img.size)
            pixels = array("f", bytes(4 * len(img.pixels)))
            img.pixels.foreach_get(pixels)
            img.unpack(method='REMOVE')
            if tuple(img.size) != size:
                img.scale(*size)
            img.pixels.foreach_set(pixels)
            img.update()
        except Exception as exc:
            print(f"[Smart Tabs] could not restore the unsaved paint of '{name}': {exc}")


def save_painted_images():
    """Save changed images to their files, or pack those that have none."""
    for img in painted_images():
        try:
            if img.filepath and not img.packed_file:
                img.save()
                continue
        except RuntimeError:
            pass
        img.pack()


# -------------------------------------------------------------------
# Which running Blender owns a copy
# -------------------------------------------------------------------

def lock_dir():
    return bpy.utils.user_resource('CONFIG', path="graph_team/smart_tabs/open", create=True)


def _try_lock(f):
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def hold_lock():
    """Mark this Blender as running. The system releases the lock even after a crash."""
    global _lock_file
    if _lock_file:
        return
    try:
        f = open(os.path.join(lock_dir(), INSTANCE + ".lock"), "w")
        if _try_lock(f):
            _lock_file = f
            with open(os.path.join(lock_dir(), INSTANCE + ".pid"), "w", encoding="utf-8") as pid:
                pid.write(str(os.getpid()))
        else:
            f.close()
    except OSError as exc:
        print(f"[Smart Tabs] could not mark this Blender as running: {exc}")


def release_lock():
    global _lock_file
    if _lock_file:
        path = _lock_file.name
        _lock_file.close()
        _lock_file = None
        for name in (path, os.path.splitext(path)[0] + ".pid"):
            try:
                os.remove(name)
            except OSError:
                pass


def used_elsewhere(info):
    """True if another running Blender wrote this kept copy."""
    owner = (info or {}).get("i", "")
    if not owner or owner == INSTANCE:
        return False
    path = os.path.join(lock_dir(), os.path.basename(owner) + ".lock")
    try:
        with open(path, "r+") as f:
            if not _try_lock(f):
                return True
        os.remove(path)     # left behind by a crash
        os.remove(os.path.splitext(path)[0] + ".pid")
    except OSError:
        pass
    return False
