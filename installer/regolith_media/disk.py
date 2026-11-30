"""GPT disk layout and low-level writes to a disk or disk image file."""

import errno
import fcntl
import os
import stat
import struct

from .common import Failure

SECTOR = 512
MIB = 1024 * 1024
ESP_START = 1 * MIB
ESP_SIZE = 512 * MIB
ROOT_START = ESP_START + ESP_SIZE
ESP_TYPE = "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"
ROOT_TYPE = "4F68BCE3-E8CD-4C9A-B7A6-FC44B7C17FFC"
BLKGETSIZE64 = 0x80081272
BLKSSZGET = 0x1268
GPT_TAIL = 33 * SECTOR  # backup partition entries and header


class Target:
    """The whole disk to write: a block device or a regular file."""

    def __init__(self, path):
        self.path = path
        try:
            info = os.stat(path)
        except OSError as error:
            raise Failure(f"cannot use the target {path}: {error.strerror}")
        if stat.S_ISREG(info.st_mode):
            self.block = False
            self.size = info.st_size
        elif stat.S_ISBLK(info.st_mode):
            self.block = True
            major, minor = os.major(info.st_rdev), os.minor(info.st_rdev)
            if os.path.exists(f"/sys/dev/block/{major}:{minor}/partition"):
                raise Failure(f"{path} is a partition; the target must be a whole disk")
            try:
                fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
            except OSError as error:
                raise Failure(f"cannot open {path}: {error.strerror}")
            try:
                buf = fcntl.ioctl(fd, BLKGETSIZE64, b"\0" * 8)
                self.size = struct.unpack("Q", buf)[0]
                buf = fcntl.ioctl(fd, BLKSSZGET, b"\0" * 4)
                if struct.unpack("i", buf)[0] != SECTOR:
                    raise Failure(f"{path} does not use 512-byte sectors")
            finally:
                os.close(fd)
        else:
            raise Failure(f"the target {path} must be a block device or a regular file")
        if not os.access(path, os.R_OK | os.W_OK):
            raise Failure(f"the target {path} is not readable and writable")

    @property
    def root_end(self):
        """End (exclusive, bytes) of the root partition: the last usable sector."""
        last_usable = self.size // SECTOR - 34
        return (last_usable + 1) * SECTOR

    @property
    def root_size(self):
        return self.root_end - ROOT_START

    def partition_script(self, disk_guid, root_partuuid, esp_partuuid):
        return (
            "label: gpt\n"
            f"label-id: {disk_guid}\n"
            "unit: sectors\n"
            "sector-size: 512\n"
            f"start={ESP_START // SECTOR}, size={ESP_SIZE // SECTOR}, type={ESP_TYPE}, "
            f"uuid={esp_partuuid}, name=\"EFI System Partition\"\n"
            f"start={ROOT_START // SECTOR}, size={self.root_size // SECTOR}, type={ROOT_TYPE}, "
            f"uuid={root_partuuid}, name=\"Regolith root\"\n"
        )


def _data_segments(fd, size):
    """(offset, length) of the data regions of a file, skipping holes."""
    offset = 0
    while offset < size:
        try:
            start = os.lseek(fd, offset, os.SEEK_DATA)
        except OSError as error:
            if error.errno == errno.ENXIO:
                return
            yield offset, size - offset
            return
        end = os.lseek(fd, start, os.SEEK_HOLE)
        yield start, min(end, size) - start
        offset = end


def copy_into(source, target_fd, offset, block_device):
    """Copy the file SOURCE into TARGET_FD at OFFSET, keeping holes as holes.

    Regular-file targets were emptied first, so skipped holes read back as
    zeros. A block device gets explicit zeros for them.
    """
    chunk = 4 * MIB
    with open(source, "rb") as handle:
        fd = handle.fileno()
        size = os.fstat(fd).st_size
        position = 0
        for start, length in _data_segments(fd, size):
            if block_device and start > position:
                write_zeros(target_fd, offset + position, start - position)
            done = 0
            while done < length:
                want = min(chunk, length - done)
                try:
                    copied = os.copy_file_range(fd, target_fd, want, start + done, offset + start + done)
                except OSError:
                    copied = 0
                if copied <= 0:
                    data = os.pread(fd, want, start + done)
                    if not data:
                        raise Failure("short read while copying a filesystem image")
                    copied = os.pwrite(target_fd, data, offset + start + done)
                done += copied
            position = start + length
        if block_device and size > position:
            write_zeros(target_fd, offset + position, size - position)


def write_zeros(fd, offset, length):
    zeros = b"\0" * MIB
    while length > 0:
        written = os.pwrite(fd, zeros[:min(MIB, length)], offset)
        offset += written
        length -= written
