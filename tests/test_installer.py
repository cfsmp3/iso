"""Unit tests of regolith-install and regolith-make-iso (installer/regolith_media).

They need python3, zstd and fdisk only; no root rights, no image build:

    python3 tests/test_installer.py
"""

import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "installer"))

from regolith_media import answers, common, cpio, disk, elf, stream, system  # noqa: E402
from regolith_media.image import Image  # noqa: E402

SHA512 = "$6$saltsalt$" + "a" * 86
YESCRYPT = "$y$j9T$saltsaltsalt$" + "b" * 43
KVER = "6.12.0-1-amd64"
XKB = """! model
  pc105           Generic 105-key PC

! layout
  us              English (US)
  es              Spanish

! variant
  dvorak          us: English (Dvorak)
  cat             es: Catalan (Spain, with middle-dot L)
"""


def answers_data(**changes):
    data = {
        "hostname": "regolith-laptop",
        "user": {"name": "ana", "full_name": "Ana Example", "password_hash": YESCRYPT},
        "keyboard": {"layout": "es", "variant": ""},
        "timezone": "Europe/Madrid",
        "session": "regolith-wayland",
    }
    for key, value in changes.items():
        if key.startswith("user_"):
            data["user"][key[5:]] = value
        elif key.startswith("keyboard_"):
            data["keyboard"][key[9:]] = value
        else:
            data[key] = value
    return data


class ImageFixture(unittest.TestCase):
    """A small root filesystem archive with what the installer reads."""

    files = {
        "etc/passwd": "root:x:0:0:root:/root:/bin/bash\nlightdm:x:101:101::/var/lib/lightdm:/bin/false\n",
        "etc/group": "root:x:0:\nsudo:x:27:\nlightdm:x:101:\n",
        "etc/shadow": "root:*:20000:0:99999:7:::\nlightdm:*:20000:0:99999:7:::\n",
        "etc/gshadow": "root:*::\nsudo:*::\nlightdm:!::\n",
        "etc/hosts": "127.0.0.1\tlocalhost\n127.0.1.1\tregolith\n",
        "etc/hostname": "regolith\n",
        "etc/skel/.bashrc": "# bashrc\n",
        "etc/lightdm/lightdm.conf": "[Seat:*]\n#user-session=default\n",
        "usr/share/lightdm/lightdm.conf.d/50-regolith.conf": "[Seat:*]\nuser-session=regolith-x11\n",
        "var/lib/dpkg/status": "Package: base-files\nStatus: install ok installed\nVersion: 13.8\n",
        "usr/share/X11/xkb/rules/evdev.lst": XKB,
        f"boot/vmlinuz-{KVER}": "kernel",
        f"boot/initrd.img-{KVER}": "initrd",
    }

    def setUp(self):
        self.work = tempfile.TemporaryDirectory(prefix="regolith-installer-test.")
        self.addCleanup(self.work.cleanup)
        self.dir = Path(self.work.name)
        self.tar = self.dir / "rootfs.tar"
        with tarfile.open(self.tar, "w", format=tarfile.PAX_FORMAT) as archive:
            for name in ("etc", "etc/skel", "etc/lightdm", "home", "usr", "usr/lib", "boot"):
                self._add(archive, name, tarfile.DIRTYPE, mode=0o755)
            self._add(archive, "lib", tarfile.SYMTYPE, linkname="usr/lib")
            for name, text in self.files.items():
                self._add(archive, name, data=text.encode())
            self._add(archive, "usr/share/zoneinfo/Europe/Madrid", data=b"TZif2" + b"\0" * 40)
            self._add(archive, "usr/bin/ping", data=b"ping", mode=0o755,
                      pax={"SCHILY.xattr.security.capability": "\x01\x00\x00\x02"})
        self.image = Image(self.tar)
        self.addCleanup(self.image.archive.close)

    @staticmethod
    def _add(archive, name, kind=tarfile.REGTYPE, data=b"", mode=0o644, linkname="", pax=None):
        info = tarfile.TarInfo("./" + name)
        info.type, info.mode, info.mtime, info.linkname = kind, mode, 1700000000, linkname
        if pax:
            info.pax_headers = pax
        info.size = len(data) if kind == tarfile.REGTYPE else 0
        archive.addfile(info, io.BytesIO(data) if kind == tarfile.REGTYPE else None)

    def answers_file(self, data):
        path = self.dir / "answers.json"
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        return path

    def edited(self, changes):
        """{path: TarInfo, data} of IMAGE with CHANGES applied by stream.write."""
        out = io.BytesIO()
        stream.write(self.image, changes, out, now=1700000000)
        out.seek(0)
        result = {}
        with tarfile.open(fileobj=out, mode="r:") as archive:
            for member in archive:
                data = archive.extractfile(member).read() if member.isfile() else None
                result[member.name.removeprefix(".")] = (member, data)
        return result


class AnswersTest(ImageFixture):
    def check(self, data, message):
        with self.assertRaisesRegex(common.Failure, message):
            answers.validate(answers.load(self.answers_file(data)), self.image)

    def test_valid_answers(self):
        for password_hash in (SHA512, YESCRYPT):
            loaded = answers.load(self.answers_file(answers_data(user_password_hash=password_hash)))
            self.assertIs(answers.validate(loaded, self.image), loaded)
        loaded = answers.load(self.answers_file(answers_data(keyboard_layout="us", keyboard_variant="dvorak")))
        answers.validate(loaded, self.image)

    def test_shape(self):
        self.check("{", "not valid JSON")
        self.check('{"hostname": "a", "hostname": "b"}', "more than once")
        self.check([], "must be a JSON object")
        self.check(dict(answers_data(), extra=1), "unknown key extra")
        data = answers_data()
        del data["user"]["full_name"]
        self.check(data, "missing key user.full_name")
        self.check(answers_data(timezone=5), "timezone must be a string")

    def test_rules(self):
        self.check(answers_data(hostname="Laptop"), "hostname")
        self.check(answers_data(hostname="a" * 64), "hostname")
        self.check(answers_data(user_name="lightdm"), "already an account")
        self.check(answers_data(user_name="sudo"), "already an account")
        self.check(answers_data(user_name="1ana"), "user name")
        self.check(answers_data(user_full_name="Ana, Example"), "full name")
        self.check(answers_data(user_password_hash="$1$md5$hash"), "password_hash")
        self.check(answers_data(keyboard_layout="xx"), "layout 'xx'")
        self.check(answers_data(keyboard_variant="dvorak"), "variant 'dvorak'")
        self.check(answers_data(timezone="Europe/Paris"), "no zoneinfo")
        self.check(answers_data(timezone="../etc/passwd"), "not a zone name")
        self.check(answers_data(session="gnome"), "session")


class SystemTest(ImageFixture):
    def setUp(self):
        super().setUp()
        common.Program.epoch = 1700000000
        self.answers = answers.load(self.answers_file(answers_data()))

    def test_installed_system(self):
        changes = system.installed_system(self.image, self.answers, "root-uuid", "ABCD-1234")
        tree = self.edited(changes)
        text = {path: data.decode() for path, (member, data) in tree.items() if data is not None}
        self.assertIn("ana:x:1000:1000:Ana Example:/home/ana:/bin/bash\n", text["/etc/passwd"])
        self.assertIn("sudo:x:27:ana\n", text["/etc/group"])
        self.assertIn("sudo:*::ana\n", text["/etc/gshadow"])
        self.assertIn(f"ana:{YESCRYPT}:19675:0:99999:7:::\n", text["/etc/shadow"])
        self.assertTrue(text["/etc/shadow"].startswith("root:*:"))
        self.assertEqual(text["/etc/hostname"], "regolith-laptop\n")
        self.assertIn("127.0.1.1\tregolith-laptop\n", text["/etc/hosts"])
        self.assertNotIn("\tregolith\n", text["/etc/hosts"])
        home, _ = tree["/home/ana"]
        self.assertEqual((home.uid, home.gid, home.mode & 0o7777, home.isdir()), (1000, 1000, 0o700, True))
        bashrc, _ = tree["/home/ana/.bashrc"]
        self.assertEqual((bashrc.uid, bashrc.gid), (1000, 1000))
        # No keyboard file in the image: a complete one is written.
        self.assertIn('XKBLAYOUT="es"\nXKBVARIANT=""\n', text["/etc/default/keyboard"])
        localtime, _ = tree["/etc/localtime"]
        self.assertEqual(localtime.linkname, "/usr/share/zoneinfo/Europe/Madrid")
        self.assertIn("UUID=root-uuid\t/\text4", text["/etc/fstab"])
        self.assertIn("UUID=ABCD-1234\t/boot/efi\tvfat", text["/etc/fstab"])
        self.assertIn(f"linux /boot/vmlinuz-{KVER} root=UUID=root-uuid", text["/boot/grub/grub.cfg"])
        self.assertIn("console=ttyS0,115200n8", text["/boot/grub/grub.cfg"])
        self.assertTrue(tree["/boot/efi"][0].isdir())
        # The image's kernel, initramfs and capabilities are kept.
        self.assertEqual(text[f"/boot/initrd.img-{KVER}"], "initrd")
        self.assertEqual(tree["/usr/bin/ping"][0].pax_headers["SCHILY.xattr.security.capability"],
                         "\x01\x00\x00\x02")

    def test_session_is_lightdm_effective_default(self):
        tree = self.edited(system.session(self.image, self.answers))
        dropin = tree[system.LIGHTDM_DROPIN][1].decode()
        self.assertEqual(dropin, "[Seat:*]\nuser-session=regolith-wayland\n")
        # The package's 50-regolith.conf is read before the drop-in and is
        # left alone; lightdm.conf is read after it but sets nothing.
        self.assertEqual(tree["/usr/share/lightdm/lightdm.conf.d/50-regolith.conf"][1].decode(),
                         self.files["usr/share/lightdm/lightdm.conf.d/50-regolith.conf"])
        self.assertEqual(tree["/etc/lightdm/lightdm.conf"][1].decode(), self.files["etc/lightdm/lightdm.conf"])

    def test_later_lightdm_setting_is_rewritten(self):
        self.files = dict(self.files, **{"etc/lightdm/lightdm.conf": "[Seat:*]\nuser-session=regolith-x11\n"})
        ImageFixture.setUp(self)
        changes = system.session(self.image, self.answers)
        self.assertEqual(changes["/etc/lightdm/lightdm.conf"].data, b"[Seat:*]\nuser-session=regolith-wayland\n")


class StreamTest(ImageFixture):
    def test_added_paths_follow_symlinked_parents(self):
        tree = self.edited({"/lib/live/boot/9990-main.sh": stream.file("main\n", 0o755)})
        # /lib stays the merged-/usr link; the file lands below /usr/lib.
        self.assertTrue(tree["/lib"][0].issym())
        self.assertEqual(tree["/usr/lib/live/boot/9990-main.sh"][1], b"main\n")
        self.assertTrue(tree["/usr/lib/live"][0].isdir())
        self.assertNotIn("/lib/live", tree)

    def test_content_keeps_owner_mode_and_attributes(self):
        tree = self.edited({"/usr/bin/ping": stream.content(b"new")})
        member, data = tree["/usr/bin/ping"]
        self.assertEqual((data, member.mode), (b"new", 0o755))
        self.assertIn("SCHILY.xattr.security.capability", member.pax_headers)

    def test_same_path_twice_is_refused(self):
        with self.assertRaisesRegex(common.Failure, "changed twice"):
            self.edited({"/lib/x": stream.file("a"), "/usr/lib/x": stream.file("b")})


class CpioTest(unittest.TestCase):
    def test_pack_and_read_back(self):
        with tempfile.TemporaryDirectory() as work:
            ramdisk = cpio.Initramfs.__new__(cpio.Initramfs)
            ramdisk.tree = {}
            ramdisk.put("usr/bin/sh", cpio.Entry(0o100755, b"shell"))
            ramdisk.put("bin", cpio.Entry(0o120777, b"usr/bin"))
            ramdisk.put("kernel/x86/microcode/GenuineIntel.bin", cpio.Entry(0o100644, b"ucode"))
            ramdisk.put("bin/mount", cpio.Entry(0o100755, b"mount"))
            self.assertIn("usr/bin/mount", ramdisk.tree)
            self.assertEqual(ramdisk.resolve("/bin/sh"), "usr/bin/sh")
            data = ramdisk.pack(Path(work), level=1)
            # Early microcode stays in a leading uncompressed archive.
            early = data[:data.index(b"TRAILER!!!")]
            self.assertTrue(early.startswith(b"070701"))
            self.assertIn(b"ucode", early)
            self.assertNotIn(b"shell", early)
            again = cpio.Initramfs(data, Path(work))
            self.assertEqual(again.tree["usr/bin/sh"].data, b"shell")
            self.assertEqual(again.tree["bin"].data, b"usr/bin")
            self.assertEqual(again.tree["kernel/x86/microcode/GenuineIntel.bin"].data, b"ucode")
            self.assertTrue(again.tree["usr/bin"].is_dir())


class ElfTest(unittest.TestCase):
    def test_reads_interpreter_and_needed(self):
        info = elf.parse(Path("/usr/bin/true").read_bytes())
        self.assertEqual(info.interp, "/lib64/ld-linux-x86-64.so.2")
        self.assertIn("libc.so.6", info.needed)
        self.assertIsNone(elf.parse(b"#!/bin/sh\n"))


class DiskTest(unittest.TestCase):
    def test_layout_on_a_disk_not_a_whole_number_of_mib(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "disk.img"
            size = 5 * 1024 ** 3 + 7 * disk.MIB + 26112
            with open(path, "wb") as handle:
                handle.truncate(size)
            target = disk.Target(str(path))
            self.assertEqual(target.size, size)
            self.assertEqual(target.root_end, size - 33 * disk.SECTOR)
            script = target.partition_script("11111111-2222-4333-8444-555555555555",
                                             "aaaaaaaa-2222-4333-8444-555555555555",
                                             "bbbbbbbb-2222-4333-8444-555555555555")
            subprocess.run(["sfdisk", "--quiet", "--no-reread", "--no-tell-kernel", str(path)],
                           input=script, text=True, check=True, capture_output=True)
            dump = json.loads(subprocess.run(["sfdisk", "--json", str(path)], text=True,
                                             check=True, capture_output=True).stdout)
            esp, root = dump["partitiontable"]["partitions"]
            self.assertEqual((esp["start"], esp["size"], esp["type"]), (2048, 1048576, disk.ESP_TYPE))
            self.assertEqual(root["type"], disk.ROOT_TYPE)
            self.assertEqual((root["start"] + root["size"]) * disk.SECTOR, target.root_end)

    def test_copy_into_keeps_holes_and_data(self):
        with tempfile.TemporaryDirectory() as work:
            source = Path(work) / "fs.img"
            with open(source, "wb") as handle:
                handle.write(b"head")
                handle.seek(3 * disk.MIB)
                handle.write(b"tail")
            target = Path(work) / "disk.img"
            target.write_bytes(b"\xff" * (5 * disk.MIB))
            fd = os.open(target, os.O_RDWR)
            try:
                disk.copy_into(source, fd, disk.MIB, block_device=True)
            finally:
                os.close(fd)
            data = target.read_bytes()
            self.assertEqual(data[disk.MIB:disk.MIB + 4], b"head")
            self.assertEqual(data[disk.MIB + 4:4 * disk.MIB], b"\0" * (3 * disk.MIB - 4))
            self.assertEqual(data[4 * disk.MIB:4 * disk.MIB + 4], b"tail")
            self.assertEqual(data[:disk.MIB], b"\xff" * disk.MIB)


class CommonTest(unittest.TestCase):
    def test_seed_is_deterministic(self):
        self.assertEqual(common.Seed("a", b"b", 1).uuid("disk"), common.Seed("a", b"b", 1).uuid("disk"))
        self.assertNotEqual(common.Seed("a", b"b", 1).uuid("disk"), common.Seed("a", b"b", 2).uuid("disk"))
        self.assertNotEqual(common.Seed("ab").uuid("x"), common.Seed("a", "b").uuid("x"))
        self.assertEqual(common.Seed("a").uuid("x")[14], "4")

    def test_parse_options(self):
        names = ("--image", "--output")
        # Relative paths are made absolute: the tools run in the work directory.
        self.assertEqual(common.parse_options(["--output", "out/o.iso", "--image", "/i.tar"], names, "usage"),
                         {"--output": os.path.join(os.getcwd(), "out/o.iso"), "--image": "/i.tar"})
        for argv, message in ((["--image", "i"], "missing --output"),
                              (["--image", "i", "--image", "j", "--output", "o"], "more than once"),
                              (["--image"], "needs a value"),
                              (["--image", "", "--output", "o"], "non-empty"),
                              (["--image", "i", "--output", "o", "extra"], "unexpected argument")):
            with self.assertRaisesRegex(common.Failure, message):
                common.parse_options(argv, names, "usage")

    def test_build_epoch(self):
        image = type("FakeImage", (), {"members": [tarfile.TarInfo("a"), tarfile.TarInfo("b")]})()
        image.members[0].mtime, image.members[1].mtime = 5, 9
        saved = os.environ.pop("SOURCE_DATE_EPOCH", None)
        try:
            self.assertEqual(common.build_epoch(image), 9)
            os.environ["SOURCE_DATE_EPOCH"] = "1234"
            self.assertEqual(common.build_epoch(image), 1234)
            os.environ["SOURCE_DATE_EPOCH"] = "yesterday"
            with self.assertRaises(common.Failure):
                common.build_epoch(image)
        finally:
            os.environ.pop("SOURCE_DATE_EPOCH", None)
            if saved is not None:
                os.environ["SOURCE_DATE_EPOCH"] = saved


if __name__ == "__main__":
    unittest.main()
