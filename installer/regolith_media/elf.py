"""Just enough ELF parsing to follow shared-library dependencies."""

import struct

PT_LOAD, PT_DYNAMIC, PT_INTERP = 1, 2, 3
DT_NULL, DT_NEEDED, DT_STRTAB, DT_RPATH, DT_RUNPATH = 0, 1, 5, 15, 29


class ElfInfo:
    def __init__(self):
        self.interp = None
        self.needed = []
        self.runpath = []


def parse(data):
    """ElfInfo for a 64-bit little-endian ELF image, or None for anything else."""
    if len(data) < 64 or data[:4] != b"\x7fELF" or data[4] != 2 or data[5] != 1:
        return None
    try:
        (phoff,) = struct.unpack_from("<Q", data, 0x20)
        phentsize, phnum = struct.unpack_from("<HH", data, 0x36)
        loads, dynamic, info = [], None, ElfInfo()
        for index in range(phnum):
            base = phoff + index * phentsize
            p_type, _flags, p_offset, p_vaddr, _paddr, p_filesz = struct.unpack_from("<IIQQQQ", data, base)
            if p_type == PT_LOAD:
                loads.append((p_vaddr, p_offset, p_filesz))
            elif p_type == PT_DYNAMIC:
                dynamic = (p_offset, p_filesz)
            elif p_type == PT_INTERP:
                info.interp = data[p_offset:p_offset + p_filesz].split(b"\0", 1)[0].decode()
        if dynamic is None:
            return info
        entries, strtab = [], None
        offset, size = dynamic
        for pos in range(offset, offset + size, 16):
            tag, value = struct.unpack_from("<qQ", data, pos)
            if tag == DT_NULL:
                break
            if tag == DT_STRTAB:
                strtab = value
            entries.append((tag, value))
        if strtab is None:
            return info
        for vaddr, file_offset, filesz in loads:
            if vaddr <= strtab < vaddr + filesz:
                strtab_offset = strtab - vaddr + file_offset
                break
        else:
            return info

        def string(at):
            start = strtab_offset + at
            return data[start:data.index(b"\0", start)].decode()

        for tag, value in entries:
            if tag == DT_NEEDED:
                info.needed.append(string(value))
            elif tag in (DT_RUNPATH, DT_RPATH):
                info.runpath.extend(part for part in string(value).split(":") if part)
        return info
    except (struct.error, ValueError, UnicodeDecodeError):
        return None
