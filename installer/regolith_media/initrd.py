"""Extend the image's initial ramdisk without root and without running it.

The live ISO needs live-boot's scripts, programs and modules in the
ramdisk. This module reads the image's ramdisk, adds programs, modules
and files from the image the way initramfs-tools hooks would, and then
every shared library they need (following RUNPATH, as systemd's private
libraries require), also taken from the image, never from the host.
"""

import posixpath
import stat

from . import elf
from .common import MULTIARCH, Failure
from .cpio import Entry, Initramfs
from .image import normalize

LIBRARY_DIRS = (
    f"/usr/lib/{MULTIARCH}",
    f"/lib/{MULTIARCH}",
    "/usr/lib",
    "/lib",
    "/usr/lib64",
    "/lib64",
)


class RamdiskBuilder:
    def __init__(self, image, workdir):
        self.image = image
        self.workdir = workdir
        self.kver = image.kernel_version
        self.ramdisk = Initramfs(image.read(f"/boot/initrd.img-{self.kver}"), workdir)

    # -- copying from the image ------------------------------------------

    def _in_ramdisk(self, path):
        """The ramdisk entry at PATH itself (its parents may be links), or None."""
        parent, _, name = path.strip("/").rpartition("/")
        real_parent = self.ramdisk.resolve(parent) if parent else ""
        return self.ramdisk.tree.get(f"{real_parent}/{name}" if real_parent else name)

    def copy_path(self, path):
        """Copy PATH from the image, recreating every symlink on the way."""
        for _ in range(40):
            real_parent = self.image.resolve(posixpath.dirname(path))
            canonical = posixpath.join(real_parent, posixpath.basename(path))
            member = self.image.by_path.get(canonical)
            if member is None:
                raise Failure(f"the image has no {path}")
            if member.islnk():
                member = self.image.by_path.get(normalize(member.linkname))
                if member is None:
                    raise Failure(f"broken hard link in the image at {path}")
            if member.issym():
                if self._in_ramdisk(canonical) is None:
                    self.ramdisk.put(canonical, Entry(stat.S_IFLNK | 0o777, member.linkname.encode()))
                target = member.linkname
                path = posixpath.normpath(target if target.startswith("/")
                                          else posixpath.join(real_parent, target))
                continue
            if member.isdir():
                self.ramdisk.add_dirs(canonical + "/x")
            elif self._in_ramdisk(canonical) is None:
                data = self.image.read(canonical)
                self.ramdisk.put(canonical, Entry(stat.S_IFREG | (member.mode & 0o7777), data))
            return
        raise Failure(f"symbolic link loop in the image at {path}")

    def copy_tree(self, path):
        """Copy every file under the directory PATH of the image."""
        for member in self.image.walk_prefix(path):
            name = normalize(member.name)
            if member.isdir():
                self.ramdisk.add_dirs(name + "/x")
            elif member.issym() or member.isfile() or member.islnk():
                self.copy_path(name)

    # -- shared libraries ---------------------------------------------------

    def _search_dirs(self, path, info):
        origin = posixpath.dirname("/" + path.lstrip("/"))
        dirs = [entry.replace("$ORIGIN", origin).replace("${ORIGIN}", origin) for entry in info.runpath]
        return [posixpath.normpath(d) for d in dirs] + list(LIBRARY_DIRS)

    def _present(self, name, dirs):
        return any(self.ramdisk.exists(posixpath.join(d, name)) for d in dirs)

    def complete_libraries(self):
        """Add, from the image, every shared library a ramdisk program needs."""
        added = []
        checked = set()
        while True:
            missing = []
            for path, entry in list(self.ramdisk.tree.items()):
                if not entry.is_file() or path in checked:
                    continue
                checked.add(path)
                info = elf.parse(entry.data)
                if info is None:
                    continue
                if info.interp and not self.ramdisk.exists(info.interp):
                    missing.append((info.interp, None))
                dirs = self._search_dirs(path, info)
                for name in info.needed:
                    if "/" in name:
                        if not self.ramdisk.exists(name):
                            missing.append((name, None))
                    elif not self._present(name, dirs):
                        missing.append((name, dirs))
            if not missing:
                return added
            for name, dirs in missing:
                if dirs is None:
                    source = name
                else:
                    source = next((posixpath.join(d, name) for d in dirs
                                   if self.image.is_file(posixpath.join(d, name))), None)
                    if source is None:
                        raise Failure(f"no library {name} in the image for the initial ramdisk")
                if not self.ramdisk.exists(source):
                    self.copy_path(source)
                    added.append(source)

    def copy_exec(self, path, dest=None):
        """Like initramfs-tools' copy_exec: the program now, its libraries later."""
        if dest and dest.endswith("/"):
            dest = dest + posixpath.basename(path)
        if dest is not None and self.ramdisk.exists(dest):
            return
        if dest is None and self.ramdisk.exists(path):
            return
        if not self.image.is_file(path):
            return
        real = self.image.resolve(path)
        member = self.image.by_path[real]
        data = self.image.read(real)
        self.ramdisk.put(dest or path, Entry(stat.S_IFREG | (member.mode & 0o7777), data))

    def pack(self, level):
        return self.ramdisk.pack(self.workdir, level=level)
