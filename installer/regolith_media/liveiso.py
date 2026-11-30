"""regolith-make-iso: a hybrid BIOS/UEFI live ISO carrying the image."""

import hashlib
import os
import posixpath
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from . import debs, stream
from .common import MULTIARCH, Failure, Seed, build_epoch, log, parse_options, require_tools, run, tool_env
from .cpio import Entry
from .image import Image, normalize
from .initrd import RamdiskBuilder

USAGE = "usage: regolith-make-iso --image TAR --sources FILE --output ISO"
VOLUME_ID = "REGOLITH_13_AMD64"
LIVE_HOSTNAME = "regolith-live"
LIVE_ROOTS = ("live-boot",)
GRUB_DIR = Path("/usr/lib/grub")
# Modules built into the two GRUB images: the ISO needs no module directory.
GRUB_COMMON = (
    "iso9660 part_msdos part_gpt normal configfile linux search search_fs_uuid search_label "
    "echo test serial terminal gzio ls cat sleep reboot halt boot"
).split()
GRUB_BIOS_MODULES = ["biosdisk", *GRUB_COMMON]
GRUB_EFI_MODULES = ["fat", "all_video", "efi_gop", *GRUB_COMMON]
EFI_IMAGE_SIZE = 8 * 1024 * 1024
INSTALLER_HOME = "/usr/local/lib/regolith-installer"
PACKAGE_DIR = Path(__file__).resolve().parent
REPO_BIN = PACKAGE_DIR.parents[1] / "bin"

# What live-boot's initramfs hook adds, taken from the live root itself.
LIVE_PROGRAMS = (
    ("/usr/sbin/losetup", None),
    ("/usr/bin/mount", "/bin/mount"),
    ("/usr/bin/md5sum", "/bin/md5sum"),
    ("/usr/bin/udevadm", None),
    ("/usr/sbin/blockdev", None),
    ("/usr/bin/eject", "/bin/eject"),
)
LIVE_MODULES = (
    "btrfs ext4 hfs hfsplus loop squashfs overlay nls_cp437 nls_iso8859-1 nls_utf8 nls_ascii "
    "vfat exfat ntfs3 dm-verity fuse sr_mod cdrom isofs sd_mod virtio_blk virtio_scsi virtio_pci "
    "ahci ata_piix usb-storage uas xhci_pci ehci_pci ohci_pci uhci_hcd"
).split()


def open_output(path):
    """A temporary file next to ISO, renamed over it only at the very end."""
    target = Path(path)
    if target.is_dir():
        raise Failure(f"output {path} is a directory")
    parent = target.parent
    if not parent.is_dir():
        raise Failure(f"output directory {parent} does not exist")
    try:
        fd, temp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".partial", dir=parent)
    except OSError as error:
        raise Failure(f"cannot write next to {path}: {error.strerror}")
    os.close(fd)
    return Path(temp)


def installer_files():
    """regolith-install and its package, for the live system's PATH."""
    changes = {}
    entry = REPO_BIN / "regolith-install"
    changes[f"{INSTALLER_HOME}/bin/regolith-install"] = stream.file(entry.read_bytes(), 0o755)
    for source in sorted(PACKAGE_DIR.glob("*.py")):
        changes[f"{INSTALLER_HOME}/installer/regolith_media/{source.name}"] = stream.file(source.read_bytes(), 0o644)
    changes["/usr/local/bin/regolith-install"] = stream.symlink("../lib/regolith-installer/bin/regolith-install")
    return changes


def live_root_changes(image, packages):
    """Edits that turn the image into the live root: packages, identity, installer."""
    changes = {}
    status = image.text("/var/lib/dpkg/status").rstrip("\n") + "\n"
    for name in sorted(packages):
        package = packages[name]
        listing = []
        conffiles = []
        declared = package.control_files.get("conffiles", (b"", 0))[0].decode().split()
        for member, data in package.members:
            path = normalize(member.name)
            listing.append("/." if path == "/" else path)
            if path == "/":
                continue
            existing = image.lookup(path, follow=False)
            if member.isdir():
                if existing is None:
                    changes[path] = stream.directory(member.mode & 0o7777, member.uid, member.gid)
                elif not existing.isdir() and not existing.issym():
                    raise Failure(f"{name} would replace {path} of the image")
                continue
            if existing is not None or path in changes:
                raise Failure(f"{name} would replace {path} of the image")
            if member.issym():
                changes[path] = stream.symlink(member.linkname, member.uid, member.gid)
            elif member.isfile():
                changes[path] = stream.file(data, member.mode & 0o7777, member.uid, member.gid)
                if path in declared:
                    conffiles.append((path, hashlib.md5(data).hexdigest()))
            elif member.islnk():
                target = normalize(member.linkname)
                source = next(d for m, d in package.members if normalize(m.name) == target)
                changes[path] = stream.file(source, member.mode & 0o7777, member.uid, member.gid)
            else:
                raise Failure(f"{name} ships an unsupported file type at {path}")
        info = f"/var/lib/dpkg/info/{package.info_name}"
        changes[f"{info}.list"] = stream.file("\n".join(listing) + "\n")
        for control_name, (data, mode) in sorted(package.control_files.items()):
            if control_name == "control":
                continue
            changes[f"{info}.{control_name}"] = stream.file(data, 0o755 if mode & 0o111 else 0o644)
        status += "\n" + package.status_stanza(conffiles)
    changes["/var/lib/dpkg/status"] = stream.content(status)
    if "live-boot" in packages and not image.exists("/etc/live/boot"):
        # live-boot's postinst creates its configuration directory.
        changes["/etc/live/boot"] = stream.directory(0o755)
    changes["/etc/hostname"] = stream.content(LIVE_HOSTNAME + "\n")
    hosts = (f"127.0.0.1\tlocalhost\n127.0.1.1\t{LIVE_HOSTNAME}\n\n"
             "::1\tlocalhost ip6-localhost ip6-loopback\nff02::1\tip6-allnodes\nff02::2\tip6-allrouters\n")
    changes["/etc/hosts"] = stream.content(hosts) if image.is_file("/etc/hosts") else stream.file(hosts)
    changes.update(installer_files())
    return changes


def build_squashfs(image, changes, output, workdir, epoch):
    # The archive has no entry for the root directory, so its owner, mode
    # and time are given explicitly; SOURCE_DATE_EPOCH would also reset
    # every file's time, so the build time goes in as -mkfs-time instead.
    command = ["sqfstar", "-no-progress", "-quiet", "-root-uid", "0", "-root-gid", "0",
               "-root-mode", "0755", "-root-time", str(epoch), "-mkfs-time", str(epoch),
               "-comp", "zstd", "-Xcompression-level", "3", str(output)]
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE, env=tool_env(workdir, epoch=False),
                                   cwd=str(workdir))
    except FileNotFoundError:
        raise Failure("sqfstar (squashfs-tools 4.6 or later) is not installed")
    try:
        stream.write(image, changes, process.stdin, now=epoch)
        process.stdin.close()
    except BrokenPipeError:
        pass
    except BaseException:
        process.kill()
        process.wait()
        raise
    errors = process.stderr.read().decode(errors="replace")
    if process.wait() != 0:
        raise Failure(f"sqfstar failed (status {process.returncode}):\n{errors.strip()[-2000:]}")


class LiveRamdisk(RamdiskBuilder):
    """The image's ramdisk plus what live-boot needs to find and mount the live root."""

    def add_package_file(self, package, source, dest=None):
        data, mode = package.file(source)
        self.ramdisk.put(dest or source, Entry(stat.S_IFREG | mode, data))

    def add_live_boot(self, packages):
        boot = packages["live-boot"]
        self.add_package_file(boot, "/usr/bin/live-boot")
        for member, data in boot.members:
            path = normalize(member.name)
            if path.startswith("/usr/lib/live/boot/") and member.isfile():
                self.ramdisk.put(path, Entry(stat.S_IFREG | (member.mode & 0o7777), data))
        tools = packages.get("live-boot-initramfs-tools")
        if tools is None:
            raise Failure("live-boot-initramfs-tools is needed for the live ramdisk")
        self.add_package_file(tools, "/usr/share/initramfs-tools/scripts/live", "/scripts/live")
        self.ramdisk.add_dirs("/etc/live/boot/x")
        if not self.ramdisk.exists("/etc/nsswitch.conf"):
            self.ramdisk.put("/etc/nsswitch.conf", Entry(stat.S_IFREG | 0o644, b"hosts: files dns\n"))

    def add_busybox(self, packages):
        busybox = packages.get("busybox")
        if busybox is None:
            if self.image.is_file("/usr/bin/busybox"):
                data = self.image.read("/usr/bin/busybox")
            else:
                raise Failure("busybox is needed for the live ramdisk")
        else:
            data, _mode = busybox.file("/usr/bin/busybox")
        self.ramdisk.put("/usr/bin/busybox", Entry(stat.S_IFREG | 0o755, data))
        helper = self.workdir / "busybox"
        helper.write_bytes(data)
        helper.chmod(0o700)
        applets = run([helper, "--list-long"], self.workdir).stdout.decode().split()
        helper.unlink()
        for applet in applets:
            applet = applet.lstrip("/")
            if applet.startswith("usr/"):
                applet = applet[4:]
            elif "/" not in applet:
                applet = f"bin/{applet}"
            if not self.ramdisk.exists(applet):
                self.ramdisk.put(applet, Entry(stat.S_IFLNK | 0o777, b"/usr/bin/busybox"))

    def add_programs(self):
        for path, dest in LIVE_PROGRAMS:
            self.copy_exec(path, dest)
        udev = self.image.resolve("/usr/lib/udev")
        for name in self.image.listdir(udev):
            if name.endswith("_id") and self.image.is_file(f"{udev}/{name}"):
                self.copy_exec(f"{udev}/{name}")
        rules = f"{udev}/rules.d/60-cdrom_id.rules"
        if self.image.is_file(rules):
            self.copy_path(rules)
        directory = f"/usr/lib/{MULTIARCH}"
        for name in self.image.listdir(directory):
            if name.startswith(("libnss_dns.so.", "libnss_files.so.")):
                self.copy_path(f"{directory}/{name}")

    def add_modules(self):
        modules_dir = f"/usr/lib/modules/{self.kver}"
        dep_text = self.image.text(f"{modules_dir}/modules.dep")
        builtin = set()
        if self.image.is_file(f"{modules_dir}/modules.builtin"):
            builtin = {posixpath.basename(line).split(".ko")[0]
                       for line in self.image.text(f"{modules_dir}/modules.builtin").split()}
        deps = {}
        for line in dep_text.splitlines():
            module, _, requires = line.partition(":")
            deps[module] = requires.split()
        by_name = {}
        for module in deps:
            base = posixpath.basename(module).split(".ko")[0]
            by_name[base.replace("-", "_")] = module
        wanted, queue = set(), []
        for name in LIVE_MODULES:
            key = name.replace("-", "_")
            if key in by_name:
                queue.append(by_name[key])
            elif key not in {b.replace("-", "_") for b in builtin}:
                continue
        while queue:
            module = queue.pop()
            if module in wanted:
                continue
            wanted.add(module)
            queue.extend(deps.get(module, []))
        added = False
        for module in sorted(wanted):
            path = f"{modules_dir}/{module}"
            if not self.ramdisk.exists(path):
                self.copy_path(path)
                added = True
        if added:
            self.refresh_module_index(modules_dir)

    def refresh_module_index(self, modules_dir):
        """Regenerate the module index files of the ramdisk with depmod."""
        root = self.workdir / "depmod-root"
        # depmod looks in lib/modules or usr/lib/modules, depending on its build.
        lib = root / "usr" / "lib" / "modules" / self.kver
        lib.mkdir(parents=True)
        (root / "lib").symlink_to("usr/lib")
        prefix = self.ramdisk.resolve(modules_dir)
        for path, entry in self.ramdisk.tree.items():
            if not path.startswith(prefix + "/"):
                continue
            rel = path[len(prefix) + 1:]
            target = lib / rel
            if entry.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            elif entry.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(entry.data)
        for name in ("modules.order", "modules.builtin", "modules.builtin.modinfo"):
            source = f"{modules_dir}/{name}"
            if self.image.is_file(source) and not (lib / name).exists():
                (lib / name).write_bytes(self.image.read(source))
        run(["depmod", "-b", root, self.kver], self.workdir, what="depmod")
        for target in sorted(lib.iterdir()):
            if target.name.startswith("modules.") and target.is_file():
                self.ramdisk.put(f"{prefix}/{target.name}", Entry(stat.S_IFREG | 0o644, target.read_bytes()))


def grub_config():
    return """serial --unit=0 --speed=115200 --word=8 --parity=no --stop=1
terminal_input console serial
terminal_output console serial
set timeout=5
set default=0

menuentry 'Regolith live (Debian GNU/Linux 13)' {
    linux /live/vmlinuz boot=live console=tty0 console=ttyS0,115200n8
    initrd /live/initrd.img
}
"""


def iso_date(epoch):
    """The ISO's 16-digit modification date; GRUB reads it as the volume UUID."""
    return time.strftime("%Y%m%d%H%M%S", time.gmtime(epoch)) + "00"


def boot_images(tree, workdir, stamp, seed):
    """GRUB for BIOS (El Torito image in the tree) and UEFI (a FAT image)."""
    uuid = "-".join((stamp[0:4], stamp[4:6], stamp[6:8], stamp[8:10], stamp[10:12], stamp[12:14], stamp[14:16]))
    early = workdir / "grub-early.cfg"
    early.write_text(
        f"search --no-floppy --fs-uuid --set=root {uuid}\n"
        "set prefix=($root)/boot/grub\n"
        "configfile ($root)/boot/grub/grub.cfg\n"
    )
    bios = tree / "boot" / "grub" / "i386-pc" / "eltorito.img"
    bios.parent.mkdir(parents=True)
    run(["grub-mkimage", "-O", "i386-pc-eltorito", "-d", GRUB_DIR / "i386-pc", "-c", early,
         "-p", "/boot/grub", "-o", bios, *GRUB_BIOS_MODULES], workdir, what="grub-mkimage (BIOS)")
    efi = workdir / "BOOTX64.EFI"
    run(["grub-mkimage", "-O", "x86_64-efi", "-d", GRUB_DIR / "x86_64-efi", "-c", early,
         "-p", "/boot/grub", "-o", efi, *GRUB_EFI_MODULES], workdir, what="grub-mkimage (UEFI)")
    efi_image = workdir / "efi.img"
    with open(efi_image, "wb") as handle:
        handle.truncate(EFI_IMAGE_SIZE)
    serial = seed.bytes("efi volume", 4).hex().upper()
    run(["mkfs.vfat", "-i", serial, "-n", "EFIBOOT", efi_image], workdir, what="mkfs.vfat")
    run(["mmd", "-i", efi_image, "::/EFI", "::/EFI/BOOT"], workdir)
    run(["mcopy", "-i", efi_image, efi, "::/EFI/BOOT/BOOTX64.EFI"], workdir)
    return efi_image


def write_iso(tree, output, workdir, epoch, seed):
    """A hybrid image: El Torito for BIOS and UEFI CDs; for USB sticks a GRUB
    MBR, a protective MBR partition and a GPT whose ESP is the UEFI image.

    The GPT's backup copy ends the image, and the primary table points at
    it, so the tables stay valid when the image sits on a larger device.
    """
    stamp = iso_date(epoch)
    efi_image = boot_images(tree, workdir, stamp, seed)
    run(["xorriso", "-as", "mkisofs", "-o", output, "-V", VOLUME_ID, "-r", "-iso-level", "3",
         "--grub2-mbr", GRUB_DIR / "i386-pc" / "boot_hybrid.img",
         "--protective-msdos-label", "-partition_cyl_align", "off", "-partition_offset", "16",
         "--mbr-force-bootable",
         "-append_partition", "2", "0xef", efi_image, "-appended_part_as_gpt",
         "-c", "/boot/boot.catalog",
         "-b", "/boot/grub/i386-pc/eltorito.img", "-no-emul-boot", "-boot-load-size", "4",
         "-boot-info-table", "--grub2-boot-info",
         "-eltorito-alt-boot", "-e", "--interval:appended_partition_2:all::", "-no-emul-boot",
         tree, "--",
         "-volume_date", "uuid", stamp,
         "-volume_date", "all_file_dates", f"={epoch}",
         "-iso_nowtime", f"={epoch}",
         "-boot_image", "any", "gpt_disk_guid=volume_date_uuid"],
        workdir, what="xorriso")


def main(argv, workdir):
    options = parse_options(argv, ("--image", "--sources", "--output"), USAGE)
    require_tools("grub-mkimage", "xorriso", "mkfs.vfat", "mmd", "mcopy", "sqfstar", "zstd", "dpkg-deb",
                  "apt-get", "depmod")
    for directory in ("/usr/lib/grub/i386-pc", "/usr/lib/grub/x86_64-efi"):
        if not os.path.isdir(directory):
            raise Failure(f"GRUB modules are missing: {directory} (grub-pc-bin, grub-efi-amd64-bin)")
    temp = open_output(options["--output"])
    try:
        image = Image(options["--image"])
        if not os.access(options["--sources"], os.R_OK):
            raise Failure(f"cannot read the sources file {options['--sources']}")
        # Every identifier and timestamp comes from the inputs and the build time.
        epoch = build_epoch(image)
        with open(options["--sources"], "rb") as handle:
            seed = Seed("regolith-make-iso 1", image.fingerprint(), handle.read(), epoch)
        log("resolving the live packages")
        packages = debs.resolve_additions(options["--sources"], image.read("/var/lib/dpkg/status"),
                                          LIVE_ROOTS, workdir)
        log("packages added for the live system: " + ", ".join(
            f"{name} {packages[name].version}" for name in sorted(packages)))
        tree = workdir / "iso"
        (tree / "live").mkdir(parents=True)
        (tree / "regolith").mkdir()
        (tree / "boot" / "grub").mkdir(parents=True)

        log("building the live ramdisk")
        ramdisk = LiveRamdisk(image, workdir)
        ramdisk.add_live_boot(packages)
        ramdisk.add_busybox(packages)
        ramdisk.add_programs()
        ramdisk.add_modules()
        ramdisk.complete_libraries()
        (tree / "live" / "initrd.img").write_bytes(ramdisk.pack(level=10))
        del ramdisk
        (tree / "live" / "vmlinuz").write_bytes(image.read(f"/boot/vmlinuz-{image.kernel_version}"))

        log("building the live root filesystem")
        build_squashfs(image, live_root_changes(image, packages), tree / "live" / "filesystem.squashfs", workdir,
                       epoch)

        log("compressing the image")
        # Through standard input: the zstd command skips symbolic links.
        with open(options["--image"], "rb") as source, \
                open(tree / "regolith" / "rootfs.tar.zst", "wb") as handle:
            run(["zstd", "-q", "-c", "-3", "-T0"], workdir, stdin=source, stdout=handle, what="zstd")
        (tree / "boot" / "grub" / "grub.cfg").write_text(grub_config())

        log("writing the ISO image")
        write_iso(tree, temp, workdir, epoch, seed)
        with open(temp, "rb+") as handle:
            os.fsync(handle.fileno())
        umask = os.umask(0)
        os.umask(umask)
        os.chmod(temp, 0o666 & ~umask)
        os.replace(temp, options["--output"])
        log(f"wrote {options['--output']}")
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
