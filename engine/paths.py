import os
from pathlib import Path


def parse_path(value, remote=False):
    if (not value or value != value.strip() or not value.isprintable()
            or ":" in value or "\\" in value or "//" in value
            or any(part in (".", "..") for part in value.split("/"))):
        raise ValueError
    path = Path(value)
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


def check_access(path, mount, *, destination=False):
    """Check existing directories without creating missing destination paths."""
    if mount:
        if (mount.resolve(strict=True) != mount or not mount.is_mount()
                or not mount.is_dir() or not os.access(mount, os.R_OK | os.X_OK)):
            raise OSError("Required mount unavailable")
    # Reject redirected components and dangling links, including missing targets.
    current = Path("/")
    for part in path.parts[1:]:
        child = current / part
        try:
            child.lstat()
        except FileNotFoundError:
            if destination:
                break
            raise
        if child.is_symlink() or not child.is_dir():
            raise OSError("Unsafe directory")
        current = child
    if mount and not current.is_relative_to(mount):
        raise OSError("Outside required mount")
    flags = os.R_OK | os.X_OK | (os.W_OK if destination else 0)
    if not os.access(current, flags):
        raise OSError("Directory inaccessible")


def preflight(job, destination):
    check_access(job.source, job.required_mount)
    if destination.dest == "local":
        check_access(destination.path, destination.required_mount, destination=True)
