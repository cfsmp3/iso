"""Per-machine configuration of an image, as path -> change edits."""

import configparser
import posixpath
import re

from . import stream
from .common import Failure, Program
from .image import normalize

FIRST_UID = 1000
LIGHTDM_DROPIN = "/etc/lightdm/lightdm.conf.d/90-regolith-installer.conf"


def _join(lines):
    return "".join(line + "\n" for line in lines)


def _add_member(line, name):
    fields = line.split(":")
    members = [m for m in fields[-1].split(",") if m]
    if name not in members:
        members.append(name)
    fields[-1] = ",".join(members)
    return ":".join(fields)


def accounts(image, answers):
    """passwd, shadow, group, gshadow (and subordinate ids) with the new user."""
    name = answers.user
    passwd = image.text("/etc/passwd").splitlines()
    group = image.text("/etc/group").splitlines()
    for line in passwd:
        fields = line.split(":")
        if len(fields) >= 3 and fields[2] == str(FIRST_UID):
            raise Failure("UID 1000 is already taken in the image")
    for line in group:
        fields = line.split(":")
        if len(fields) >= 3 and fields[2] == str(FIRST_UID):
            raise Failure("GID 1000 is already taken in the image")
    passwd.append(f"{name}:x:{FIRST_UID}:{FIRST_UID}:{answers.full_name}:{posixpath.join('/', 'home', name)}:/bin/bash")
    group = [_add_member(line, name) if line.startswith("sudo:") else line for line in group]
    group.append(f"{name}:x:{FIRST_UID}:")
    # Date of the last password change: the build day, not the day of the install.
    days = int(Program.epoch // 86400)
    shadow = image.text("/etc/shadow").splitlines()
    shadow.append(f"{name}:{answers.password_hash}:{days}:0:99999:7:::")
    changes = {
        "/etc/passwd": stream.content(_join(passwd)),
        "/etc/group": stream.content(_join(group)),
        "/etc/shadow": stream.content(_join(shadow)),
    }
    if image.is_file("/etc/gshadow"):
        gshadow = image.text("/etc/gshadow").splitlines()
        gshadow = [_add_member(line, name) if line.startswith("sudo:") else line for line in gshadow]
        gshadow.append(f"{name}:!::")
        changes["/etc/gshadow"] = stream.content(_join(gshadow))
    for path in ("/etc/subuid", "/etc/subgid"):
        if image.is_file(path):
            entries = image.text(path).splitlines()
            starts = [int(line.split(":")[1]) + int(line.split(":")[2])
                      for line in entries if line.count(":") == 2]
            start = max([100000] + starts)
            entries.append(f"{name}:{start}:65536")
            changes[path] = stream.content(_join(entries))
    return changes


def home(image, answers):
    """The user's home directory with copies of /etc/skel, owned by the user."""
    base = posixpath.join("/", "home", answers.user)
    changes = {base: stream.directory(0o700, FIRST_UID, FIRST_UID)}
    skel = image.resolve("/etc/skel")
    for member in image.walk_prefix(skel):
        rel = normalize(member.name)[len(skel):]
        target = base + rel
        mode = member.mode & 0o7777
        if member.isdir():
            changes[target] = stream.directory(mode, FIRST_UID, FIRST_UID)
        elif member.issym():
            changes[target] = stream.symlink(member.linkname, FIRST_UID, FIRST_UID)
        elif member.isfile() or member.islnk():
            changes[target] = stream.file(image.read(normalize(member.name)), mode, FIRST_UID, FIRST_UID)
    return changes


def identity(image, answers):
    hosts = f"127.0.0.1\tlocalhost\n127.0.1.1\t{answers.hostname}\n\n" \
            "# The following lines are desirable for IPv6 capable hosts\n" \
            "::1\tlocalhost ip6-localhost ip6-loopback\n" \
            "ff02::1\tip6-allnodes\nff02::2\tip6-allrouters\n"
    if image.is_file("/etc/hosts"):
        kept = [line for line in image.text("/etc/hosts").splitlines()
                if not re.match(r"^\s*127\.0\.1\.1\s", line)]
        if any(line.strip() for line in kept):
            lines, placed = [], False
            for line in kept:
                lines.append(line)
                if not placed and re.match(r"^\s*127\.0\.0\.1\s", line):
                    lines.append(f"127.0.1.1\t{answers.hostname}")
                    placed = True
            if not placed:
                lines.insert(0, f"127.0.1.1\t{answers.hostname}")
            hosts = _join(lines)
    return {
        "/etc/hostname": stream.content(answers.hostname + "\n") if image.is_file("/etc/hostname")
        else stream.file(answers.hostname + "\n"),
        "/etc/hosts": stream.content(hosts) if image.is_file("/etc/hosts") else stream.file(hosts),
    }


def keyboard(image, answers):
    path = "/etc/default/keyboard"
    values = {"XKBLAYOUT": answers.layout, "XKBVARIANT": answers.variant}
    if image.is_file(path):
        lines, done = [], set()
        for line in image.text(path).splitlines():
            match = re.match(r"^\s*(XKBLAYOUT|XKBVARIANT)\s*=", line)
            if match:
                if match[1] not in done:
                    lines.append(f'{match[1]}="{values[match[1]]}"')
                    done.add(match[1])
                continue
            lines.append(line)
        for key in ("XKBLAYOUT", "XKBVARIANT"):
            if key not in done:
                lines.append(f'{key}="{values[key]}"')
        return {path: stream.content(_join(lines))}
    text = ("# KEYBOARD CONFIGURATION FILE\n\n# Consult the keyboard(5) manual page.\n\n"
            f'XKBMODEL="pc105"\nXKBLAYOUT="{answers.layout}"\nXKBVARIANT="{answers.variant}"\n'
            'XKBOPTIONS=""\n\nBACKSPACE="guess"\n')
    return {path: stream.file(text)}


def timezone(image, answers):
    changes = {"/etc/localtime": stream.symlink(posixpath.join("/usr/share/zoneinfo", answers.timezone))}
    if image.is_file("/etc/timezone"):
        changes["/etc/timezone"] = stream.content(answers.timezone + "\n")
    return changes


def _lightdm_files(image, extra):
    """LightDM's configuration files in the order it reads them."""
    ordered = []
    for directory in ("/usr/share/lightdm/lightdm.conf.d", "/usr/local/share/lightdm/lightdm.conf.d",
                      "/etc/xdg/lightdm/lightdm.conf.d", "/etc/lightdm/lightdm.conf.d"):
        names = set()
        if image.exists(directory):
            names.update(n for n in image.listdir(directory) if n.endswith(".conf"))
        names.update(posixpath.basename(p) for p in extra if posixpath.dirname(p) == directory)
        ordered.extend(posixpath.join(directory, n) for n in sorted(names))
    ordered.append("/etc/lightdm/lightdm.conf")
    return ordered


def _seat_session(text):
    parser = configparser.RawConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    try:
        parser.read_string(text)
    except configparser.Error:
        return None
    value = None
    for section in ("SeatDefaults", "Seat:*"):
        if parser.has_option(section, "user-session"):
            value = parser.get(section, "user-session")
    return value


def session(image, answers):
    """Make the chosen session LightDM's effective default."""
    dropin = "[Seat:*]\n" f"user-session={answers.session}\n"
    files = _lightdm_files(image, [LIGHTDM_DROPIN])
    later = files[files.index(LIGHTDM_DROPIN) + 1:]
    changes = {LIGHTDM_DROPIN: stream.file(dropin)}
    for path in later:
        if not image.is_file(path):
            continue
        text = image.text(path)
        if _seat_session(text) is None:
            continue
        # A later file sets its own default: change it there as well.
        lines, section = [], None
        for line in text.splitlines():
            header = re.match(r"^\s*\[([^\]]*)\]", line)
            if header:
                section = header[1]
            elif section in ("Seat:*", "SeatDefaults") and re.match(r"^\s*user-session\s*=", line):
                line = f"user-session={answers.session}"
            lines.append(line)
        changes[path] = stream.content(_join(lines))
    return changes


def fstab(root_uuid, esp_uuid):
    return ("# /etc/fstab: static file system information.\n"
            "# <file system> <mount point> <type> <options> <dump> <pass>\n"
            f"UUID={root_uuid}\t/\text4\terrors=remount-ro\t0\t1\n"
            f"UUID={esp_uuid}\t/boot/efi\tvfat\tumask=0077\t0\t1\n")


def grub_config(kver, root_uuid):
    return f"""# Written by regolith-install.
serial --unit=0 --speed=115200 --word=8 --parity=no --stop=1
terminal_input console serial
terminal_output console serial
set timeout=3
set default=0

menuentry 'Regolith (Debian GNU/Linux 13)' {{
    insmod part_gpt
    insmod ext2
    insmod gzio
    search --no-floppy --fs-uuid --set=root {root_uuid}
    linux /boot/vmlinuz-{kver} root=UUID={root_uuid} ro console=tty0 console=ttyS0,115200n8
    initrd /boot/initrd.img-{kver}
}}
"""


GRUB_DEFAULTS = """# Written by regolith-install: GRUB and the kernel use the screen and the
# first serial port, also after update-grub regenerates grub.cfg.
GRUB_TERMINAL="console serial"
GRUB_SERIAL_COMMAND="serial --unit=0 --speed=115200 --word=8 --parity=no --stop=1"
GRUB_CMDLINE_LINUX="$GRUB_CMDLINE_LINUX console=tty0 console=ttyS0,115200n8"
"""


def installed_system(image, answers, root_uuid, esp_uuid):
    changes = {}
    changes.update(identity(image, answers))
    changes.update(accounts(image, answers))
    changes.update(home(image, answers))
    changes.update(keyboard(image, answers))
    changes.update(timezone(image, answers))
    changes.update(session(image, answers))
    text = fstab(root_uuid, esp_uuid)
    changes["/etc/fstab"] = stream.content(text) if image.is_file("/etc/fstab") else stream.file(text)
    kver = image.kernel_version
    changes["/boot/grub/grub.cfg"] = stream.file(grub_config(kver, root_uuid))
    changes["/etc/default/grub.d/90-regolith-console.cfg"] = stream.file(GRUB_DEFAULTS)
    if not image.exists("/boot/efi"):
        changes["/boot/efi"] = stream.directory(0o755)
    return changes
