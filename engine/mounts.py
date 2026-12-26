"""Read-only comparison of trusted Linux declarations and the current namespace."""
import os
import re
import stat
from pathlib import Path

from .credentials import capture, environment

FSTAB = Path("/etc/fstab")
MOUNTINFO = Path("/proc/self/mountinfo")
LSBLK = ("lsblk", "-nrpo", "NAME,UUID")


def decode(field):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), field)


def declaration(mount):
    matches = []
    for line in FSTAB.read_text().splitlines():
        fields = line.partition("#")[0].split()
        if not fields:
            continue
        if len(fields) < 2:
            raise OSError("Malformed fstab")
        target = decode(fields[1])
        if os.path.normpath("/" + target.lstrip("/")) != str(mount):
            continue
        if (target != str(mount) or len(fields) not in (4, 5, 6)
                or any(not n.isdecimal() for n in fields[4:])
                or {"bind", "rbind", "move", "remount", "prefixpath", "unc", "subvol", "subvolid"}
                & {opt.partition("=")[0] for opt in fields[3].split(",")}):
            raise OSError("Unsupported mount declaration")
        matches.append((decode(fields[0]), fields[2]))
    if len(matches) != 1:
        raise OSError("Missing or ambiguous mount declaration")
    source, kind = matches[0]
    if kind == "cifs":
        if (not re.fullmatch(r"//[\w.-]+/[^/\\]+", source)
                or any(x in (".", "..") for x in source.split("/")[2:])):
            raise OSError("Unsupported CIFS source")
    elif (kind not in {"ext2", "ext3", "ext4", "xfs", "vfat", "exfat", "ntfs3"}
          or not re.fullmatch(r"UUID=[A-Fa-f0-9]+(?:-[A-Fa-f0-9]+)*|/dev/[\w.-]+", source)
          or source in ("/dev/.", "/dev/..")):
        raise OSError("Unsupported disk declaration")
    return source, kind


def device(path):
    info = Path(path).stat()
    if not stat.S_ISBLK(info.st_mode):
        raise OSError("Expected block device")
    return info.st_rdev


def disk(source):
    if not source.startswith("UUID="):
        return device(source)
    uuid = source[5:]
    rows = capture(LSBLK, environment()).splitlines()
    matches = [row.split()[0] for row in rows if row.split()[1:] == [uuid]]
    if len(matches) != 1:
        raise OSError("Unresolved or ambiguous UUID")
    expected = device(Path("/dev/disk/by-uuid") / uuid)
    if device(matches[0]) != expected:
        raise OSError("Unresolved or ambiguous UUID")
    return expected


def live(mount, path):
    source, kind = declaration(mount)
    rows = [line.split() for line in MOUNTINFO.read_text().splitlines()]
    for row in rows:
        if len(row) < 10:
            raise OSError("Malformed mountinfo")
        other = Path(decode(row[4]))
        if other != mount and other.is_relative_to(mount) and (
                other.is_relative_to(path) or path.is_relative_to(other)):
            raise OSError("Nested mount in backup path")
    matches = [r for r in rows if decode(r[4]) == str(mount)]
    if len(matches) != 1:
        raise OSError("Missing or stacked mount")
    row = matches[0]
    if row[-4] != "-" or row[3] != "/" or row[-3] != kind:
        raise OSError("Unexpected filesystem or root")
    actual = decode(row[-2])
    dev = mount.stat().st_dev
    if row[2] != f"{os.major(dev)}:{os.minor(dev)}":
        raise OSError("Mount device changed")
    if kind == "cifs":
        if actual != source:
            raise OSError("Unexpected CIFS share")
    elif disk(source) != dev or device(actual) != dev:
        raise OSError("Unexpected disk")
    return int(row[0]), source, kind, dev


def unmanaged(path):
    """Do not treat an absent disk or share as ordinary local storage."""
    for line in FSTAB.read_text().splitlines():
        fields = line.partition("#")[0].split()
        if len(fields) >= 2:
            point = Path(decode(fields[1]))
            if point.is_absolute() and point != Path("/") and (
                    path.is_relative_to(point) or point.is_relative_to(path)):
                raise OSError("Unaccounted fstab mount")
    no_nested(path, unmanaged_path=True)


def no_nested(path, *, unmanaged_path=False):
    for row in MOUNTINFO.read_text().splitlines():
        fields = row.split()
        if len(fields) < 10 or fields[-4] != "-":
            raise OSError("Malformed mountinfo")
        point = Path(decode(fields[4]))
        if point.is_relative_to(path) or (
                unmanaged_path and point != Path("/") and path.is_relative_to(point)
                and (fields[-3] == "cifs" or fields[-2].startswith("/dev/"))):
            raise OSError("Undeclared or nested mount")
