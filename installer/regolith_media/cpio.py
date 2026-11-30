"""Read and write initramfs images (newc cpio, optionally compressed)."""

import posixpath
import stat
import subprocess

from .common import Failure, tool_env

TRAILER = "TRAILER!!!"
COMPRESSORS = (
    (b"\x28\xb5\x2f\xfd", ["zstd", "-dc", "-q"]),
    (b"\x1f\x8b", ["gzip", "-dc"]),
    (b"\xfd7zXZ\x00", ["xz", "-dc"]),
    (b"\x02\x21\x4c\x18", ["lz4", "-dc"]),
    (b"BZh", ["bzip2", "-dc"]),
    (b"\x5d\x00\x00", ["xz", "--format=lzma", "-dc"]),
)


class Entry:
    __slots__ = ("mode", "data", "mtime")

    def __init__(self, mode, data=b"", mtime=0):
        self.mode = mode
        self.data = data
        self.mtime = mtime

    @property
    def kind(self):
        return stat.S_IFMT(self.mode)

    def is_dir(self):
        return self.kind == stat.S_IFDIR

    def is_link(self):
        return self.kind == stat.S_IFLNK

    def is_file(self):
        return self.kind == stat.S_IFREG


def _align(value):
    return (value + 3) & ~3


def _parse_cpio(data, offset, tree):
    """Parse one newc archive at OFFSET into TREE; return the offset after it."""
    by_inode = {}
    while True:
        if data[offset:offset + 6] not in (b"070701", b"070702"):
            raise Failure("the initial ramdisk holds a damaged cpio archive")
        fields = [int(data[offset + 6 + 8 * i: offset + 14 + 8 * i], 16) for i in range(13)]
        ino, mode, _uid, _gid, nlink, mtime, size = fields[:7]
        namesize = fields[11]
        name_start = offset + 110
        name = data[name_start:name_start + namesize - 1].decode("utf-8", "surrogateescape")
        body = _align(name_start + namesize)
        payload = data[body:body + size]
        offset = _align(body + size)
        if name == TRAILER:
            return offset
        while name.startswith("./"):
            name = name[2:]
        name = name.strip("/")
        if not name or name == ".":
            continue
        kind = stat.S_IFMT(mode)
        if kind in (stat.S_IFCHR, stat.S_IFBLK, stat.S_IFIFO, stat.S_IFSOCK):
            # Device nodes are made by devtmpfs at boot; the image never needs them.
            continue
        entry = Entry(mode, payload if kind in (stat.S_IFREG, stat.S_IFLNK) else b"", mtime)
        if kind == stat.S_IFREG and nlink > 1:
            group = by_inode.setdefault(ino, [])
            group.append(entry)
            if payload:
                for other in group:
                    other.data = payload
        tree[name] = entry


RAW_SUFFIXES = (".xz", ".zst", ".gz", ".lz4", ".bz2")


def _stays_uncompressed(name):
    """Early-loaded files (microcode) and already-compressed modules and firmware."""
    return name.startswith("kernel/") or name.endswith(RAW_SUFFIXES)


class Initramfs:
    """The file tree of an initramfs: every archive in it, later ones winning.

    Like initramfs-tools, the image may start with uncompressed archives
    (CPU microcode, compressed kernel modules) followed by a compressed one.
    """

    def __init__(self, data, workdir):
        self.tree = {}
        offset = 0
        while offset < len(data):
            if data[offset:offset + 4] == b"0707":
                offset = _parse_cpio(data, offset, self.tree)
                continue
            if data[offset:offset + 1] == b"\0":
                offset += 1
                continue
            break
        rest = data[offset:]
        if not rest:
            if not self.tree:
                raise Failure("the initial ramdisk is empty")
            return
        for magic, command in COMPRESSORS:
            if rest.startswith(magic):
                result = subprocess.run(command, input=rest, capture_output=True, env=tool_env(workdir))
                if result.returncode != 0 and not result.stdout:
                    detail = result.stderr.decode(errors="replace")[-500:]
                    raise Failure(f"cannot decompress the initial ramdisk: {detail}")
                self._load(result.stdout)
                return
        raise Failure("the initial ramdisk uses an unknown compression")

    def _load(self, raw):
        offset = 0
        while offset < len(raw):
            if raw[offset:offset + 1] == b"\0":
                offset += 1
                continue
            offset = _parse_cpio(raw, offset, self.tree)

    # -- tree helpers ---------------------------------------------------

    def resolve(self, path, depth=0):
        """Canonical path in the tree (no leading slash), following symlinks."""
        if depth > 40:
            raise Failure(f"symbolic link loop in the initial ramdisk at {path}")
        parts = [p for p in path.strip("/").split("/") if p]
        current = ""
        for index, part in enumerate(parts):
            candidate = f"{current}/{part}" if current else part
            entry = self.tree.get(candidate)
            if entry is not None and entry.is_link():
                target = entry.data.decode("utf-8", "surrogateescape")
                base = "" if target.startswith("/") else current
                rest = "/".join(parts[index + 1:])
                joined = posixpath.normpath("/" + posixpath.join(base, target, rest)).strip("/")
                return self.resolve(joined, depth + 1)
            current = candidate
        return current

    def exists(self, path):
        return self.resolve(path) in self.tree

    def add_dirs(self, path):
        parts = path.strip("/").split("/")[:-1]
        current = ""
        for part in parts:
            current = f"{current}/{part}" if current else part
            real = self.resolve(current)
            if real not in self.tree:
                self.tree[real] = Entry(stat.S_IFDIR | 0o755)
            current = real

    def put(self, path, entry):
        """Place ENTRY at PATH, creating parents; PATH's directories may be links."""
        path = path.strip("/")
        self.add_dirs(path)
        parent, _, name = path.rpartition("/")
        real_parent = self.resolve(parent) if parent else ""
        self.tree[f"{real_parent}/{name}" if real_parent else name] = entry

    # -- output ------------------------------------------------------------

    def _archive(self, names, inode):
        """One newc archive of NAMES, every entry owned by root."""
        out = bytearray()
        for name in names:
            entry = self.tree[name]
            body = entry.data if (entry.is_file() or entry.is_link()) else b""
            encoded = name.encode("utf-8", "surrogateescape")
            header = "070701" + "".join(f"{value:08X}" for value in (
                inode, entry.mode, 0, 0, 2 if entry.is_dir() else 1, 0, len(body),
                0, 0, 0, 0, len(encoded) + 1, 0))
            out += header.encode() + encoded + b"\0"
            out += b"\0" * (_align(len(out)) - len(out))
            out += body
            out += b"\0" * (_align(len(out)) - len(out))
            inode += 1
        trailer = "070701" + "".join(f"{value:08X}" for value in (
            0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, len(TRAILER) + 1, 0))
        out += trailer.encode() + TRAILER.encode() + b"\0"
        out += b"\0" * (_align(len(out)) - len(out))
        return bytes(out), inode

    def pack(self, workdir, level=19):
        """The image bytes: an uncompressed archive of early and already
        compressed files (with their directories), then the rest, compressed."""
        names = sorted(self.tree)
        raw = [n for n in names if not self.tree[n].is_dir() and _stays_uncompressed(n)]
        raw_dirs = set()
        for name in raw:
            parts = name.split("/")[:-1]
            for index in range(1, len(parts) + 1):
                raw_dirs.add("/".join(parts[:index]))
        raw_names = sorted(set(raw) | {d for d in raw_dirs if d in self.tree and self.tree[d].is_dir()})
        raw_set = set(raw)
        main_names = [n for n in names if n not in raw_set]
        early = b""
        inode = 1
        if raw:
            early, inode = self._archive(raw_names, inode)
        main, _ = self._archive(main_names, inode)
        result = subprocess.run(["zstd", "-q", "-c", f"-{level}", "-T0"], input=main,
                                capture_output=True, env=tool_env(workdir))
        if result.returncode != 0:
            raise Failure(f"cannot compress the initial ramdisk: {result.stderr.decode(errors='replace')[-500:]}")
        return early + result.stdout
