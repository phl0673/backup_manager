import hashlib
import json
import os
import re
import shutil
import stat
import tarfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import recovery
from .commands import Rclone, RemoteError, filters, unique_object

STAMP = "%Y%m%dT%H%M%S%fZ"


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def validate(path):
    with tarfile.open(path, "r:gz") as archive:
        try:
            recovery.inspect_archive(archive, path)
        except recovery.Rejected as exc:
            raise ValueError("Invalid archive") from exc


def add_member(archive, dirs, name, kind, size):
    with dirs.open(name.parent) as (fd, parent):
        leaf = name.name or "."
        if kind == "file":
            def opener(path, flags):
                return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)

            if not stat.S_ISREG(os.stat(leaf, dir_fd=fd, follow_symlinks=False).st_mode):
                raise ValueError("Unsafe source type")
            with open(leaf, "rb", opener=opener) as stream:
                info = archive.gettarinfo(fileobj=stream, arcname=str(name))
                if not info or not (info.isreg() or info.islnk()) or os.fstat(stream.fileno()).st_size != size:
                    raise ValueError("Source file changed")
                archive.addfile(info, stream if info.isreg() else None)
        else:
            info = archive.gettarinfo(f"{parent}/{leaf}", arcname=str(name))
            if not info or not (info.isdir() if kind == "dir" else info.issym()):
                raise ValueError("Source type changed")
            archive.addfile(info)


def create(job, guard, source, stage):
    entries = recovery.tree_entries(Rclone(guard), None, True, source, filters(job))
    entries.setdefault(Path("."), recovery.Entry("dir"))
    size = 1024 * 1024 + sum(e.size + 4096 + len(os.fsencode(name))
                             for name, e in entries.items())
    if shutil.disk_usage(stage).free < size + size // 100:
        raise OSError("Insufficient space")
    stamp = datetime.now(timezone.utc).strftime(STAMP)
    path = stage / f"{job.name}-{stamp}-{uuid.uuid4().hex}.tgz"
    guard.check()
    with tarfile.open(path, "x:gz", dereference=False) as archive:
        dirs = recovery.Directories(job.source, guard, {})
        for name in sorted(entries):
            member = entries[name]
            add_member(archive, dirs, name, member.kind, member.size)
    guard.check()
    validate(path)
    manifest = path.with_suffix(".json")
    manifest.write_text(json.dumps(dict(version=1, job=job.name, timestamp=stamp,
                                        format="tgz", size=path.stat().st_size,
                                        sha256=digest(path))))
    return path, manifest


def checksum(remote, name):
    output = remote.run("hashsum", "SHA-256", remote.file(name), "--download")
    value, _, filename = output.decode().rstrip("\n").partition("  ")
    if filename != name or not re.fullmatch("[a-f0-9]{64}", value):
        raise ValueError("Invalid checksum response")
    return value


def listing(remote, *, missing=True, links=False):
    options = ["--links"] if links else []
    raw = remote.run("lsjson", remote.root, *options, missing=missing)
    items = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(items, list):
        raise ValueError("Invalid listing")
    names = {}
    for item in items:
        if not isinstance(item, dict) or type(item.get("IsDir")) is not bool:
            raise ValueError("Incomplete listing metadata")
        name, size = item.get("Name"), item.get("Size")
        if (not isinstance(name, str) or not name or "/" in name or name in names
                or type(size) is not int or item.get("Path", name) != name):
            raise ValueError("Ambiguous listing")
        names[name] = None if item.get("IsDir") else size
    return names


PAIR = r"-([0-9]{8}T[0-9]{12}Z)-[a-f0-9]{32}\.(tgz|json)"


def check_namespace(job, names):
    allowed = re.compile(re.escape(job.name) + PAIR.replace("tgz|json", r"tgz|json|corrupt\.json"))
    if any(size is None or not allowed.fullmatch(name) for name, size in names.items()):
        raise ValueError("Foreign or ambiguous snapshot namespace")


def flagged(stem, names):
    return stem + ".corrupt.json" in names


def mark(remote, stage, stem, reason):
    """Never overwrite or remove a flag, even if its contents cannot be parsed."""
    name = stem + ".corrupt.json"
    marker = stage / name
    raw = json.dumps(dict(id=stem, detected=datetime.now(timezone.utc).strftime(STAMP),
                          reason=reason)).encode()
    marker.write_bytes(raw)
    remote.run("copyto", str(marker), remote.file(name), "--immutable")
    if (listing(remote, missing=False, links=True).get(name) != len(raw)
            or remote.run("cat", remote.file(name), "--count", "65537") != raw):
        raise ValueError("Unverified corruption marker")


def candidates(job, names):
    pattern = re.compile(re.escape(job.name) + PAIR)
    normalized = (name.removesuffix(".corrupt.json") + ".json" if name.endswith(".corrupt.json")
                  else name for name in names)
    for stem in sorted({name.rsplit(".", 1)[0] for name in normalized if pattern.fullmatch(name)}):
        stamp = pattern.fullmatch(stem + ".tgz")[1]
        try:
            created = datetime.strptime(stamp, STAMP).replace(tzinfo=timezone.utc)
        except ValueError:
            yield stem, stamp, None
        else:
            yield stem, stamp, (datetime.now(timezone.utc) - created).days


def manifest(job, remote, names, archive, marker, stamp, *, strict=False):
    if flagged(archive.removesuffix(".tgz"), names):
        missing = "missing archive, " if archive not in names else "missing manifest, " if marker not in names else ""
        return missing + "corruption marker present (checksum or archive safety rejection)"
    if archive not in names:
        return "missing archive"
    if marker not in names:
        return "missing manifest"
    if not names[archive] or names[archive] < 0 or not 0 < (names[marker] or 0) <= 65536:
        return "invalid object size or type"
    try:
        raw = remote.run("cat", remote.file(marker), "--count", "65537")
    except RemoteError:
        if strict:
            raise
        return "unreadable manifest"
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        return "invalid or unreadable manifest"
    if (len(raw) != names[marker] or not isinstance(data, dict)
            or type(data.get("version")) is not int or type(data.get("size")) is not int
            or not isinstance(data.get("sha256"), str)
            or not re.fullmatch("[a-f0-9]{64}", data["sha256"])
            or data != dict(version=1, job=job.name, timestamp=stamp, format="tgz",
                            size=data["size"], sha256=data["sha256"])):
        return "invalid manifest or ownership"
    if names[archive] != data["size"]:
        return "archive size mismatch"
    return data


def retain(job, remote, result, pair, before):
    if not (job.verify and job.retention_days and result.verification == "SUCCESS"):
        raise ValueError("Retention unavailable")
    result.retention = "FAILED"
    result.error = "Snapshot retention failed"
    result.purged = 0
    names = listing(remote, missing=False, links=True)
    expected = before | {path.name: path.stat().st_size for path in pair}
    if names != expected:
        raise ValueError("Incomplete or changed listing")
    expired = []
    for name in before:
        if (name.startswith(job.name + "-") and name.endswith((".tgz", ".json"))
                and not name.endswith(".corrupt.json")
                and not re.fullmatch(re.escape(job.name) + PAIR, name)):
            # An untrusted name can contain secrets. Never echo it.
            result.warnings.append("Preserved unrecognized snapshot filename")
    for stem, stamp, days in candidates(job, before):
        archive, marker = stem + ".tgz", stem + ".json"
        reason = ("invalid timestamp" if days is None or days < 0 else
                  manifest(job, remote, names, archive, marker, stamp))
        if isinstance(reason, str):
            result.warnings.append(f"Preserved {stem} ({reason})")
        elif days >= job.retention_days:
            expired.append((archive, marker))
    if expired and (listing(remote, missing=False, links=True) != expected or
                    remote.run("cat", remote.file(pair[1].name), "--count", "65537") != pair[1].read_bytes()):
        raise ValueError("Publication changed during retention scan")
    for archive, marker in expired:
        for name in (marker, archive):
            remote.run("deletefile", remote.file(name))
        result.purged += 1
    result.retention = "SUCCESS"


def publish(job, remote, result, pair):
    archive, marker = pair
    names = listing(remote, links=True)
    if archive.name in names or marker.name in names:
        raise FileExistsError
    check_namespace(job, names)
    remote.run("copy", str(archive), remote.root, "--immutable", stats=result)
    if job.verify:
        result.verification = "FAILED"
        if checksum(remote, archive.name) != json.loads(marker.read_text())["sha256"]:
            raise ValueError("Checksum mismatch")
    remote.run("copy", str(marker), remote.root, "--immutable")
    if remote.run("cat", remote.file(marker.name), "--count", "65537") != marker.read_bytes():
        result.verification = "FAILED"
        raise ValueError("Manifest mismatch")
    if job.verify:
        result.verification = "SUCCESS"
    if job.verify and job.retention_days:
        retain(job, remote, result, pair, names)
    else:
        result.retention = "DISABLED" if not job.retention_days else "UNVERIFIED"
