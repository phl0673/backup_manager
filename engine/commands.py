"""Keep child diagnostics private. Only numeric rclone counters leave this layer."""
import json
import logging
import os
import signal
import subprocess
from contextlib import contextmanager

from . import credentials


def unique_object(fields):
    data = dict(fields)
    if len(fields) != len(data):
        raise ValueError("Duplicate manifest field")
    return data


@contextmanager
def process(args, **options):
    child = subprocess.Popen(args, stdin=subprocess.DEVNULL, start_new_session=True, **options)
    with child:
        try:
            yield child
        finally:
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()


def hooks(job, stage, outcome):
    ok = True
    for i, hook in enumerate(job.hooks.get(stage, ())):
        key = f"{stage}.{i + 1}"
        outcome.hooks[key] = "INTERRUPTED"
        try:
            with process(hook.command, env=credentials.environment(),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
                outcome.hooks_executed = True
                outcome.hook_side_effects = "unknown"
                status = "SUCCESS" if child.wait(timeout=hook.timeout) == 0 else "FAILED"
        except subprocess.TimeoutExpired:
            status = "TIMEOUT"
        except (OSError, ValueError, OverflowError):
            status = "FAILED"
        outcome.hooks[key] = status
        logging.info("%s %s", key, status)
        if status != "SUCCESS":
            ok = False
            if stage in ("pre_backup", "pre_restore"):
                break
    return ok


def filters(job):
    return [arg for pattern in job.exclude for arg in ("--exclude", pattern)]


class RemoteError(OSError):
    pass


class Rclone:
    def __init__(self, guard, destination=None, local=None):
        self.guard = self.storage = guard
        self.destination = destination
        self.env = credentials.environment()
        self.config = "/dev/null"
        if destination is None:
            return
        if destination.dest == "gdrive":
            path = credentials.credential_file("rclone/rclone.conf")
            self.config = str(path)
            remotes = [line.split() for line in self.run("listremotes", "--long").splitlines()]
            if [b"gdrive:", b"drive"] not in remotes or any(
                    row and row[0].lower() == b"bmcrypt:" for row in remotes):
                raise ValueError("Invalid Drive remote")
            local = "gdrive:" + str(destination.path)
        self.root = local
        if destination.crypt:
            first, second = credentials.passwords()
            self.env.update(RCLONE_CONFIG_BMCRYPT_TYPE="crypt",
                            RCLONE_CONFIG_BMCRYPT_REMOTE=local,
                            RCLONE_CONFIG_BMCRYPT_PASSWORD=first,
                            RCLONE_CONFIG_BMCRYPT_PASSWORD2=second,
                            RCLONE_CONFIG_BMCRYPT_FILENAME_ENCRYPTION="standard",
                            RCLONE_CONFIG_BMCRYPT_DIRECTORY_NAME_ENCRYPTION="true")
            self.root = "bmcrypt:"

    def file(self, name):
        return self.root + ("" if self.root.endswith(":") else "/") + name

    def run(self, *args, stats=None, missing=False):
        command = ["rclone", *args, "--config", self.config, "--retries", "3",
                   "--use-json-log", "--stats", "10s", "-v"]
        stream = stats is not None
        listing = args[0] == "lsjson"
        self.guard.check()
        with process(command, pass_fds=tuple(self.guard.fds), env=self.env,
                     stdout=subprocess.DEVNULL if stream else subprocess.PIPE,
                     stderr=subprocess.PIPE if stream or listing else subprocess.DEVNULL) as child:
            if stream:
                for line in child.stderr:
                    try:
                        event = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    counters = event.get("stats", {}) if isinstance(event, dict) else {}
                    if isinstance(counters, dict) and counters:
                        for field, key in (("files", "transfers"), ("bytes", "bytes"),
                                           ("deletes", "deletes")):
                            value = counters.get(key)
                            if type(value) is int:
                                setattr(stats, field, value)
                        logging.info("Transferred %s files, %s bytes, deletions %s",
                                     stats.files, stats.bytes, stats.deletes)
                output = b""
            else:
                output, diagnostics = child.communicate()
            code = child.wait()
        self.guard.check()
        if missing and code == 3:
            return b"[]"
        if code:
            raise RemoteError("rclone failed")
        if listing:
            for line in diagnostics.splitlines():
                if json.loads(line).get("level") not in ("info", "debug"):
                    raise RemoteError("Unreliable rclone listing")
        return output
