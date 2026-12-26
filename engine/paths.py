import os
from pathlib import Path

from . import mounts


def parse_path(value, remote=False):
    if (not value or value != value.strip() or not value.isprintable()
            or ":" in value or "\\" in value or "//" in value
            or any(part in (".", "..") for part in value.split("/"))):
        raise ValueError
    path = Path(value)
    if any(part.startswith(".backup-manager-tree-") for part in path.parts):
        raise ValueError
    if remote:
        if value.startswith(("/", "~", "-")):
            raise ValueError
        return path
    if value.startswith("~/"):
        path = path.expanduser()
    if not path.is_absolute() or path == Path("/"):
        raise ValueError
    return path


def overlaps(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


def check_access(path, mount, *, destination=False, managed=None):
    """Check existing directories without creating missing destination paths."""
    if not path.is_absolute() or ".." in path.parts or path == Path("/"):
        raise OSError("Unsafe path")
    if mount and (path == mount or not path.is_relative_to(mount)):
        raise OSError("Outside required mount child")
    expected = mounts.live(mount, path) if mount else None
    # Reject redirected components and dangling links, including missing targets.
    current = Path("/")
    for part in path.parts[1:]:
        child = current / part
        try:
            child.lstat()
        except FileNotFoundError:
            if destination and (not mount or managed and current.is_relative_to(managed)):
                break
            raise
        if child.is_symlink() or not child.is_dir():
            raise OSError("Unsafe directory")
        current = child
    if mount:
        if current.stat().st_dev != expected[3] or not os.access(mount, os.R_OK | os.X_OK):
            raise OSError("Mount inaccessible or changed")
        with os.scandir(current) as entries:
            next(entries, None)
    flags = os.R_OK | os.X_OK | (os.W_OK if destination else 0)
    if not os.access(current, flags):
        raise OSError("Directory inaccessible")
    return expected


def preflight(job, destination):
    check_access(job.source, job.required_mount)
    if destination.dest == "local":
        check_access(destination.path, destination.required_mount, destination=True)
