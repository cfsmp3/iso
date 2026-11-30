"""Packages from the sources: resolution with apt, and reading .deb files."""

import importlib.machinery
import importlib.util
import io
import re
import tarfile
from pathlib import Path

from .common import Failure, run

BUILDER = Path(__file__).resolve().parents[2] / "bin" / "regolith-minimal-rootfs"


def _builder():
    """The image builder, for its sources handling and private apt session."""
    if not BUILDER.is_file():
        raise Failure(f"{BUILDER} is missing")
    loader = importlib.machinery.SourceFileLoader("regolith_minimal_rootfs", str(BUILDER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def resolve_additions(sources, status, roots, workdir):
    """{name: version} apt adds to an installed set for ROOTS, plus their .deb paths."""
    builder = _builder()
    try:
        entries = builder.read_sources(sources)
        session = builder.AptSession(entries, workdir)
        # Resolve against what the image already has installed, and let apt
        # copy the packages out of file: archives into its own cache.
        (session.root / "status").write_bytes(status)
        builder.write_sources(entries, session.root / "sources" / "build.sources", "copy:")
        session.update()
        result = session.run("--simulate", "--quiet", "install", *roots)
        if result.returncode != 0:
            raise Failure(f"{', '.join(roots)} cannot be installed from {sources}:\n"
                          + (result.stdout + result.stderr).strip()[-3000:])
        additions = {}
        for line in result.stdout.splitlines():
            if line.startswith("Remv ") or re.match(r"^Inst \S+ \[", line):
                raise Failure(f"installing {', '.join(roots)} would change the image's packages: {line}")
            match = re.match(r"^Inst (\S+) \((\S+) ", line)
            if match:
                additions[match[1]] = match[2]
        if not additions:
            raise Failure(f"apt found nothing to install for {', '.join(roots)}")
        result = session.run("--quiet", "--yes", "--download-only", "install", *roots)
        if result.returncode != 0:
            raise Failure("cannot fetch the packages:\n" + (result.stdout + result.stderr).strip()[-3000:])
    except builder.Failure as error:
        raise Failure(str(error))
    debs = {}
    for path in sorted((session.root / "cache" / "archives").glob("*.deb")):
        package = Package(path, workdir)
        debs[package.name] = package
    for name, version in additions.items():
        if name not in debs or debs[name].version != version:
            raise Failure(f"apt did not fetch {name} {version}")
    return {name: debs[name] for name in additions}


class Package:
    """A downloaded .deb: control fields, maintainer files and data members."""

    def __init__(self, path, workdir):
        self.path = path
        control_tar = run(["dpkg-deb", "--ctrl-tarfile", path], workdir).stdout
        data_tar = run(["dpkg-deb", "--fsys-tarfile", path], workdir).stdout
        self.control_files = {}
        with tarfile.open(fileobj=io.BytesIO(control_tar), mode="r:") as archive:
            for member in archive:
                if member.isfile():
                    name = member.name.lstrip("./")
                    self.control_files[name] = (archive.extractfile(member).read(), member.mode & 0o7777)
        self.control = self.control_files["control"][0].decode()
        self.fields = {}
        for match in re.finditer(r"^([A-Za-z0-9-]+):[ \t]*(.*(?:\n[ \t].*)*)", self.control, re.M):
            self.fields[match[1]] = match[2]
        self.name = self.fields["Package"]
        self.version = self.fields["Version"]
        self.arch = self.fields.get("Architecture", "all")
        self.members = []
        with tarfile.open(fileobj=io.BytesIO(data_tar), mode="r:") as archive:
            for member in archive:
                data = archive.extractfile(member).read() if member.isfile() else b""
                self.members.append((member, data))

    @property
    def info_name(self):
        if self.fields.get("Multi-Arch") == "same":
            return f"{self.name}:{self.arch}"
        return self.name

    def file(self, path):
        for member, data in self.members:
            if member.name.lstrip(".") == path and member.isfile():
                return data, member.mode & 0o7777
        raise Failure(f"{self.name} has no {path}")

    def status_stanza(self, conffile_sums):
        lines = self.control.rstrip("\n").split("\n")
        out = [lines[0], "Status: install ok installed"] + lines[1:]
        if conffile_sums:
            out.insert(2, "Conffiles:\n" + "\n".join(f" {path} {digest}" for path, digest in conffile_sums))
        return "\n".join(out) + "\n"
