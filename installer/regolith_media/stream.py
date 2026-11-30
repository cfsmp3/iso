"""Write an edited copy of an image archive as a tar stream."""

import io
import posixpath
import tarfile

from .common import Failure, Program
from .image import normalize


class Change:
    """New content (or link target) for a path, with optional metadata."""

    def __init__(self, kind, data=b"", linkname="", mode=None, uid=None, gid=None):
        self.kind = kind  # "file", "dir" or "symlink"
        self.data = data
        self.linkname = linkname
        self.mode = mode
        self.uid = uid
        self.gid = gid


def file(data, mode=0o644, uid=0, gid=0):
    return Change("file", data if isinstance(data, bytes) else data.encode(), mode=mode, uid=uid, gid=gid)


def directory(mode=0o755, uid=0, gid=0):
    return Change("dir", mode=mode, uid=uid, gid=gid)


def symlink(target, uid=0, gid=0):
    return Change("symlink", linkname=target, mode=0o777, uid=uid, gid=gid)


def content(data):
    """Replace a file's bytes only, keeping the image's owner and mode."""
    return Change("file", data if isinstance(data, bytes) else data.encode())


TYPES = {"file": tarfile.REGTYPE, "dir": tarfile.DIRTYPE, "symlink": tarfile.SYMTYPE}


def _apply(member, change, now):
    info = tarfile.TarInfo(member.name if member is not None else "")
    if member is not None:
        info.mode, info.uid, info.gid = member.mode, member.uid, member.gid
        info.uname, info.gname = member.uname, member.gname
        info.mtime = member.mtime
        info.pax_headers = {k: v for k, v in member.pax_headers.items()
                            if k.startswith("SCHILY.xattr.") and change.kind == "file"
                            and member.isfile()}
    else:
        info.mtime = now
        info.uname = info.gname = ""
    info.type = TYPES[change.kind]
    if change.mode is not None:
        info.mode = change.mode
    if change.uid is not None:
        info.uid, info.uname = change.uid, ""
    if change.gid is not None:
        info.gid, info.gname = change.gid, ""
    if change.kind == "file":
        info.size = len(change.data)
    elif change.kind == "symlink":
        info.linkname = change.linkname
    return info


def xattrs(info):
    """{name: value bytes} of the extended attributes a member records."""
    return {key[len("SCHILY.xattr."):]: value.encode("utf-8", "surrogateescape")
            for key, value in info.pax_headers.items() if key.startswith("SCHILY.xattr.")}


def write(image, changes, out, now=None, written=None):
    """Copy IMAGE to the binary stream OUT, applying CHANGES {path: Change}.

    Paths not in the image are added after it, parents first, with missing
    parent directories created as root-owned 0755 directories. A parent
    that is a symbolic link in the image (/lib on a merged-/usr system) is
    followed, never replaced by a directory. Added entries carry the time
    NOW (default: the build time), so the stream depends only on its
    inputs. WRITTEN, if given, is called with the path and header of every
    entry written.
    """
    pending = {}
    for path, change in changes.items():
        real = posixpath.join(image.resolve(posixpath.dirname(path)), posixpath.basename(path))
        if real in pending:
            raise Failure(f"{path} is changed twice")
        pending[real] = change
    now = int(Program.epoch if now is None else now)
    seen_dirs = set()
    with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as archive:
        def add(path, info, data=None):
            archive.addfile(info, data)
            if written is not None:
                written(path, info)

        for member in image.members:
            path = normalize(member.name)
            if member.isdir():
                seen_dirs.add(path)
            change = pending.pop(path, None)
            if change is None:
                if member.isfile():
                    add(path, member, image.archive.extractfile(member))
                else:
                    add(path, member)
                continue
            info = _apply(member, change, now)
            add(path, info, io.BytesIO(change.data) if change.kind == "file" else None)
        for path in sorted(pending):
            parts = path.strip("/").split("/")
            for index in range(1, len(parts)):
                parent = "/" + "/".join(parts[:index])
                if parent not in seen_dirs and parent not in pending:
                    info = tarfile.TarInfo("." + parent)
                    info.type, info.mode, info.mtime = tarfile.DIRTYPE, 0o755, now
                    add(parent, info)
                    seen_dirs.add(parent)
            change = pending[path]
            info = _apply(None, change, now)
            info.name = "." + path
            add(path, info, io.BytesIO(change.data) if change.kind == "file" else None)
            if change.kind == "dir":
                seen_dirs.add(path)
