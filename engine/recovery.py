"""Validate restore entries before allowing any target writes."""
import errno
import gzip
import json
import math
import os
import shutil
import stat
import tarfile
import tempfile
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path

from .commands import unique_object
from .storage import FLAGS, identity, open_directory


class Rejected(Exception):
    """Only fixed, operator-safe error messages belong here."""


@dataclass
class Entry:
    kind: str
    size: int = 0
    link: str = ""
    member: tarfile.TarInfo | None = None


def relative(name):
    if (not name or name.startswith("/") or "\\" in name or "\0" in name
            or any(p in ("", ".", "..") for p in name.split("/"))):
        raise Rejected("Unsafe backup member path")
    return Path(name)


def validate(entries, dry=False):
    for path, entry in list(entries.items()):
        for parent in path.parents:
            if entries.setdefault(parent, Entry("dir")).kind != "dir":
                raise Rejected("Backup traverses a non-directory")
    for path, entry in entries.items():
        if entry.kind == "hard":
            ref = entries.get(relative(entry.link))
            if not ref or ref.kind != "file":
                raise Rejected("Unsafe hard link")
    if not dry:
        links(entries)
    return entries


def existing(root, ref):
    if root is None:
        return None
    try:
        fd = open_directory(root / ref.parent)
        try:
            info = os.stat(ref.name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                return Entry("link", link=os.readlink(ref.name, dir_fd=fd))
            if stat.S_ISDIR(info.st_mode):
                return Entry("dir")
            if stat.S_ISREG(info.st_mode):
                return Entry("file")
            raise Rejected("Link resolves to special file")
        finally:
            os.close(fd)
    except FileNotFoundError:
        return None


def links(entries, root=None, only=None):
    """Expand relative references component by component in the merged namespace."""
    dangling = 0
    for name, entry in (entries.items() if only is None else [(only, entries[only])]):
        if entry.kind != "link":
            continue
        ref = name.parent
        pending = [name.name]
        hops = 0
        missing = False
        while pending:
            part = pending.pop()
            if part == "..":
                if ref == Path("."):
                    raise Rejected("Escaping symbolic link")
                ref = ref.parent
                continue
            candidate = ref / part
            item = entries.get(candidate) or existing(root, candidate)
            if item is None:
                missing = True
                ref = candidate
            elif item.kind == "link":
                hops += 1
                if (hops > 40 or not item.link or item.link.startswith("/")
                        or "\\" in item.link or "\0" in item.link):
                    raise Rejected("Unsafe or circular symbolic link")
                pending.extend(reversed(Path(item.link).parts))
            elif pending and item.kind != "dir":
                raise Rejected("Link traverses a non-directory")
            else:
                ref = candidate
        if ref in name.parents:
            raise Rejected("Circular directory link")
        dangling += missing
    return dangling


def inspect_archive(archive, path):
    entries = {}
    for member in archive:
        name = Path(".") if member.name == "." else relative(member.name)
        if (name in entries or member.size < 0 or member.sparse is not None
                or not math.isfinite(member.mtime)):
            raise Rejected("Duplicate or unsupported archive member")
        if member.isdir():
            kind = "dir"
        elif member.type in (tarfile.REGTYPE, tarfile.AREGTYPE):
            kind = "file"
        elif member.issym():
            kind = "link"
        elif member.islnk():
            kind = "hard"
        else:
            raise Rejected("Unsupported archive member")
        if (not entries and (name != Path(".") or kind != "dir")) or (kind != "file" and member.size):
            raise Rejected("Invalid archive structure")
        entries[name] = Entry(kind, member.size, member.linkname, member)
    # tarfile can silently stop at a bad header or missing end marker.
    with gzip.open(path) as raw:
        raw.seek(archive.offset)
        if raw.read(1024) != bytes(1024) or any(
                chunk.strip(b"\0") for chunk in iter(lambda: raw.read(65536), b"")):
            raise Rejected("Invalid archive end marker")
    if not entries:
        raise Rejected("Missing archive root")
    return validate(entries)


def tree_entries(remote, local, dry, source=None, options=(), *, defer=False, missing=False):
    raw = remote.run("lsjson", source or remote.root, "-R", "--links", *options, missing=missing)
    items = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(items, list):
        raise Rejected("Invalid recursive listing")
    entries = {}
    for item in items:
        if (not isinstance(item, dict) or not isinstance(item.get("Path"), str)
                or type(item.get("IsDir")) is not bool or type(item.get("Size")) is not int):
            raise Rejected("Incomplete tree metadata")
        name = item["Path"]
        path = relative(name)
        size = item["Size"]
        if item.get("Name", path.name) != path.name:
            raise Rejected("Incomplete tree metadata")
        if item["IsDir"]:
            entry = Entry("dir")
        elif size < 0:
            raise Rejected("Unknown tree file size")
        elif name.endswith(".rclonelink"):
            path = relative(name.removesuffix(".rclonelink"))
            entry = Entry("link", size)
            if not dry:
                if local:
                    entry.link = os.readlink(Path(local) / path)
                else:
                    entry.link = remote.run("cat", remote.file(name), "--count", "4097").decode()
                if len(os.fsencode(entry.link)) != size or size > 4096:
                    raise Rejected("Invalid tree link")
        else:
            entry = Entry("file", size)
        if path in entries:
            raise Rejected("Ambiguous tree member")
        entries[path] = entry
    return entries if defer else validate(entries, dry)


def space(path, size):
    while not path.exists():
        path = path.parent
    if shutil.disk_usage(path).free < size + 1024 * 1024:
        raise Rejected("Insufficient disk space")


def collisions(root, entries, tree, known=None):
    """Check all ancestors before leaves. Do not follow existing symlinks."""
    found = {}
    for path in sorted(entries):
        entry = entries[path]
        try:
            info = (root / path).lstat()
        except FileNotFoundError:
            continue
        if entry.kind == "dir" and stat.S_ISDIR(info.st_mode):
            key = info.st_dev, info.st_ino
            if known is not None and known.setdefault(path, key) != key:
                raise Rejected("Target directory replaced")
            continue
        if (entry.kind == "dir" or not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode))
                or tree and (info.st_nlink > 1 or stat.S_ISLNK(info.st_mode) != (entry.kind == "link"))):
            raise Rejected("Unsafe target type or link conflict")
        found[path] = (info.st_dev, info.st_ino, info.st_ctime_ns)
    return found


def make_root(root, guard, result):
    """Create missing unmounted components relative to the pinned ancestor."""
    created = not root.exists()
    if created:
        base = max((p for p in guard.pins if root.is_relative_to(p)), key=lambda p: len(p.parts))
        fd = open_directory(base)
        try:
            guard.check()
            for part in root.relative_to(base).parts:
                os.mkdir(part, 0o700, dir_fd=fd)
                result.target_modified = True
                child = os.open(part, FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
        finally:
            os.close(fd)
    if root not in guard.pins:
        guard.pin(root)
    guard.check()
    return created


def metadata(path, member, result):
    if not member.issym():
        os.chmod(path, member.mode & 0o1777)
    os.utime(path, (member.mtime, member.mtime), follow_symlinks=not member.issym())
    try:
        if not (0 <= member.uid < 2**32-1 and 0 <= member.gid < 2**32-1):
            raise OverflowError
        os.chown(path, member.uid, member.gid, follow_symlinks=not member.issym())
    except (OSError, OverflowError) as exc:
        if isinstance(exc, OSError) and not isinstance(exc, PermissionError) and exc.errno not in (
                errno.EINVAL, errno.ENOTSUP, errno.ENOSYS):
            raise
        warning = f"Could not restore numeric ownership UID {member.uid} GID {member.gid}"
        if warning not in result.warnings:
            result.warnings.append(warning)


class Directories:
    """Retain identities, not open handles. Walk anew with O_NOFOLLOW for each use."""
    def __init__(self, root, guard, known):
        self.root = root
        self.expected = guard.pins[root]
        self.known = known

    @contextmanager
    def open(self, name):
        fd = open_directory(self.root)
        try:
            if identity(fd) != self.expected:
                raise Rejected("Target root replaced")
            relative_path = Path(".")
            for part in name.parts:
                child = os.open(part, FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
                relative_path /= part
                mount, dev, ino = identity(fd)
                if (mount != self.expected[0]
                        or self.known.setdefault(relative_path, (dev, ino)) != (dev, ino)):
                    raise Rejected("Nested or replaced target directory")
            yield fd, Path(f"/proc/self/fd/{fd}")
        finally:
            os.close(fd)


def staged_files(stage, entries, guard):
    """Bind the verified regular files to their observed identities before publication."""
    guard.pin(stage)
    dirs = Directories(stage, guard, {})
    observed = {}
    for name, entry in entries.items():
        if entry.kind == "file":
            with dirs.open(name.parent) as (fd, _):
                info = os.stat(name.name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != entry.size:
                    raise Rejected("Unexpected transferred file")
                observed[name] = info
    return dirs, observed


def copy_tree_file(staged, name, output):
    dirs, observed = staged
    with dirs.open(name.parent) as (fd, _):
        handle = os.open(name.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(handle, "rb") as src:
            info = os.fstat(handle)
            expected = observed[name]
            if not os.path.samestat(info, expected) or info.st_ctime_ns != expected.st_ctime_ns:
                raise Rejected("Staged file changed")
            with output.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            if output.stat().st_size != expected.st_size or os.fstat(handle).st_ctime_ns != info.st_ctime_ns:
                raise Rejected("Staged file changed during copy")
            os.utime(output, ns=(info.st_atime_ns, info.st_mtime_ns))


def publish_leaf(output, target, confirmed, aliases=None):
    if confirmed is None:
        # Reserve a new name exclusively even on filesystems without hard links.
        handle = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            info = os.fstat(handle)
            confirmed = info.st_dev, info.st_ino, info.st_ctime_ns
        finally:
            os.close(handle)
    fd = os.open(target, os.O_PATH | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        expected = aliases.get(confirmed, confirmed) if aliases else confirmed
        if (info.st_dev, info.st_ino, info.st_ctime_ns) != expected:
            raise Rejected("Overwrite target changed")
        os.replace(output, target)
        if info.st_nlink > 1 and aliases is not None:
            # Removing this name also changes ctime on the other confirmed names.
            after = os.fstat(fd)
            aliases[confirmed] = after.st_dev, after.st_ino, after.st_ctime_ns
    finally:
        os.close(fd)


def extract(archive, entries, root, guard, result, confirmed, new_root, known, staged=None):
    """Merge a validated TGZ or tree through short-lived pinned parent handles."""
    dirs = Directories(root, guard, known)
    created = [Path(".")] if new_root else []
    result.files = result.bytes = 0
    for name in sorted(entries):
        if entries[name].kind != "dir" or name == Path("."):
            continue
        with dirs.open(name.parent) as (_, parent):
            if name not in known:
                (parent / name.name).mkdir(mode=0o700)
                result.target_modified = True
                created.append(name)
        with dirs.open(name):
            pass
    guard.check()
    originals = {}
    aliases = {}
    for name, entry in sorted(entries.items(), key=lambda item: item[1].kind != "file"):
        if entry.kind == "dir":
            continue
        with dirs.open(name.parent) as (_, parent):
            target = parent / name.name
            # Keep replacements and rclone's in-progress file private on the target filesystem.
            staging = (tempfile.TemporaryDirectory(dir=parent, prefix=".restore-")
                       if name in confirmed or (staged and entry.kind == "file") else nullcontext())
            with staging as work:
                if work:
                    result.target_modified = True
                output = Path(work) / "data" if work else target
                if entry.kind == "file":
                    if staged:
                        copy_tree_file(staged, name, output)
                    else:
                        with archive.extractfile(entry.member) as src:
                            handle = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                            result.target_modified = True
                            with os.fdopen(handle, "wb") as dst:
                                shutil.copyfileobj(src, dst)
                                dst.flush()
                                metadata(handle, entry.member, result)
                    result.bytes += entry.size
                elif entry.kind == "link":
                    links(entries, root, name)
                    output.symlink_to(entry.link)
                    result.target_modified = True
                else:
                    ref = Path(entry.link)
                    with dirs.open(ref.parent) as (_, origin):
                        source = origin / ref.name
                        if not os.path.samestat(source.lstat(), originals[ref]):
                            raise Rejected("Hard link source changed")
                        os.link(source, output, follow_symlinks=False)
                        result.target_modified = True
                if entry.member and entry.kind == "link":
                    metadata(output, entry.member, result)
                if work:
                    publish_leaf(output, target, confirmed.get(name), aliases)
                if entry.kind == "file":
                    originals[name] = target.lstat()
                result.files += 1
    links(entries, root)
    for name in reversed(created):
        if entries[name].member:
            with dirs.open(name) as (_, directory):
                metadata(directory, entries[name].member, result)
    guard.check()
