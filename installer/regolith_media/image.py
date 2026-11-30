"""Read-only access to an image archive written by regolith-minimal-rootfs."""

import hashlib
import posixpath
import tarfile

from .common import Failure


def normalize(name):
    """Archive member name -> absolute path inside the image ("/" for the root)."""
    name = name.strip("/")
    if name in ("", "."):
        return "/"
    if name.startswith("./"):
        name = name[2:]
    path = posixpath.normpath("/" + name)
    return path


class Image:
    """An uncompressed tar archive of a root filesystem, indexed once."""

    def __init__(self, path):
        self.path = str(path)
        try:
            self.archive = tarfile.open(self.path, "r:")
            self.members = self.archive.getmembers()
        except (OSError, tarfile.TarError, EOFError) as error:
            raise Failure(f"cannot read the image {self.path}: {error}")
        self.by_path = {}
        for member in self.members:
            self.by_path[normalize(member.name)] = member
        for required in ("/etc/passwd", "/etc/group", "/etc/shadow", "/var/lib/dpkg/status"):
            if self.lookup(required) is None:
                raise Failure(f"{self.path} is not a root filesystem image: it has no {required}")
        self.kernel_version = self._kernel_version()

    def fingerprint(self):
        """A digest of every member's header: names, types, sizes, owners,
        modes, times, link targets and extended attributes."""
        digest = hashlib.sha256()
        for m in self.members:
            xattrs = sorted((k, v) for k, v in m.pax_headers.items() if k.startswith("SCHILY.xattr."))
            digest.update(repr((m.name, m.type, m.size, m.mode, m.uid, m.gid, int(m.mtime),
                                m.linkname, m.devmajor, m.devminor, xattrs)).encode("utf-8", "surrogateescape"))
        return digest.digest()

    def _kernel_version(self):
        versions = sorted(
            path[len("/boot/vmlinuz-"):]
            for path, member in self.by_path.items()
            if path.startswith("/boot/vmlinuz-") and member.isfile()
        )
        usable = [v for v in versions if self.lookup(f"/boot/initrd.img-{v}") is not None]
        if not usable:
            raise Failure(f"{self.path} holds no kernel with an initial ramdisk")
        return usable[-1]

    # -- path resolution inside the image ---------------------------------

    def resolve(self, path, follow_last=True, depth=0):
        """Canonical path of PATH inside the image, following its symlinks."""
        if depth > 40:
            raise Failure(f"too many levels of symbolic links in the image at {path}")
        parts = [part for part in path.split("/") if part]
        current = "/"
        for index, part in enumerate(parts):
            candidate = posixpath.join(current, part)
            member = self.by_path.get(candidate)
            last = index == len(parts) - 1
            if member is not None and member.issym() and (follow_last or not last):
                target = member.linkname
                base = "/" if target.startswith("/") else current
                rest = "/".join(parts[index + 1:])
                joined = posixpath.normpath(posixpath.join(base, target, rest) if rest
                                            else posixpath.join(base, target))
                return self.resolve(joined, follow_last, depth + 1)
            current = candidate
        return current

    def lookup(self, path, follow=True):
        """The member at PATH (following links), or None."""
        return self.by_path.get(self.resolve(path, follow_last=follow))

    def read(self, path):
        member = self.lookup(path)
        if member is None:
            raise Failure(f"the image has no {path}")
        if member.islnk():
            member = self.by_path.get(normalize(member.linkname))
        if member is None or not member.isfile():
            raise Failure(f"{path} in the image is not a regular file")
        handle = self.archive.extractfile(member)
        return handle.read()

    def text(self, path):
        return self.read(path).decode("utf-8", errors="surrogateescape")

    def exists(self, path):
        return self.lookup(path) is not None

    def is_file(self, path):
        member = self.lookup(path)
        return member is not None and (member.isfile() or member.islnk())

    def listdir(self, path):
        """Names directly under the directory PATH."""
        base = self.resolve(path)
        prefix = base.rstrip("/") + "/"
        names = set()
        for candidate in self.by_path:
            if candidate.startswith(prefix) and candidate != base:
                names.add(candidate[len(prefix):].split("/", 1)[0])
        return sorted(names)

    def walk_prefix(self, path):
        """Members under the directory PATH (not following links), in archive order."""
        base = self.resolve(path)
        prefix = base.rstrip("/") + "/"
        return [m for m in self.members if normalize(m.name).startswith(prefix)]
