"""Shared helpers of regolith-install and regolith-make-iso."""

import hashlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
MULTIARCH = "x86_64-linux-gnu"


class Failure(Exception):
    """An error reported on stderr; the command exits non-zero."""


class Program:
    """Name used in messages, set by each command's entry point."""

    name = "regolith"
    # The build time (seconds since the epoch) every recorded timestamp
    # uses; see build_epoch(). Passed on to the tools as SOURCE_DATE_EPOCH.
    epoch = None


def log(message):
    print(f"{Program.name}: {message}", file=sys.stderr, flush=True)


def tool_env(workdir, epoch=True):
    """A minimal, predictable environment for the tools this package runs.

    With EPOCH, tools that honour SOURCE_DATE_EPOCH (mke2fs, mkfs.vfat,
    mtools, xorriso) get the build time instead of the time of day.
    """
    env = {
        "PATH": SYSTEM_PATH,
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "HOME": os.environ.get("HOME") or str(workdir),
        "TMPDIR": str(workdir),
    }
    if epoch and Program.epoch is not None:
        env["SOURCE_DATE_EPOCH"] = str(Program.epoch)
    return env


def build_epoch(image):
    """The build time: SOURCE_DATE_EPOCH, or else the newest time in the image.

    Never the time of day, so identical inputs give identical output.
    """
    value = os.environ.get("SOURCE_DATE_EPOCH")
    if value is not None:
        value = value.strip()
        if not value.isdigit() or len(value) > 12:
            raise Failure(f"SOURCE_DATE_EPOCH must be a number of seconds, not {value!r}")
        epoch = int(value)
    else:
        epoch = max((int(member.mtime) for member in image.members), default=0)
    Program.epoch = epoch
    return epoch


class Seed:
    """Identifiers derived from the inputs: the same inputs, the same values."""

    def __init__(self, *parts):
        digest = hashlib.sha256()
        for part in parts:
            data = part if isinstance(part, bytes) else str(part).encode()
            digest.update(len(data).to_bytes(8, "little"))
            digest.update(data)
        self.key = digest.digest()

    def bytes(self, label, size=16):
        return hashlib.sha256(self.key + label.encode()).digest()[:size]

    def uuid(self, label):
        """A UUID string in the random (version 4) format."""
        return str(uuid.UUID(bytes=self.bytes(label), version=4))


def run(argv, workdir, *, input=None, stdin=None, stdout=None, check=True, what=None, cwd=None, epoch=True):
    """Run a tool; on failure raise Failure with the tail of its output.

    INPUT is bytes for its standard input, STDIN a file object to read it
    from; without either it reads /dev/null.
    """
    if stdin is None and input is None:
        stdin = subprocess.DEVNULL
    try:
        result = subprocess.run(
            [str(part) for part in argv],
            input=input,
            stdout=subprocess.PIPE if stdout is None else stdout,
            stderr=subprocess.PIPE,
            stdin=stdin,
            env=tool_env(workdir, epoch),
            cwd=str(cwd or workdir),
        )
    except FileNotFoundError:
        raise Failure(f"{argv[0]} is not installed")
    if check and result.returncode != 0:
        detail = result.stderr
        if isinstance(detail, bytes):
            detail = detail.decode(errors="replace")
        detail = detail.strip()[-2000:]
        raise Failure(f"{what or Path(str(argv[0])).name} failed (status {result.returncode})"
                      + (f":\n{detail}" if detail else ""))
    return result


def require_tools(*names):
    missing = [name for name in names if shutil.which(name, path=SYSTEM_PATH) is None]
    if missing:
        raise Failure("required programs are missing: " + ", ".join(missing))


def private_workdir(prefix):
    base = os.environ.get("TMPDIR") or tempfile.gettempdir()
    try:
        path = Path(tempfile.mkdtemp(prefix=f"{prefix}.", dir=base))
    except OSError as error:
        raise Failure(f"cannot create a work directory in {base}: {error.strerror}")
    return path


def terminate(signum, _frame):
    raise Failure(f"interrupted by signal {signum}")


def entry_point(name, main, argv):
    """Common signal handling, work directory and error reporting."""
    Program.name = name
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        if signal.getsignal(signum) != signal.SIG_IGN:
            signal.signal(signum, terminate)
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    os.umask(os.umask(0o022) | 0o022)
    workdir = None
    try:
        workdir = private_workdir(name)
        main(argv, workdir)
        return 0
    except Failure as error:
        log(f"error: {error}")
        return 1
    except KeyboardInterrupt:
        log("error: interrupted")
        return 1
    finally:
        if workdir is not None:
            shutil.rmtree(workdir, ignore_errors=True)


def parse_options(argv, names, usage):
    """--name PATH pairs, each exactly once, all required.

    The paths are made absolute: the tools run in the work directory.
    """
    options = {}
    rest = list(argv)
    while rest:
        option = rest.pop(0)
        if option in ("-h", "--help"):
            print(usage)
            raise SystemExit(0)
        if option not in names:
            raise Failure(f"unexpected argument {option!r}\n{usage}")
        if option in options:
            raise Failure(f"{option} given more than once\n{usage}")
        if not rest:
            raise Failure(f"{option} needs a value\n{usage}")
        value = rest.pop(0)
        if not value:
            raise Failure(f"{option} needs a non-empty value\n{usage}")
        options[option] = os.path.abspath(value)
    missing = [name for name in names if name not in options]
    if missing:
        raise Failure(f"missing {' and '.join(missing)}\n{usage}")
    return options
