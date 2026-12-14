"""Noninteractive probes, using no configured remotes or credentials."""
import re
import shutil
import subprocess

from . import mounts
from .credentials import capture, environment


class DependencyError(RuntimeError):
    def __init__(self, tool):
        super().__init__(f"Missing or incompatible {tool}. Run workstation_setup.")


def probe(tool, *args):
    try:
        return capture([tool, *args], environment())
    except (OSError, ValueError, subprocess.SubprocessError):
        raise DependencyError(tool) from None


def require(output, *tokens, tool="rclone"):
    if not set(tokens).issubset(output.split()):
        raise DependencyError(tool)


def check(config, selected=None, dry=False, install=False):
    jobs = [j for j in config.jobs if j.enabled and (not selected or j.name == selected)]
    if not jobs:
        return None
    commands = set()
    flags = {"--links", "--use-json-log", "--stats", "--config", "--retries"}
    help_flags = {}
    for job in jobs:
        if job.exclude:
            flags.add("--exclude")
        if not dry:
            for stage in ("pre_backup", "post_backup"):
                for hook in job.hooks[stage]:
                    if not shutil.which(hook.command[0]):
                        raise DependencyError("backup hook executable")
        if job.format == "tree":
            commands.add("sync" if job.mode == "mirror" else "copy")
            if not dry:
                commands.update(("mkdir", "deletefile", "copyto"))
                flags.add("--immutable")
                help_flags["lsjson"] = {"--recursive"}
                help_flags["cat"] = {"--count"}
            if job.mode == "mirror":
                flags.add("--delete-after")
            if dry:
                flags.add("--dry-run")
            elif job.verify:
                help_flags.setdefault("check", set()).add("--download")
                if job.mode == "copy":
                    help_flags["check"].add("--one-way")
        else:
            commands.add("lsjson")
            if not dry:
                help_flags["lsjson"] = {"--recursive"}
                commands.add("copy")
                flags.add("--immutable")
                help_flags["cat"] = {"--count"}
                if job.verify:
                    help_flags["hashsum"] = {"--download"}
                    if job.retention_days:
                        commands.add("deletefile")
        for obj in (job, *job.destinations):
            if obj.required_mount:
                try:
                    source, _ = mounts.declaration(obj.required_mount)
                except (OSError, ValueError):
                    if install:
                        raise
                    continue  # Guard fails this location independently.
                if source.startswith("UUID="):
                    probe(*mounts.LSBLK)
    destinations = [d for j in jobs for d in j.destinations]

    return capabilities(destinations, commands, flags, help_flags)


def restore(job, destinations, *, listing=False, dry=False, tree=False, mount=None):
    commands = {"lsjson"}
    flags = {"--use-json-log", "--stats", "--config", "--retries", "--links"}
    help_flags = {"cat": {"--count"}}
    if tree or (listing and job.format == "tree"):
        help_flags["lsjson"] = {"--recursive"}
    if not listing and not dry:
        for stage in ("pre_restore", "post_restore"):
            for hook in job.hooks[stage]:
                if not shutil.which(hook.command[0]):
                    raise DependencyError("restore hook executable")
        if tree:
            commands.add("copyto")
            flags.add("--ignore-times")
            help_flags["check"] = {"--download", "--one-way"}
            help_flags["cat"].add("--discard")
        else:
            commands.add("copyto")
    for point in (mount, *(d.required_mount for d in destinations)):
        if point:
            try:
                source, _ = mounts.declaration(point)
            except (OSError, ValueError):
                continue  # Live guard reports the affected storage.
            if source.startswith("UUID="):
                probe(*mounts.LSBLK)
    return capabilities(destinations, commands, flags, help_flags)


def capabilities(destinations, commands, flags, help_flags):
    def rclone(*args):
        return probe("rclone", *args, "--config", "/dev/null")

    version = rclone("version").partition("\n")[0]
    if not re.fullmatch(r"rclone v[0-9]+(?:\.[0-9]+)+(?:[-+._a-zA-Z0-9]*)", version):
        raise DependencyError("rclone")
    if any(d.crypt for d in destinations):
        require(probe("op", "read", "--help"), "--no-newline", tool="op")
        commands.add("obscure")
        require(rclone("help", "backend", "crypt"), "--crypt-password", "--crypt-password2",
                "--crypt-filename-encryption", "--crypt-directory-name-encryption")
    if any(d.dest == "gdrive" for d in destinations):
        help_flags["listremotes"] = {"--long"}
        require(rclone("help", "backend", "drive"), "--drive-client-id")
    require(rclone("help"), *commands, *help_flags)
    require(rclone("help", "flags"), *flags)
    for command, needed in help_flags.items():
        require(rclone(command, "--help"), *needed)
    if "hashsum" in help_flags:
        require(rclone("hashsum").lower().replace("sha-256", "sha256"), "sha256")
    return version
