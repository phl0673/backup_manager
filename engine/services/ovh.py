"""Local, read-only OVH EU DNS snapshots."""
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import urllib.request

from .. import credentials, dependencies, storage
from ..backup import recorded
from ..paths import check_access
from ..runtime import Outcome, Report


class BackupError(Exception):
    """Only fixed, non-sensitive diagnostic messages belong here."""


def zone_name(value):
    value = value.lower().removesuffix(".")
    labels = value.split(".")
    if (len(value) > 253 or len(labels) < 2 or not labels[-1].isalpha()
            or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", s)
                   for s in labels)):
        raise ValueError("expected an ASCII DNS zone name")
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Zone:
    def __init__(self, domain, credentials):
        self.domain = domain
        self.credentials = credentials

    def get(self, path):
        if not re.fullmatch(r"/(?:export|record(?:/[1-9][0-9]*)?)", path):
            raise BackupError("Invalid OVH read path")
        url = "https://eu.api.ovh.com/1.0/domain/zone/" + self.domain + path
        stamp = str(int(time.time()))
        key = self.credentials["OVH_CONSUMER_KEY"]
        signed = "+".join((self.credentials["OVH_APPLICATION_SECRET"], key,
                           "GET", url, "", stamp))
        headers = {"X-Ovh-Application": self.credentials["OVH_APPLICATION_KEY"],
                   "X-Ovh-Consumer": key, "X-Ovh-Timestamp": stamp,
                   "X-Ovh-Signature": "$1$" + hashlib.sha1(signed.encode()).hexdigest(),
                   "Content-Type": "application/json"}
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.build_opener(NoRedirect).open(req, timeout=15) as result:
                return json.loads(result.read() or "null")
        except Exception:
            raise BackupError("OVH read failed. Check access, network and system time") from None


def read_keys():
    env = credentials.service_environment()
    keys = {}
    for field in ("application_key", "application_secret", "consumer_key"):
        ref = f"op://cli-access-only/OVH-DNS-BACKUP-API/{field}"
        value = credentials.capture(["op", "read", "--no-newline", ref], env)
        name = "OVH_" + field.upper()
        if not re.fullmatch(r"[!-~]+", value) or value == os.environ.get(name):
            raise BackupError("Invalid dedicated OVH access fields")
        keys[name] = value
    return keys


def check_native(native):
    if (not isinstance(native, str) or not re.search(r"(?im)^[^;\n]*\bSOA\s+", native)
            or "\0" in native):
        raise BackupError("Invalid OVH zone export")


def check_record(row, ident, domain):
    if (not isinstance(row, dict) or type(row.get("id")) is not int
            or row["id"] != ident or row.get("zone") != domain
            or not isinstance(row.get("fieldType"), str) or not row["fieldType"]
            or not isinstance(row.get("target"), str)
            or "subDomain" not in row or "ttl" not in row
            or (row["subDomain"] is not None and not isinstance(row["subDomain"], str))
            or (row["ttl"] is not None and
                (type(row["ttl"]) is not int or row["ttl"] < 0))):
        raise BackupError("Incomplete or inconsistent OVH record")


def collect(domain, keys):
    get = Zone(domain, keys).get

    def ids():
        items = get("/record")
        if (not isinstance(items, list) or not items
                or any(type(i) is not int or i <= 0 for i in items)
                or len(set(items)) != len(items)):
            raise BackupError("Invalid or empty OVH record inventory")
        return sorted(items)

    native = get("/export")
    check_native(native)
    inventory = ids()
    records = []
    for ident in inventory:
        row = get(f"/record/{ident}")
        check_record(row, ident, domain)
        records.append(row)
    if ids() != inventory or get("/export") != native:
        raise BackupError("Zone changed during collection. Retry later")
    return native, records


def private_dir(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise BackupError("Expected a private owner-only directory (0700)")


def encode_json(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True,
                       allow_nan=False, indent=2) + "\n").encode()


STAMP = "%Y%m%dT%H%M%S%fZ"
NAMES = ("zone.txt", "records.json", "metadata.json", "SHA256SUMS")


def publication_time():
    return datetime.now(timezone.utc)


def artifacts(domain, now, native, records):
    files = {
        "zone.txt": native.encode(),
        "records.json": encode_json(records),
        "metadata.json": encode_json({
            "zone": domain, "timestamp_utc": now.isoformat().replace("+00:00", "Z"),
            "record_count": len(records), "provider": "OVH EU",
        }),
    }
    files["SHA256SUMS"] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n"
        for name, data in files.items()).encode()
    return files


def read_artifacts(fd):
    info = os.fstat(fd)
    if (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700
            or set(os.listdir(fd)) != set(NAMES)):
        raise ValueError
    files = {}
    for name in NAMES:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(handle, "rb") as stream:
            if (not os.path.samestat(info, os.fstat(handle))
                    or storage.mount_id(handle) != storage.mount_id(fd)):
                raise OSError("Snapshot changed")
            files[name] = stream.read()
    return files


def verify_existing(files, domain, when):
    native = files["zone.txt"].decode()
    check_native(native)
    records = json.loads(files["records.json"])
    if not isinstance(records, list) or not records:
        raise ValueError
    previous = 0
    for row in records:
        ident = row.get("id") if isinstance(row, dict) else None
        if type(ident) is not int or ident <= previous:
            raise ValueError
        check_record(row, ident, domain)
        previous = ident
    # Rebuild metadata and hashes independently from the directory stamp and zone.
    if artifacts(domain, when, native, records) != files:
        raise ValueError


def snapshot_fd(guard, path):
    fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=guard.pin(path))
    guard.callback(os.close, fd)
    return fd


def expire(parent, published, name, domain, now, days):
    # The verified new snapshot is the clock. It and any later snapshot cannot expire.
    when = datetime.strptime(name, STAMP).replace(tzinfo=timezone.utc)
    age = now - when
    if age.days < days or (age.days == days and not (age.seconds or age.microseconds)):
        return "within retention"
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        return "not a directory"
    with storage.Guard() as guard:
        fd = snapshot_fd(guard, published / name)
        if storage.mount_id(fd) != storage.mount_id(parent):
            return "mount boundary"
        verify_existing(read_artifacts(fd), domain, when)
        guard.check()
        if not os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=parent, follow_symlinks=False)):
            raise OSError("Snapshot replaced")
        for artifact in NAMES:
            os.unlink(artifact, dir_fd=fd)
        os.rmdir(name, dir_fd=parent)
    return None


def retain(target, settings, outcome, report):
    now = datetime.strptime(target.name, STAMP).replace(tzinfo=timezone.utc)
    with storage.Guard() as guard:
        parent = snapshot_fd(guard, target.parent)
        if storage.mount_id(parent) != storage.mount_id(guard.pin(settings.output)):
            raise OSError("Published mount changed")
        for name in sorted(os.listdir(parent)):
            if not re.fullmatch(r"[0-9]{8}T[0-9]{12}Z", name):
                fingerprint = hashlib.sha256(os.fsencode(name)).hexdigest()[:12]
                logging.info("OVH retention skipped unrecognized entry %s", fingerprint)
                continue
            try:
                reason = expire(parent, target.parent, name, settings.zone, now, settings.retention_days)
            except (ValueError, BackupError, RecursionError):
                reason = "invalid snapshot"
            except OSError:
                report.issue(f"OVH retention failed for {name}", error=True)
                continue
            if reason:
                logging.info("OVH retention skipped %s (%s)", name, reason)
            else:
                outcome.purged += 1
                logging.info("OVH retention deleted %s", name)


def backup(root, domain):
    check_access(root, None, destination=True)
    keys = read_keys()
    private_dir(root)
    published = root / "published"
    private_dir(published)
    native, records = collect(domain, keys)
    now = publication_time()
    stamp = now.strftime(STAMP)
    target = published / stamp
    files = artifacts(domain, now, native, records)
    sensitive = {token for secret in keys.values()
                 for token in (secret.encode(), encode_json(secret).strip()[1:-1])}
    if any(token in data for token in sensitive for data in files.values()):
        raise BackupError("Sensitive content detected. Refusing publication")
    with tempfile.TemporaryDirectory(dir=root, prefix=".staging-") as tmp:
        stage = Path(tmp)
        for name, data in files.items():
            with (stage / name).open("xb") as out:
                os.fchmod(out.fileno(), 0o600)
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
        for name, data in files.items():
            if (stage / name).read_bytes() != data:
                raise BackupError("Staged OVH artifact verification failed")
        if os.path.lexists(target):
            raise BackupError("Backup timestamp already exists")
        stage.rename(target)
    with storage.Guard() as guard:
        if read_artifacts(snapshot_fd(guard, target)) != files:
            raise BackupError("Published OVH artifact verification failed")
    return target


def run(config):
    dependencies.require(dependencies.probe("op", "read", "--help"), "--no-newline", tool="op")
    report = Report("ovh")

    def execute():
        outcome = Outcome("ovh", "FAILED")
        report.jobs.append(outcome)
        try:
            target = backup(config.ovh.output, config.ovh.zone)
        except BackupError as exc:
            outcome.error = str(exc)
        except Exception:
            # Never log subprocess diagnostics, provider payloads or local paths.
            outcome.error = "OVH backup failed. Check vault access and private storage"
        else:
            outcome.status = "SUCCESS"
            outcome.files = 4
            outcome.namespace = target.name
            outcome.verification = "Verified published files and SHA256SUMS"
            outcome.purged = 0
            outcome.retention = f"{config.ovh.retention_days} days"
            try:
                retain(target, config.ovh, outcome, report)
            except Exception:
                report.issue("OVH retention failed after publication", error=True)
            if report.errors:
                return "PARTIAL", "completed"
            return "SUCCESS", "completed"
        report.issue(outcome.error, error=True)
        return "FAILED", "aborted"

    return recorded(config, report, False, execute, clean_staging=False)
