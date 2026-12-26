import json
import logging
import os
import re
import shutil
import signal
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import dependencies, layout, mounts, snapshot, tree
from .commands import filters, hooks
from .credentials import private
from .paths import overlaps
from .runtime import Busy, Exit, Outcome, Report, exclusive_lock
from .storage import Guard

ROOT = Path(__file__).resolve().parents[1]
LOCK = Path.home() / ".backup-manager.lock"


def combine(items):
    states = {item.status for item in items if item.status != "SKIPPED"}
    if not states or states == {"SUCCESS"}:
        return "SUCCESS"
    return "FAILED" if states == {"FAILED"} else "PARTIAL"


def transfer(job, dest, guard, source, pair, dry, result):
    result.status = "FAILED"
    result.error = "Storage or credential preflight failed"
    result.namespace = layout.namespace(job, dest)
    if dest.dest == "local":
        guard.bind(dest.path, dest.required_mount, destination=True)
        guard = guard.enter_context(Guard(guard))
    else:
        list(layout.existing(job, dest, guard))
    job, dest = layout.resolve(job, dest)
    remote, local = layout.open_remote(guard, dest, write=True)
    result.verification = "PLANNED" if job.verify else "DISABLED"
    if job.mode == "snapshot":
        result.plan = "Create, validate and copy TGZ, then publish manifest"
        result.error = "Snapshot publication or integrity check failed"
        if dry:
            names = snapshot.listing(remote, links=True)
            snapshot.check_namespace(job, names)
            result.retention = "DISABLED"
            if job.verify and job.retention_days:
                result.retention = "Potential expired pairs pending verification"
                result.deletes = sum(days is not None and days >= job.retention_days and
                                     stem + ".tgz" in names and stem + ".json" in names
                                     and not snapshot.flagged(stem, names)
                                     for stem, _, days in snapshot.candidates(job, names))
        else:
            snapshot.publish(job, remote, result, pair)
    else:
        mirror = job.mode == "mirror"
        action = "sync" if mirror else "copy"
        result.plan = action
        options = ["--links", *filters(job)]
        result.error = "Unsafe or unavailable tree destination"
        tree.preflight(remote, job)
        tree.plan(remote, job, source, local, result)
        if not dry:
            result.error = "Tree marker invalidation failed"
            meta = guard.enter_context(tree.sidecar(remote, write=True))
            tree.invalidate(meta)
            remote.run("mkdir", remote.root)
            if dest.dest == "local" and dest.path not in guard.pins:
                guard.pin(dest.path)
            meta.guard.check()
        result.error = "Tree transfer failed"
        if not dry:
            uncertainty = "Tree update started. Data may be partially modified"
            result.warnings.append(uncertainty)
        remote.run(action, source, remote.root, *options,
                   *(["--delete-after"] if mirror else []),
                   *(["--dry-run"] if dry else []), stats=result)
        if job.verify and not dry:
            result.error = "Tree verification failed"
            result.verification = "FAILED"
            remote.run("check", source, remote.root, "--download", *options,
                       *([] if mirror else ["--one-way"]))
            result.verification = "SUCCESS"
        if not dry:
            result.error = "Tree manifest publication failed"
            with staging() as stage:
                tree.publish(remote, meta, job, stage, result, local)
            result.warnings.remove(uncertainty)
    result.status = "SUCCESS"
    result.error = None


def destinations(job, guard, source, pair, dry, outcome, report):
    for dest, result in zip(job.destinations, outcome.destinations):
        try:
            with Guard(guard) as child:
                transfer(job, dest, child, source, pair, dry, result)
        except Exception:
            result.status = "FAILED"
            report.issue(f"{job.name}/{dest.name} {result.error}", error=True)
        for warning in result.warnings:
            report.issue(f"{job.name}/{dest.name} {warning}")
        logging.info("%s/%s %s", job.name, dest.name, result.status)


def execute(job, guard, source, stage, dry, outcome, report):
    if dry:
        if job.hooks["pre_backup"] or job.hooks["post_backup"]:
            report.issue("Hooks skipped. Hook-generated data unavailable")
        if job.format == "tgz":
            report.issue("Archive, space and integrity checks skipped. Retention estimates only")
        destinations(job, guard, source, None, True, outcome, report)
        return
    guard.check()
    try:
        if not hooks(job, "pre_backup", outcome):
            outcome.error = "Preparation failed"
            return
        guard.check()
        if job.format == "tgz":
            pair = snapshot.create(job, guard, source, stage)
            marker = pair[1].read_bytes()
        else:
            destinations(job, guard, source, None, False, outcome, report)
    finally:
        if not hooks(job, "post_backup", outcome):
            outcome.error = "Cleanup hook failed"
    if job.format == "tgz":
        if job.hooks["post_backup"] and (
                any(path.is_symlink() for path in pair) or pair[1].read_bytes() != marker
                or snapshot.digest(pair[0]) != json.loads(marker)["sha256"]):
            raise ValueError("Staged snapshot changed")
        destinations(job, guard, source, pair, False, outcome, report)


def jobs(config, selected, dry, report):
    for job in config.jobs:
        if selected and job.name != selected:
            continue
        outcome = Outcome(job.name, "SKIPPED")
        report.jobs.append(outcome)
        if not job.enabled:
            continue
        outcome.status = "FAILED"
        outcome.destinations = [Outcome(d.name, "SKIPPED") for d in job.destinations]
        try:
            with Guard() as guard:
                source = guard.bind(job.source, job.required_mount)
                stage = None
                if job.format == "tgz" and not dry:
                    stage = guard.enter_context(staging())
                execute(job, guard, source, stage, dry, outcome, report)
        except KeyboardInterrupt:
            outcome.error = "Interrupted"
            if any(d.status == "SUCCESS" for d in outcome.destinations):
                outcome.status = "PARTIAL"
            raise
        except Exception:
            outcome.error = "Source, staging or archive operation failed"
        outcome.status = combine(outcome.destinations)
        if outcome.error:
            report.issue(f"{job.name} {outcome.error}", error=True)
            outcome.status = ("PARTIAL" if any(d.status == "SUCCESS" for d in outcome.destinations)
                              else "FAILED")
    if not any(j.status != "SKIPPED" for j in report.jobs):
        report.issue("No enabled job selected")
        return "SUCCESS", "skipped"
    return combine(report.jobs), "completed"


def directory(name):
    path = ROOT / name
    path.mkdir(mode=0o700, exist_ok=True)
    private(path, True)
    return path


@contextmanager
def staging():
    with tempfile.TemporaryDirectory(prefix="snapshot-", dir=directory("tmp")) as name:
        path = Path(name)
        (path / ".backup-manager").touch(mode=0o600, exist_ok=False)
        yield path


def cleanup():
    for path in directory("tmp").iterdir():
        if re.fullmatch("snapshot-[a-z0-9_]{8}", path.name):
            private(path, True)
            marker = path / ".backup-manager"
            if marker.exists():
                private(marker)
                mounts.no_nested(path)
                shutil.rmtree(path)


def records(folder="reports"):
    suffix = "json" if folder == "reports" else "log"
    return sorted((p for p in (ROOT / folder).glob("*." + suffix)
                   if re.fullmatch(r"\d{19}-[a-f0-9]{32}", p.stem) and not p.is_symlink()),
                  reverse=True)


def prune(days):
    if days:
        for folder in ("reports", "logs"):
            private(ROOT / folder, True)
            for path in records(folder)[1:]:
                if time.time() - path.stat().st_mtime >= days * 86400:
                    path.unlink(missing_ok=True)


def show(action):
    try:
        paths = records()
        for path in paths[:1] if action == "status" else paths:
            private(path)
            print(json.dumps(json.loads(path.read_text()), indent=2))
        if not paths:
            print("No executions")
        return Exit.OK
    except (ValueError, OSError):
        return Exit.FAILED


def interrupt(signum, frame):
    raise KeyboardInterrupt


def protected_paths():
    home = Path.home()
    return (ROOT, LOCK, home / ".venv", home / ".config/rclone", home / ".config/1password",
            home / ".ssh", home / ".gnupg", home / ".aws", Path("/proc"), Path("/dev"), Path("/sys"))


def safe_paths(config, config_path=None):
    protected = protected_paths()
    if config_path:
        protected += (config_path.absolute(), config_path.resolve())
    if config.ovh and any(overlaps(config.ovh.output, state) for state in protected):
        print("Unsafe overlap with protected paths")
        return False
    for job in config.jobs:
        paths = [job.source, *(d.path for d in job.destinations if d.dest == "local")]
        if any(overlaps(path, state) for path in paths for state in protected):
            print("Unsafe overlap with protected paths")
            return False
    return True


def run(config, selected, dry):
    if not safe_paths(config):
        return Exit.INVALID
    if selected and not any(j.name == selected for j in config.jobs):
        print("Unknown job")
        return Exit.INVALID
    try:
        version = dependencies.check(config, selected, dry)
    except dependencies.DependencyError as exc:
        print(str(exc))
        return Exit.FAILED
    report = Report("dry-run" if dry else "backup", rclone_version=version)
    return recorded(config, report, dry, lambda: jobs(config, selected, dry, report))


def save_report(path, raw):
    private(path.parent, True)
    temp = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False)
    try:
        with temp:
            temp.write(raw)
        os.replace(temp.name, path)
    except BaseException:
        Path(temp.name).unlink(missing_ok=True)
        raise


def recorded(config, report, dry, operation, *, clean_staging=True):
    name = f"{time.time_ns()}-{uuid.uuid4().hex}"
    logger = logging.getLogger()
    old_level = logger.level
    previous = signal.signal(signal.SIGTERM, interrupt)
    handler = None
    try:
        path = directory("reports") / (name + ".json")
        handler = logging.FileHandler(directory("logs") / (name + ".log"), mode="x")
        os.fchmod(handler.stream.fileno(), 0o600)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logging.info("Started %s", report.operation)
        try:
            with exclusive_lock(LOCK):
                if not dry and clean_staging:
                    cleanup()
                status, disposition = operation()
            code = Exit.OK if status == "SUCCESS" else Exit.FAILED
        except Busy:
            report.issue("Operation already running")
            status, disposition, code = "FAILED", "rejected", Exit.BUSY
        except KeyboardInterrupt:
            report.issue("Execution interrupted", error=True)
            completed = any(d.status in ("SUCCESS", "PARTIAL") for job in report.jobs for d in job.destinations)
            status = "PARTIAL" if completed else "FAILED"
            disposition, code = "interrupted", Exit.FAILED
        except OSError:
            report.issue("Lock or private staging unavailable", error=True)
            status, disposition, code = "FAILED", "aborted", Exit.FAILED
        raw = report.finish(status, disposition=disposition)
        try:
            save_report(path, raw)
            if not dry:
                try:
                    prune(config.log_retention_days)
                except OSError:
                    report.issue("Execution record retention failed", error=True)
                    status = "PARTIAL" if status == "SUCCESS" else status
                    if code == Exit.OK:
                        code = Exit.FAILED
                    raw = report.finish(status, disposition=disposition)
                    save_report(path, raw)
        except OSError:
            report.issue("Execution report publication failed", error=True)
            print(report.finish("PARTIAL" if status == "SUCCESS" else status, disposition=disposition))
            print("Execution report unavailable or incomplete", file=sys.stderr)
            return Exit.FAILED
        logging.info("Finished %s", status)
        print(raw)
        return code
    except OSError:
        print("Execution records unavailable")
        return Exit.FAILED
    finally:
        signal.signal(signal.SIGTERM, previous)
        if handler:
            logger.removeHandler(handler)
            handler.close()
        logger.setLevel(old_level)
