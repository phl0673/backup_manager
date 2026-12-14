"""Restore orchestration. Keep diagnostics independent of provider and hook output."""
import gzip
import json
import sys
import tarfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from . import backup, dependencies, mounts, recovery, snapshot, tree as manifests
from .commands import Rclone, hooks
from .discovery import choose, discover
from .paths import overlaps, parse_path
from .recovery import Rejected
from .runtime import Exit, Outcome, Report, redact
from .storage import Guard


@dataclass
class RestoreOutcome(Outcome):
    target: str = ""
    backup_id: str | None = None
    backup_timestamp: str | None = None
    rejected_candidates: list[dict] = field(default_factory=list)
    fallback: bool = False
    confirmation: str = "NOT_REQUESTED"
    potential_overwrites: int | None = None
    overwrite_possible: bool = False
    target_modified: bool = False


def target_mount(config, job, target, config_path):
    home = Path.home()
    protected = [backup.ROOT, backup.LOCK, config_path.absolute(), config_path.resolve(),
                 home / ".venv", home / ".config/rclone", home / ".config/1password",
                 home / ".ssh", home / ".gnupg", home / ".aws", Path("/proc"), Path("/dev"), Path("/sys")]
    points = set()
    for item in config.jobs:
        if target != job.source and overlaps(item.source, target):
            raise Rejected("Alternate target overlaps a configured source")
        protected.extend(d.path for d in item.destinations if d.dest == "local")
        for location in (item, *item.destinations):
            if location.required_mount and target.is_relative_to(location.required_mount):
                points.add(location.required_mount)
    if any(overlaps(target, path) for path in protected):
        raise Rejected("Protected restore target")
    # An alternate target can live on a different declared disk.
    for line in mounts.FSTAB.read_text().splitlines():
        fields = line.partition("#")[0].split()
        if len(fields) >= 2:
            point = Path(mounts.decode(fields[1]))
            if point.is_absolute() and point != Path("/") and target.is_relative_to(point):
                points.add(point)
    point = max(points, key=lambda p: len(p.parts), default=None)
    if (point == target or (target == job.source and job.required_mount and point != job.required_mount)
            or not point and any(target.is_relative_to(p) for p in ("/mnt", "/media", "/run/media"))):
        raise Rejected("Missing or unsafe required mount")
    return point


class RestoreGuard(Guard):
    def check(self):
        super().check()
        if hasattr(self, "access"):
            root, mount, _ = self.access
            if not mount:
                for row in mounts.MOUNTINFO.read_text().splitlines():
                    fields = row.split()
                    point = Path(mounts.decode(fields[4]))
                    if (point != Path("/") and root.is_relative_to(point)
                            and (fields[-3] == "cifs" or fields[-2].startswith("/dev/"))):
                        raise Rejected("Undeclared disk or share in restore path")
                    if point.is_relative_to(root):
                        raise Rejected("Mount root or nested mount in restore path")


def open_backup(guard, dest):
    local = guard.bind(dest.path, dest.required_mount) if dest.dest == "local" else None
    return Rclone(guard, dest, local), None if dest.crypt else local


def listing(job):
    failed = False
    for dest in job.destinations:
        data = dict(job=job.name, destination=dest.name, verification="METADATA_ONLY")
        try:
            with RestoreGuard() as guard:
                remote, _ = open_backup(guard, dest)
                records, warnings, tree = discover(job, remote)
                data.update(snapshots=[dict(id=redact(r["id"]), timestamp=r["timestamp"], size=r["size"],
                                            format=r["format"]) for r in records],
                            current_tree=bool(tree), tree_manifest=tree, warnings=[redact(w) for w in warnings])
        except Exception:
            failed = True
            data["error"] = "Cannot inspect backup storage"
        print(json.dumps({key: redact(value) if isinstance(value, str) else value
                          for key, value in data.items()}))
    return Exit.FAILED if failed else Exit.OK


def confirm(job, result, conflicts):
    if not conflicts:
        result.confirmation = "NOT_REQUIRED"
        return
    result.confirmation = "REJECTED"
    details = f"Restore {job.name} from {result.name} ({result.backup_id}) to {result.target}"
    if redact(details) != details:
        raise Rejected("Cannot safely display restore details for confirmation")
    print(details, file=sys.stderr)
    print(f"Will replace up to {len(conflicts)} existing entries. Changes cannot be undone.",
          file=sys.stderr)
    if not sys.stdin.isatty():
        raise Rejected("Interactive confirmation required for overwrite")
    print("Type YES to continue", file=sys.stderr, flush=True)
    if sys.stdin.readline().removesuffix("\n") != "YES":
        raise Rejected("Overwrite cancelled")
    result.confirmation = "YES"


def warn(report, message):
    report.issue(message)
    print("WARNING", redact(message), file=sys.stderr, flush=True)


def retrieve(records, remote, stage, result, report):
    result.verification = "FAILED"
    for index, record in enumerate(records):
        if index + 1 < len(records) and records[index + 1]["timestamp"] == record["timestamp"]:
            raise Rejected("Ambiguous snapshot timestamp")
        recovery.space(stage, record["size"])
        path = stage / "selected.tgz"
        remote.run("copyto", remote.file(record["id"] + ".tgz"), str(path))
        try:
            if (not path.is_file() or path.is_symlink() or path.stat().st_size != record["size"]
                    or snapshot.digest(path) != record["sha256"]):
                raise Rejected("Snapshot checksum mismatch")
            with tarfile.open(path, "r:gz") as archive:
                entries = recovery.inspect_archive(archive, path)
        except (Rejected, tarfile.TarError, EOFError, zlib.error, ValueError, gzip.BadGzipFile) as exc:
            reason = str(exc) if isinstance(exc, Rejected) else "Invalid compressed archive"
            result.rejected_candidates.append(dict(id=record["id"], timestamp=record["timestamp"], reason=reason))
            warn(report, f"Rejected snapshot {record['id']} ({reason})")
            report.issue(f"Invalid or unsafe snapshot {record['id']}", error=True)
            path.unlink()
            continue
        result.backup_id = record["id"]
        result.backup_timestamp = record["timestamp"]
        result.verification = "SHA256_AND_ARCHIVE_VERIFIED"
        return path, entries, record["sha256"]
    raise Rejected("No snapshot passed full verification")


def perform(job, result, outcome, report, args, remote, local, guard, target, bound):
    latest = args.date is None and args.identifier is None
    records, warnings, tree = discover(job, remote, result.rejected_candidates, inspect_tree=latest)
    for warning in warnings:
        warn(report, warning)
    records = choose(job, records, warnings, tree, args.date, args.identifier, result.rejected_candidates)
    marker = tree
    tree = not records
    if tree:
        result.backup_id = "current-tree"
        result.backup_timestamp = marker["timestamp"]
    elif args.dry_run:
        result.backup_id = records[0]["id"]
        result.backup_timestamp = records[0]["timestamp"]
    result.verification = "METADATA_ONLY"
    result.plan = ("Read and decrypt tree, copy with links, verify with rclone check --download"
                   if tree else "Retrieve and decrypt TGZ, verify SHA-256 and archive safety, merge entries")
    if args.dry_run:
        for stage in ("pre_restore", "post_restore"):
            for i in range(len(job.hooks[stage])):
                outcome.hooks[f"{stage}.{i+1}"] = "PLANNED"
        report.issue("Metadata only. No content verification or hooks. Hook-generated data unavailable")
        if tree:
            entries = recovery.tree_entries(remote, local, True)
            result.potential_overwrites = len(recovery.collisions(target, entries, True))
            result.overwrite_possible = bool(result.potential_overwrites)
            report.issue("Tree comparison cannot establish historical source integrity")
        else:
            result.overwrite_possible = target.exists() and any(target.iterdir())
            result.plan += ". Exact conflicts require downloading and inspecting the archive"
        guard.check()
        return
    if tree:
        report.issue("Tree comparison cannot establish historical source integrity")
        result.verification = "FAILED"
        entries = recovery.tree_entries(remote, local, False)
        remote.run("cat", remote.root, "--links", "--discard")
        result.verification = "READABLE"
    else:
        stage = guard.enter_context(backup.staging())
        archive, entries, digest = retrieve(records, remote, stage, result, report)
        result.fallback = latest and any(
            r["timestamp"] >= result.backup_timestamp for r in result.rejected_candidates)
        if result.fallback:
            warn(report, f"Falling back to verified snapshot {result.backup_id}")
        print(redact(f"Selected snapshot {result.backup_id} at {result.backup_timestamp}"),
              file=sys.stderr, flush=True)
    size = sum(e.size + 4096 for e in entries.values())
    recovery.space(target, size)
    guard.check()
    known = {}
    conflicts = recovery.collisions(target, entries, tree, known)
    dangling = recovery.links(entries, target)
    if dangling:
        warn(report, f"Restoring {dangling} dangling internal symbolic link(s)")
    result.potential_overwrites = len(conflicts)
    result.overwrite_possible = bool(conflicts)
    confirm(job, result, conflicts)

    def recheck():
        guard.check()
        if recovery.collisions(target, entries, tree, known).items() - conflicts.items():
            raise Rejected("New or changed overwrite conflict after inspection")
        if recovery.links(entries, target) != dangling:
            raise Rejected("Symbolic link resolution changed")

    recheck()
    try:
        if not hooks(job, "pre_restore", outcome):
            raise Rejected("Restore preparation failed")
        recheck()
        recovery.space(target, size)
        if tree and (manifests.read(remote, job) != marker
                     or recovery.tree_entries(remote, local, False) != entries):
            raise Rejected("Tree changed during restore preparation")
        if not tree and (archive.is_symlink() or snapshot.digest(archive) != digest):
            result.verification = "FAILED"
            raise Rejected("Staged archive changed before extraction")
        recheck()
        result.target_modified = not tree or bool(marker["files"]) or not target.exists()
        new_root = recovery.make_root(target, guard)
        if tree:
            result.verification = "FAILED"
            if marker["files"]:
                recovery.extract(None, entries, target, guard, result, conflicts, new_root, known, remote)
            else:
                result.files = result.bytes = 0
            remote.run("check", remote.root, bound, "--links", "--download", "--one-way")
            if manifests.read(remote, job) != marker:
                raise Rejected("Tree changed during restore")
            result.verification = "SUCCESS"
        else:
            with tarfile.open(archive, "r:gz") as source:
                recovery.extract(source, entries, target, guard, result, conflicts, new_root, known)
        guard.check()
    finally:
        if not hooks(job, "post_restore", outcome):
            outcome.error = "Restore cleanup hook failed"
            report.issue(outcome.error, error=True)


def execute(job, dest, target, mount, args, report):
    outcome = report.jobs[0]
    result = outcome.destinations[0]
    outcome.status = result.status = "FAILED"
    try:
        with RestoreGuard() as source:
            remote, local = open_backup(source, dest)
            guard = source.enter_context(RestoreGuard(source))
            bound = guard.bind(target, mount, destination=True)
            remote.guard = guard
            perform(job, result, outcome, report, args, remote, local, guard, target, bound)
        if not outcome.error:
            result.status = outcome.status = "SUCCESS"
    except KeyboardInterrupt:
        result.error = "Restore interrupted"
        raise
    except Exception as exc:
        result.error = str(exc) if isinstance(exc, Rejected) else "Restore storage, transfer or integrity failure"
        report.issue(result.error, error=True)
    finally:
        for warning in result.warnings:
            warn(report, warning)
        if result.target_modified and result.status != "SUCCESS":
            result.status = outcome.status = "PARTIAL"
            report.issue("Target may be partially modified")
    return outcome.status, "completed"


def dispatch(config, args):
    job = next((j for j in config.jobs if j.name == args.job), None)
    if not job or not backup.safe_paths(config):
        print("Unknown job or unsafe configuration", file=sys.stderr)
        return Exit.INVALID
    if args.action == "list":
        dependencies.restore(job, job.destinations, listing=True)
        return listing(job)
    choices = [d for d in job.destinations if args.destination is None or d.name == args.destination]
    if len(choices) != 1:
        print("Specify a unique destination with --from NAME", file=sys.stderr)
        return Exit.INVALID
    try:
        target = job.source if args.target is None else parse_path(args.target)
        mount = target_mount(config, job, target, args.config)
    except (OSError, ValueError, RuntimeError, Rejected):
        print("Unsafe restore target or unavailable mount declarations", file=sys.stderr)
        return Exit.INVALID
    version = dependencies.restore(job, choices, dry=args.dry_run,
                                   tree=job.format == "tree" and args.date is None and args.identifier is None, mount=mount)
    report = Report("restore-dry-run" if args.dry_run else "restore", rclone_version=version)
    result = RestoreOutcome(choices[0].name, "SKIPPED", target=str(target))
    report.jobs.append(Outcome(job.name, "SKIPPED", destinations=[result]))
    return backup.recorded(config, report, args.dry_run,
                           lambda: execute(job, choices[0], target, mount, args, report))
