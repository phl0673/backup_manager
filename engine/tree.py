"""One current success marker per tree. Data paths remain unchanged."""
import copy
import hashlib
import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone

from . import snapshot
from .storage import Guard

PREFIX = ".backup-manager-tree-"
MARKER = "current.json"


def directory(path):
    return path.with_name(PREFIX + hashlib.sha256(os.fsencode(path.name)).hexdigest())


@contextmanager
def sidecar(data, write=False):
    """Reuse the data resolver and keys, pinning the sibling independently."""
    dest = data.destination
    folder = directory(dest.path)
    remote = copy.copy(data)
    with Guard(data.guard) as guard:
        remote.guard = guard
        if dest.dest == "local":
            if write and dest.required_mount:
                # The data parent is already pinned on the validated mount.
                guard.check()
                try:
                    os.mkdir(folder.name, mode=0o700, dir_fd=data.storage.parent_fd)
                except FileExistsError:
                    pass
            base = guard.bind(folder, dest.required_mount, destination=write)
        else:
            base = "gdrive:" + str(folder)
        if dest.crypt:
            remote.env = dict(data.env, RCLONE_CONFIG_BMCRYPT_REMOTE=base)
        else:
            remote.root = base
        if write:
            remote.run("mkdir", remote.root)
            if dest.dest == "local" and folder not in guard.pins:
                guard.pin(folder)
        yield remote


def invalidate(remote):
    names = snapshot.listing(remote, missing=False, links=True)
    if names:
        if set(names) != {MARKER} or names[MARKER] is None:
            raise ValueError("Conflicting tree metadata")
        remote.run("deletefile", remote.file(MARKER))
        if snapshot.listing(remote, missing=False, links=True):
            raise ValueError("Tree marker still present")


def totals(remote):
    rows = json.loads(remote.run("lsjson", remote.root, "-R", "--links"),
                      object_pairs_hook=snapshot.unique_object)
    seen = set()
    count = size = 0
    if not isinstance(rows, list):
        raise ValueError("Invalid tree listing")
    for item in rows:
        path = item["Path"]
        if (not path or path in seen or type(item["IsDir"]) is not bool
                or type(item["Size"]) is not int):
            raise ValueError("Ambiguous tree listing")
        seen.add(path)
        if not item["IsDir"]:
            if item["Size"] < 0:
                raise ValueError("Unknown file size")
            count += 1
            size += item["Size"]
    return count, size


def validate(data, job, counts):
    if not isinstance(data, dict) or any(type(data.get(k)) is not int
                                        for k in ("version", "files", "bytes")):
        raise ValueError("Invalid tree manifest")
    stamp = data.get("timestamp")
    if not isinstance(stamp, str) or len(stamp) != 22:
        raise ValueError("Invalid tree timestamp")
    time = datetime.strptime(stamp, snapshot.STAMP).replace(tzinfo=timezone.utc)
    if (time > datetime.now(timezone.utc) or time.strftime(snapshot.STAMP) != stamp
            or data != dict(version=1, job=job.name, timestamp=stamp, format="tree",
                            files=counts[0], bytes=counts[1])):
        raise ValueError("Inconsistent tree manifest")
    return data


def read_marker(meta, job, counts):
    names = snapshot.listing(meta, missing=False, links=True)
    if set(names) != {MARKER} or not 0 < (names[MARKER] or 0) <= 65536:
        raise ValueError("Missing or invalid tree marker")
    raw = meta.run("cat", meta.file(MARKER), "--count", "65537")
    if len(raw) != names[MARKER]:
        raise ValueError("Truncated tree marker")
    return validate(json.loads(raw.decode(), object_pairs_hook=snapshot.unique_object), job, counts)


def read(remote, job):
    with sidecar(remote) as meta:
        return read_marker(meta, job, totals(remote))


def publish(remote, meta, job, stage):
    counts = totals(remote)
    data = dict(version=1, job=job.name, format="tree", files=counts[0], bytes=counts[1],
                timestamp=datetime.now(timezone.utc).strftime(snapshot.STAMP))
    path = stage / MARKER
    path.write_text(json.dumps(data))
    try:
        meta.run("copyto", str(path), meta.file(MARKER), "--immutable")
        if read_marker(meta, job, counts) != data:
            raise ValueError("Tree marker read-back mismatch")
    except BaseException:
        invalidate(meta)
        raise
