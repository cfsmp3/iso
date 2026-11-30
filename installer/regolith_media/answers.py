"""The installer's answers file: parsing and validation against the image."""

import json
import posixpath
import re

from .common import Failure

SESSIONS = ("regolith-x11", "regolith-wayland")
HOSTNAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
USERNAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
CRYPT_CHARS = r"[./0-9A-Za-z]"
SHA512 = re.compile(rf"^\$6\$(rounds=[0-9]{{1,9}}\$)?{CRYPT_CHARS}{{1,16}}\${CRYPT_CHARS}{{86}}$")
YESCRYPT = re.compile(rf"^\$y\${CRYPT_CHARS}+\${CRYPT_CHARS}{{1,86}}\${CRYPT_CHARS}{{43}}$")
ZONE_PART = re.compile(r"^[A-Za-z0-9._+-]+$")

SCHEMA = {
    "hostname": str,
    "user": {"name": str, "full_name": str, "password_hash": str},
    "keyboard": {"layout": str, "variant": str},
    "timezone": str,
    "session": str,
}


class Answers:
    def __init__(self, data):
        self.hostname = data["hostname"]
        self.user = data["user"]["name"]
        self.full_name = data["user"]["full_name"]
        self.password_hash = data["user"]["password_hash"]
        self.layout = data["keyboard"]["layout"]
        self.variant = data["keyboard"]["variant"]
        self.timezone = data["timezone"]
        self.session = data["session"]


def _reject_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Failure(f"answers file: key {key!r} appears more than once")
        result[key] = value
    return result


def _check_shape(value, schema, where):
    if isinstance(schema, dict):
        if not isinstance(value, dict):
            raise Failure(f"answers file: {where or 'the top level'} must be a JSON object")
        unknown = sorted(set(value) - set(schema))
        if unknown:
            raise Failure(f"answers file: unknown key {where + '.' if where else ''}{unknown[0]}")
        missing = [key for key in schema if key not in value]
        if missing:
            raise Failure(f"answers file: missing key {where + '.' if where else ''}{missing[0]}")
        for key, sub in schema.items():
            _check_shape(value[key], sub, f"{where}.{key}" if where else key)
    elif not isinstance(value, schema):
        raise Failure(f"answers file: {where} must be a string")


def load(path):
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError as error:
        raise Failure(f"cannot read the answers file {path}: {error.strerror}")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicates)
    except ValueError as error:  # UnicodeDecodeError and JSONDecodeError
        raise Failure(f"the answers file {path} is not valid JSON: {error}")
    _check_shape(data, SCHEMA, "")
    return Answers(data)


def _xkb_catalogue(image):
    """{layout: set(variants)} from the image's XKB rules list."""
    for name in ("/usr/share/X11/xkb/rules/evdev.lst", "/usr/share/X11/xkb/rules/base.lst"):
        if image.is_file(name):
            text = image.text(name)
            break
    else:
        raise Failure("the image has no XKB rules list (xkb-data)")
    layouts, section = {}, None
    for line in text.splitlines():
        if line.startswith("!"):
            section = line[1:].strip()
            continue
        fields = line.split()
        if not fields:
            continue
        if section == "layout":
            layouts.setdefault(fields[0], set())
        elif section == "variant" and len(fields) >= 2 and fields[1].endswith(":"):
            layouts.setdefault(fields[1][:-1], set()).add(fields[0])
    return layouts


def _accounts(text):
    return {line.split(":", 1)[0] for line in text.splitlines() if line and not line.startswith("#")}


def validate(answers, image):
    """Every rule of the answers file, checked before anything is written."""
    if not HOSTNAME.match(answers.hostname):
        raise Failure(f"hostname {answers.hostname!r} is not a lower-case RFC 1123 label "
                      "of 1 to 63 characters")
    if not USERNAME.match(answers.user):
        raise Failure(f"user name {answers.user!r} must match ^[a-z][a-z0-9_-]{{0,31}}$")
    existing = _accounts(image.text("/etc/passwd")) | _accounts(image.text("/etc/group"))
    if answers.user in existing:
        raise Failure(f"user name {answers.user!r} is already an account or group of the image")
    if any(char in answers.full_name for char in ":,\n"):
        raise Failure("the user's full name must not contain ':', ',' or a newline")
    if not (SHA512.match(answers.password_hash) or YESCRYPT.match(answers.password_hash)):
        raise Failure("password_hash must be a crypt(3) SHA-512 ($6$...) or yescrypt ($y$...) hash")
    layouts = _xkb_catalogue(image)
    if answers.layout not in layouts:
        raise Failure(f"keyboard layout {answers.layout!r} is not known to the image's XKB data")
    if answers.variant and answers.variant not in layouts[answers.layout]:
        raise Failure(f"keyboard variant {answers.variant!r} is not a variant of "
                      f"layout {answers.layout!r} in the image's XKB data")
    zone = answers.timezone
    parts = zone.split("/")
    if (not zone or zone.startswith("/") or any(p in ("", ".", "..") for p in parts)
            or not all(ZONE_PART.match(p) for p in parts)):
        raise Failure(f"timezone {zone!r} is not a zone name")
    zonefile = posixpath.join("/usr/share/zoneinfo", zone)
    if not image.is_file(zonefile) or not image.read(zonefile).startswith(b"TZif"):
        raise Failure(f"timezone {zone!r} has no zoneinfo file in the image")
    if answers.session not in SESSIONS:
        raise Failure(f"session {answers.session!r} must be one of {', '.join(SESSIONS)}")
    return answers
