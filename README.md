# Regolith ISO Builder

This is a fork of Elementary's ISO build scripts and there's still a ton of work left to do.

For now this _should_ build an ISO, no branding yet, not specific settings, no garantees that it will even boot or install. You've been warned.

## Prerequisites

- [Vagrant](https://www.vagrantup.com/) (>= 2.2.10)
- A backend for Vagrant. Most people will probably want to install [Virtualbox](https://www.virtualbox.org) (tested with version >= 6.1.10).

## Build ISO

1. `vagrant up`
2. `vagrant ssh`

Then, inside the box:

3. `cp -r /vagrant builder`
4. `cd builder`
5. `sudo ./build`

this should leave an ISO file and two checksum files in `builds/amd64/`.

## Minimal Debian 13 root filesystem

`bin/regolith-minimal-rootfs` produces the payload of a minimal Regolith
installer for Debian 13 (trixie, amd64): a root filesystem with only what
Regolith needs, as one uncompressed tar archive. It needs no root rights
and no user namespaces, so it runs in an ordinary CI job.

```
bin/regolith-minimal-rootfs plan --sources FILE
bin/regolith-minimal-rootfs build --sources FILE --output PATH
```

`FILE` is a deb822 sources file; every stanza names `file:`, `http:` or
`https:` archives and a `Signed-By` keyring, and those archives are the
only package sources used. [`minimal/trixie.sources`](minimal/trixie.sources)
lists the public Debian and Regolith archives. It expects the Debian keyring
from the `debian-archive-keyring` package and the Regolith one at
`/usr/share/keyrings/regolith-archive-keyring.gpg`:

```
wget -qO - https://archive.regolith-desktop.com/regolith.key \
  | gpg --dearmor | sudo tee /usr/share/keyrings/regolith-archive-keyring.gpg > /dev/null
```

With only `file:` archives (a local mirror), no network access is needed.

`plan` prints the selected packages (`name version`, one per line, byte
order). The set starts from the Regolith sessions, lightdm, the kernel,
systemd, GRUB EFI, NetworkManager, sudo, login, apt and the archive
keyrings, plus every Essential package, and follows only Pre-Depends and
Depends, except that the Recommends of Regolith's session, i3, sway and
window-manager packages (and of `regolith-desktop`) are followed too. Each
package is taken at its newest version in the sources, so the sources must
not include suites that apt would not pick from by default (backports,
experimental).

`build` installs that set with `mmdebstrap --mode=fakechroot`, runs
[`minimal/customize-rootfs`](minimal/customize-rootfs) on the result and
replaces `PATH` only once the archive is complete; on any error `PATH` is
left as it was. The image points apt at the Debian and Regolith archives
([`minimal/includes`](minimal/includes/etc/apt/sources.list.d)), keeps a
placeholder identity (hostname `regolith`, empty machine id, no users) and
boots to lightdm; partitioning, the bootloader, users and locale are left
to the installer.

The customize hook regenerates the initramfs using the image's own dynamic
loader to resolve libraries. This avoids fakechroot's replacement `ldd`,
which omits RUNPATH libraries, including systemd's private library and its
dependencies. The resolver is removed before the archive
is written; a library resolved outside the image makes the build fail.
To check every initrd ELF's interpreter and `NEEDED` libraries without
executing it, install `initramfs-tools-core` and `binutils` and run:

```
python3 tests/check-initramfs regolith-trixie-rootfs.tar
```

Resolver regression tests (including fakechroot execution and host library
fallback) run with `python3 tests/test_initramfs_ldd.py`.

Both subcommands need `mmdebstrap`, `fakechroot`, `fakeroot`, `apt` and
`python3`. `plan` runs on any Debian or Ubuntu system. `build` runs the
machine's own programs and fakechroot library against the image's C
library, so it needs the same glibc release as Debian 13 and refuses to
start otherwise: build on Debian 13, or on any other system (Ubuntu
included) in a `debian:trixie` container, which needs no privileges:

```
sudo apt-get install --no-install-recommends mmdebstrap fakechroot fakeroot apt python3 debian-archive-keyring
bin/regolith-minimal-rootfs build --sources minimal/trixie.sources --output regolith-trixie-rootfs.tar
```

## Installing the image, and a live ISO

Two more commands turn that archive into something a user can install
from. Like the builder, both run as an ordinary user, without user
namespaces and without network access when the package sources are local.

```
bin/regolith-install --image TAR --answers FILE --target DISK
bin/regolith-make-iso --image TAR --sources FILE --output ISO
```

`regolith-install` writes a UEFI-bootable disk: a GPT with a 512 MiB EFI
system partition (FAT32, GRUB at the removable-media path
`EFI/BOOT/BOOTX64.EFI`) and an ext4 root that fills the rest of the disk.
`DISK` is a whole disk, either a block device or a regular file used as a
disk image (`truncate -s 8G disk.img`); its current size is the disk size
and everything on it is replaced. The answers file is a JSON object:

```json
{
  "hostname": "regolith-laptop",
  "user": {"name": "ana", "full_name": "Ana", "password_hash": "$y$j9T$..."},
  "keyboard": {"layout": "es", "variant": ""},
  "timezone": "Europe/Madrid",
  "session": "regolith-wayland"
}
```

`password_hash` is a crypt(3) SHA-512 or yescrypt hash (`mkpasswd -m
yescrypt`). The layout and variant must be known to the image's XKB data,
the timezone must exist in its zoneinfo, and `session` is `regolith-x11`
or `regolith-wayland`, LightDM's default session for the new user. The
user gets UID 1000, a home made from `/etc/skel` and `sudo` membership;
root stays without a password. The answers, the image and the disk size
are all checked, and both filesystems are built in `TMPDIR`, before the
disk is touched, so an error leaves the target as it was. The image's
kernel and initramfs are installed as they are. GRUB and the kernel use
the screen and the first serial port (115200 baud).

`regolith-make-iso` builds a hybrid ISO 9660 image (volume ID
`REGOLITH_13_AMD64`) that boots on BIOS and UEFI machines, from a CD or
written to a USB stick, into a live system: the image plus `live-boot`
and its dependencies, taken from the sources `FILE` (same format and
rules as for `regolith-minimal-rootfs`), with the host name
`regolith-live` and `regolith-install` on its `PATH`. The ISO also carries
the image itself as `/regolith/rootfs.tar.zst`. `ISO` is replaced only
once it is complete. Written to a stick larger than the image, it still
boots: the partition tables point at their backup copy at the image's end.
The live system does not start the installer, and the image does not yet
carry the programs `regolith-install` runs (`e2fsprogs`, `dosfstools`,
`mtools`, `fdisk`, `zstd`), so installing from the live session is left
for later.

The extended attributes the archive records (file capabilities included)
and its hard links are kept on the installed root and in the live
system. Both commands are reproducible: identifiers (filesystem UUIDs,
partition GUIDs, volume serials) are derived from the inputs, and every
timestamp they record is `SOURCE_DATE_EPOCH`, or the newest time in the
image when it is unset. Two installs of the same image and answers onto
disks of the same size, or two ISO builds from the same image and
sources, are byte-identical.

Both commands need `python3`, `zstd`, `e2fsprogs` (with `libarchive13t64`
for `mke2fs -d` from an archive), `dosfstools`, `mtools`, `fdisk`,
`grub-common` and `grub-efi-amd64-bin`; the ISO also needs `grub-pc-bin`,
`xorriso`, `squashfs-tools` (4.6 or later), `kmod`, `apt` and `dpkg`. They
run on Debian 13 or a newer Ubuntu (tested on 26.04). QEMU and
OVMF are enough to try the results:

```
qemu-system-x86_64 -m 2G -machine q35 -snapshot -drive if=pflash,format=raw,readonly=on,file=/usr/share/OVMF/OVMF_CODE_4M.fd -drive file=disk.img,format=raw,if=virtio
qemu-system-x86_64 -m 2G -cdrom regolith.iso
```
