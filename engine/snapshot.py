import gzip
import hashlib
import json
import os
import stat
import re
import shutil
import tarfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .commands import Rclone, RemoteError, filters

STAMP = "%Y%m%dT%H%M%S%fZ"


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def validate(path):
    with gzip.open(path) as stream:
        while stream.read(1024 * 1024):
            pass
    with tarfile.open(path, "r:gz") as archive:
        if not archive.next() or archive.getmembers()[0].name != ".":
            raise ValueError("Invalid archive")


def create(job, guard, source, stage):
    entries = json.loads(Rclone(guard).run("lsjson", source, "-R", "--links", *filters(job)))
    members = [(".", Path(source))]
    size = 1024 * 1024
    for entry in entries:
        name = entry["Path"]
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError("Invalid member")
        path = Path(source) / name
        if name.endswith(".rclonelink") and not entry["IsDir"]:
            name = name.removesuffix(".rclonelink")
            path = Path(source) / name
            if not path.is_symlink():
                raise ValueError("Reserved link suffix")
        mode = path.lstat().st_mode
        if not (stat.S_ISLNK(mode) or stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise ValueError("Unsupported member")
        size += max(0, entry["Size"]) + 4096 + len(os.fsencode(name))
        members.append((name, path))
    if shutil.disk_usage(stage).free < size + size // 100:
        raise OSError("Insufficient space")
    stamp = datetime.now(timezone.utc).strftime(STAMP)
    path = stage / f"{job.name}-{stamp}-{uuid.uuid4().hex}.tgz"
    guard.check()
    with tarfile.open(path, "x:gz", dereference=False) as archive:
        for name, member in members:
            archive.add(member, arcname=name, recursive=False)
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


def candidates(job, names):
    pattern = re.compile(re.escape(job.name) + PAIR)
    for stem in sorted({name.rsplit(".", 1)[0] for name in names if pattern.fullmatch(name)}):
        stamp = pattern.fullmatch(stem + ".tgz")[1]
        try:
            created = datetime.strptime(stamp, STAMP).replace(tzinfo=timezone.utc)
        except ValueError:
            yield stem, stamp, None
        else:
            yield stem, stamp, (datetime.now(timezone.utc) - created).days


def unique_object(fields):
    data = dict(fields)
    if len(fields) != len(data):
        raise ValueError("Duplicate manifest field")
    return data


def manifest(job, remote, names, archive, marker, stamp, *, strict=False):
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
    names = listing(remote, missing=False)
    expected = before | {path.name: path.stat().st_size for path in pair}
    if names != expected:
        raise ValueError("Incomplete or changed listing")
    expired = []
    for name in before:
        if (name.startswith(job.name + "-") and name.endswith((".tgz", ".json"))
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
    for archive, marker in expired:
        for name in (marker, archive):
            remote.run("deletefile", remote.file(name))
        result.purged += 1
    result.retention = "SUCCESS"


def publish(job, remote, result, pair):
    archive, marker = pair
    names = listing(remote)
    if archive.name in names or marker.name in names:
        raise FileExistsError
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
