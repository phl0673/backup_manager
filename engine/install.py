"""Manage a single user crontab line without invoking a shell."""
import os
import re
import shlex
import subprocess
from pathlib import Path

from . import dependencies, mounts
from .credentials import environment
from .cron import valid_schedule

MARK = "# Backup Manager [managed]"
SCRIPT = Path(__file__).resolve().parents[1] / "backup.py"


def update(table, schedule, python, config):
    paths = [str(p) for p in (python, SCRIPT, config)]
    if any(not p.isprintable() or "%" in p or "\\" in p for p in paths):
        raise ValueError("Unsafe cron path")
    command = shlex.join([*paths[:2], "run", "--config", paths[2]]) + " " + MARK
    lines = table.splitlines(keepends=True)
    found = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("#") and MARK in stripped and "backup.py" in stripped:
            raise ValueError("Disabled managed entry")
        if stripped.startswith("#") or re.match(r"[A-Za-z_]\w*\s*=", stripped):
            continue
        if "# Backup Manager" in line:
            old = stripped.removesuffix(command).rstrip()
            if found is not None or not stripped.endswith((" " + command, "\t" + command)) or not valid_schedule(old):
                raise ValueError("Conflicting managed entry")
            found = i
        elif str(SCRIPT) in line or re.search(r"\bbackup\.py['\"]?\s+run\b", line):
            raise ValueError("Unmarked backup command")
    entry = schedule.strip() + " " + command + "\n"
    if found is None:
        return table + ("\n" if table and not table.endswith("\n") else "") + entry
    lines[found] = entry
    return "".join(lines)


def crontab(option, data=b""):
    try:
        result = subprocess.run(["crontab", option], input=data, capture_output=True,
                                env=dict(environment(), LC_ALL="C"), timeout=30)
    except (OSError, subprocess.SubprocessError):
        raise dependencies.DependencyError("crontab") from None
    if option == "-l" and result.returncode == 1 and not result.stdout and re.fullmatch(
            rb"no crontab for [^\s]+\n?", result.stderr):
        return b""
    if result.returncode or result.stderr:
        raise OSError("Crontab operation failed")
    return result.stdout


def install(config, path):
    python = Path.home() / ".venv/bin/python"
    if not python.is_absolute() or not python.is_file() or not os.access(python, os.X_OK):
        raise dependencies.DependencyError("shared Python")
    try:
        for job in config.jobs:
            for obj in (job, *job.destinations):
                if obj.required_mount:
                    mounts.declaration(obj.required_mount)
        dependencies.check(config, install=True)
        path = path.resolve(strict=True)
    except (OSError, ValueError):
        raise ValueError("Check required /etc/fstab declarations and configuration path") from None
    try:
        previous = crontab("-l")
    except OSError:
        raise ValueError("Cannot read crontab. Check access and run workstation_setup if incompatible.") from None
    table = previous.decode("utf-8", "surrogateescape")
    new = update(table, config.schedule, python, path).encode("utf-8", "surrogateescape")
    if previous != new:
        try:
            if crontab("-l") != previous:
                raise ValueError("Crontab changed during installation")
            crontab("-", new)
        except OSError:
            raise ValueError("Cannot recheck or write crontab. Check access and run workstation_setup if incompatible.") from None
