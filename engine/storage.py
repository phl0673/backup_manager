"""Hold directories open and compare live Linux mount and inode identities."""
import os
from contextlib import ExitStack
from pathlib import Path

from . import mounts
from .paths import check_access


def mount_id(fd):
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return int(line.split()[1])
    raise OSError("Mount ID unavailable")


def identity(fd):
    info = os.fstat(fd)
    return mount_id(fd), info.st_dev, info.st_ino


FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_PATH


def open_directory(path):
    fd = os.open("/", FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


class Guard(ExitStack):
    def __init__(self, parent=None):
        super().__init__()
        self.parent = parent
        self.fds = list(parent.fds) if parent else []
        self.pins = {}

    def pin(self, path):
        fd = open_directory(path)
        self.callback(os.close, fd)
        self.fds.append(fd)
        current = identity(fd)
        if self.pins.setdefault(path, current) != current:
            raise OSError("Pinned storage changed")
        return fd

    def bind(self, path, mount=None, destination=False, managed=None):
        self.managed = managed
        if managed and (managed == mount or not path.is_relative_to(managed) or path == managed):
            raise OSError("Invalid namespace")
        self.expected = check_access(path, mount, destination=destination, managed=managed)
        if mount and mount_id(self.pin(mount)) != self.expected[0]:
            raise OSError("Mount replaced")
        # --links interprets a bare /proc/self/fd/N as a symlink.
        base = path.parent
        while destination and (not mount or managed) and not base.exists():
            base = base.parent
        fd = self.parent_fd = self.pin(base)
        if mount and mount_id(fd) != self.expected[0]:
            raise OSError("Nested mount boundary")
        if (not destination or path.exists()) and mount_id(self.pin(path)) != mount_id(fd):
            raise OSError("Unpinned mount boundary")
        self.access = path, mount, destination
        self.check()
        return f"/proc/self/fd/{fd}/{path.relative_to(base)}"

    def check(self):
        if self.parent:
            self.parent.check()
        if hasattr(self, "access"):
            path, mount, destination = self.access
            if not mount:
                mounts.unmanaged(path)
            if check_access(path, mount, destination=destination, managed=self.managed) != self.expected:
                raise OSError("Mount identity changed")
        for directory, expected in self.pins.items():
            fd = open_directory(directory)
            try:
                if identity(fd) != expected:
                    raise OSError("Storage changed")
            finally:
                os.close(fd)
