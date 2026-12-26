"""One current success marker per tree. Data paths remain unchanged."""
import copy
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import layout, mounts, recovery, snapshot
from .commands import Rclone, filters, unique_object
from .storage import Guard, open_directory

PREFIX = ".backup-manager-tree-"
MARKER = "current.json"


def directory(path):
    return path.with_name(PREFIX + hashlib.sha256(os.fsencode(path.name)).hexdigest())


@contextmanager
def sidecar(data, write=False, inspect=False):
    """Reuse the data resolver and keys, pinning the sibling independently."""
    dest = data.destination
    folder = directory(dest.path)
    remote = copy.copy(data)
    with Guard(data.guard) as guard:
        remote.guard = guard
        if dest.dest == "local":
            base = guard.bind(folder, dest.required_mount, destination=write or inspect, managed=dest.base)
        else:
            base = "gdrive:" + str(folder)
        if dest.crypt:
            remote.env = dict(data.env, RCLONE_CONFIG_BMCRYPT_REMOTE=base)
        else:
            remote.root = base
        if dest.crypt:
            layout.visible(remote, missing=write or inspect)
        if write:
            remote.run("mkdir", remote.root)
            if dest.dest == "local" and folder not in guard.pins:
                guard.pin(folder)
        yield remote


def check_local(root, source=None):
    """Native local writes can truncate an existing inode through another name."""
    mounts.no_nested(root)
    pending = [Path(".")] if root.exists() else []
    while pending:
        relative = pending.pop()
        fd = open_directory(root / relative)
        try:
            with os.scandir(f"/proc/self/fd/{fd}") as entries:
                for item in entries:
                    path = relative / item.name
                    info = item.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(path)
                    elif stat.S_ISLNK(info.st_mode) and source is not None:
                        # --links may replace or delete links, but a regular input
                        # at the same name would be written through the link.
                        try:
                            incoming = (source / path).lstat()
                        except FileNotFoundError:
                            continue
                        if not stat.S_ISLNK(incoming.st_mode):
                            raise ValueError("Unsafe destination link conflict")
                    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ValueError("Unsafe local destination inode")
        finally:
            os.close(fd)


def preflight(remote, job):
    dest = remote.destination
    if dest.dest == "local":
        check_local(dest.path, None if dest.crypt else job.source)
        check_local(directory(dest.path))
    names = snapshot.listing(remote, links=True)
    if any(re.fullmatch(r".+" + snapshot.PAIR, name) for name in names):
        raise ValueError("Snapshot storage cannot be updated as a tree")


def validate_links(entries, result):
    recovery.validate(entries, dry=True)
    dangling = recovery.links(entries)
    if dangling:
        warning = f"Tree contains {dangling} dangling internal symbolic link(s)"
        if warning not in result.warnings:
            result.warnings.append(warning)


def plan(remote, job, source, local, result):
    incoming = recovery.tree_entries(Rclone(remote.guard), source, False, source, filters(job), defer=True)
    existing = recovery.tree_entries(remote, local, False, defer=True, missing=True)
    retained = existing.copy()
    if job.mode == "mirror":
        visible = recovery.tree_entries(remote, local, True, options=filters(job), missing=True) if job.exclude else existing
        for path in visible:
            retained.pop(path, None)
    for name in incoming.keys() & existing.keys():
        if incoming[name].kind != existing[name].kind:
            raise ValueError("Unsafe tree type conflict")
    validate_links(retained | incoming, result)
    with sidecar(remote, inspect=True) as meta:
        names = snapshot.listing(meta, links=True)
        if names or existing:
            read_marker(meta, job, None)


def invalidate(remote):
    names = snapshot.listing(remote, missing=False, links=True)
    if names:
        if set(names) != {MARKER} or names[MARKER] is None:
            raise ValueError("Conflicting tree metadata")
        remote.run("deletefile", remote.file(MARKER))
        if snapshot.listing(remote, missing=False, links=True):
            raise ValueError("Tree marker still present")


def entry_counts(entries):
    count = size = 0
    for entry in entries.values():
        if entry.kind != "dir":
            count += 1
            size += entry.size
    return count, size


def totals(remote):
    try:
        return entry_counts(recovery.tree_entries(remote, None, True))
    except recovery.Rejected as exc:
        raise ValueError("Invalid tree listing") from exc


def validate(data, job, counts):
    if not isinstance(data, dict) or any(type(data.get(k)) is not int
                                        for k in ("version", "files", "bytes")):
        raise ValueError("Invalid tree manifest")
    stamp = data.get("timestamp")
    if not isinstance(stamp, str) or len(stamp) != 22:
        raise ValueError("Invalid tree timestamp")
    time = datetime.strptime(stamp, snapshot.STAMP).replace(tzinfo=timezone.utc)
    if (min(data["files"], data["bytes"]) < 0 or time > datetime.now(timezone.utc) or time.strftime(snapshot.STAMP) != stamp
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
    data = json.loads(raw.decode(), object_pairs_hook=unique_object)
    if counts is None and isinstance(data, dict):
        counts = data.get("files"), data.get("bytes")
    return validate(data, job, counts)


def read(remote, job):
    with sidecar(remote) as meta:
        return read_marker(meta, job, totals(remote))


def publish(remote, meta, job, stage, result, local):
    layout.visible(remote)
    entries = recovery.tree_entries(remote, local, False)
    validate_links(entries, result)
    counts = entry_counts(entries)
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
