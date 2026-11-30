"""regolith-install: write a bootable UEFI disk from an image and answers."""

import os

from . import answers as answers_module
from . import disk, stream, system
from .common import Failure, Seed, build_epoch, log, parse_options, require_tools, run
from .image import Image

USAGE = "usage: regolith-install --image TAR --answers FILE --target DISK"
GRUB_EFI_DIR = "/usr/lib/grub/x86_64-efi"
GRUB_MODULES = (
    "part_gpt part_msdos fat ext2 normal linux boot search search_fs_uuid search_label "
    "configfile echo test ls cat sleep reboot halt serial terminal gzio all_video efi_gop "
).split()
JOURNAL = 128 * disk.MIB


def needed_root_size(image, extra):
    """A safe lower bound for the ext4 filesystem that holds the image."""
    data = inodes = 0
    for member in image.members:
        inodes += 1
        if member.isfile():
            data += -(-member.size // 4096) * 4096
        elif member.isdir():
            data += 4096
        elif member.issym() and len(member.linkname) >= 60:
            data += 4096
    data += extra
    with_overhead = data * 1.08 + inodes * 256 + JOURNAL + 128 * disk.MIB
    return int(with_overhead / 0.97)


def build_esp(workdir, path, volume_id, root_uuid):
    early = workdir / "early.cfg"
    early.write_text(
        f"search --no-floppy --fs-uuid --set=root {root_uuid}\n"
        "set prefix=($root)/boot/grub\n"
        "configfile ($root)/boot/grub/grub.cfg\n"
    )
    efi = workdir / "BOOTX64.EFI"
    run(["grub-mkimage", "-O", "x86_64-efi", "-d", GRUB_EFI_DIR, "-c", early, "-p", "/boot/grub",
         "-o", efi, *GRUB_MODULES], workdir)
    with open(path, "wb") as handle:
        handle.truncate(disk.ESP_SIZE)
    run(["mkfs.vfat", "-F", "32", "-S", "512", "-i", volume_id, "-n", "EFI", path], workdir)
    run(["mmd", "-i", path, "::/EFI", "::/EFI/BOOT"], workdir)
    run(["mcopy", "-i", path, efi, "::/EFI/BOOT/BOOTX64.EFI"], workdir)


def restore_xattrs(root_img, wanted, workdir):
    """Set the extended attributes mke2fs -d leaves out when reading an archive.

    mke2fs copies only security.capability from a tar archive; every other
    recorded attribute is written into the finished image with debugfs.
    WANTED is a list of (path, name, value bytes).
    """
    if not wanted:
        return
    values = workdir / "xattr-values"
    values.mkdir()
    lines = []
    for index, (path, name, value) in enumerate(wanted):
        if any(char in path + name for char in '"\n\\') or name.startswith("-"):
            raise Failure(f"cannot record the extended attribute {name} of {path}")
        (values / str(index)).write_bytes(value)
        lines.append(f'ea_set -f "{values / str(index)}" "{path}" "{name}"\n')
    script = workdir / "xattrs.debugfs"
    script.write_text("".join(lines))
    result = run(["debugfs", "-w", "-f", script, root_img], workdir, what="debugfs")
    errors = [line for line in result.stderr.decode(errors="replace").splitlines()
              if line.strip() and not line.startswith("debugfs ")]
    if errors:
        raise Failure("cannot set extended attributes on the root filesystem:\n" + "\n".join(errors[-20:]))


def write_target(target, workdir, esp, root, disk_guid, root_partuuid, esp_partuuid):
    flags = os.O_RDWR | os.O_CLOEXEC
    try:
        fd = os.open(target.path, flags)
    except OSError as error:
        raise Failure(f"cannot open {target.path} for writing: {error.strerror}")
    try:
        if target.block:
            disk.write_zeros(fd, 0, disk.MIB)
            disk.write_zeros(fd, target.size - disk.MIB, disk.MIB)
        else:
            # Everything on the disk image is replaced; holes read as zeros.
            os.ftruncate(fd, 0)
            os.ftruncate(fd, target.size)
        os.fsync(fd)
    finally:
        os.close(fd)
    run(["sfdisk", "--quiet", "--no-reread", "--no-tell-kernel", "--wipe", "always", target.path],
        workdir, input=target.partition_script(disk_guid, root_partuuid, esp_partuuid).encode(),
        what="writing the partition table")
    fd = os.open(target.path, flags)
    try:
        disk.copy_into(esp, fd, disk.ESP_START, target.block)
        disk.copy_into(root, fd, disk.ROOT_START, target.block)
        os.fsync(fd)
    finally:
        os.close(fd)


def main(argv, workdir):
    options = parse_options(argv, ("--image", "--answers", "--target"), USAGE)
    require_tools("mke2fs", "debugfs", "mkfs.vfat", "mmd", "mcopy", "sfdisk", "grub-mkimage", "zstd")
    if not os.path.isdir(GRUB_EFI_DIR):
        raise Failure(f"GRUB's x86_64-efi modules are missing ({GRUB_EFI_DIR}, grub-efi-amd64-bin)")
    answers = answers_module.load(options["--answers"])
    target = disk.Target(options["--target"])
    image = Image(options["--image"])
    answers_module.validate(answers, image)

    # Everything is checked and built in the work directory first; the
    # target is only touched once the finished filesystems exist.
    needed = disk.ROOT_START + needed_root_size(image, 64 * disk.MIB) + disk.GPT_TAIL + disk.MIB
    if target.size < needed:
        raise Failure(f"the target is too small: {target.size} bytes, the image needs at least "
                      f"{needed} bytes ({-(-needed // disk.MIB)} MiB)")

    # Every identifier and timestamp comes from the inputs and the build
    # time, so the same inputs and target size give the same disk.
    epoch = build_epoch(image)
    with open(options["--answers"], "rb") as handle:
        answers_bytes = handle.read()
    seed = Seed("regolith-install 1", image.fingerprint(), answers_bytes, target.size, epoch)
    root_uuid = seed.uuid("root filesystem")
    hash_seed = seed.uuid("root directory hash")
    volume = seed.bytes("esp volume", 4).hex().upper()
    esp_uuid = f"{volume[:4]}-{volume[4:]}"
    disk_guid = seed.uuid("disk")
    root_partuuid, esp_partuuid = seed.uuid("root partition"), seed.uuid("esp partition")

    log("configuring the system")
    changes = system.installed_system(image, answers, root_uuid, esp_uuid)
    root_tar = workdir / "root.tar"
    wanted = []

    def note_xattrs(path, info):
        for name, value in stream.xattrs(info).items():
            if name != "security.capability":
                wanted.append((path, name, value))

    with open(root_tar, "wb") as handle:
        stream.write(image, changes, handle, now=epoch, written=note_xattrs)
    del changes

    log("creating the root filesystem")
    root_img = workdir / "root.ext4"
    with open(root_img, "wb") as handle:
        handle.truncate(target.root_size)
    run(["mke2fs", "-q", "-F", "-t", "ext4", "-U", root_uuid, "-L", "regolith-root",
         "-E", f"root_owner=0:0,hash_seed={hash_seed}", "-d", root_tar, root_img,
         f"{target.root_size // 1024}k"],
        workdir, what="mke2fs")
    root_tar.unlink()
    restore_xattrs(root_img, wanted, workdir)

    log("creating the EFI system partition")
    esp = workdir / "esp.img"
    build_esp(workdir, esp, volume, root_uuid)

    log(f"writing {target.path}")
    write_target(target, workdir, esp, root_img, disk_guid, root_partuuid, esp_partuuid)
    log("done")
