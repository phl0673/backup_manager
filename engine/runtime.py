import fcntl
import json
import logging
import os
import re
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import IntEnum
from pathlib import Path
from time import monotonic


class Exit(IntEnum):
    OK = 0
    FAILED = 1
    INVALID = 2
    UNIMPLEMENTED = 3
    BUSY = 4


class Busy(RuntimeError):
    pass


@contextmanager
def exclusive_lock(path=Path.home() / ".backup-manager.lock"):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logging.warning("Operation rejected because another operation holds the lock")
            raise Busy("Operation already running") from None
        yield
    finally:
        os.close(fd)


SENSITIVE = re.compile(
    r"(?i)(?:password2?|passwd|secret|token|api[_-]?key|authorization|credential|"
    r"access[_-]?key|bearer|rclone_config_|://[^/\s]+@)"
)


def redact(message, secrets=()):
    if SENSITIVE.search(message):
        return "[REDACTED]"
    for secret in sorted(filter(None, secrets), key=len, reverse=True):
        message = message.replace(secret, "[REDACTED]")
    return message


def now():
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Outcome:
    name: str
    status: str
    files: int | None = None
    bytes: int | None = None
    verification: str | None = None
    purged: int | None = None
    hooks: dict[str, str] = field(default_factory=dict)
    destinations: list["Outcome"] = field(default_factory=list)


@dataclass
class Report:
    operation: str
    started: str = field(default_factory=now)
    jobs: list[Outcome] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    _start: float = field(default_factory=monotonic, init=False)

    def issue(self, message, *, error=False, secrets=()):
        safe = redact(message, secrets)
        (self.errors if error else self.warnings).append(safe)
        logging.log(logging.ERROR if error else logging.WARNING, safe)

    def finish(self, status, *, disposition="completed"):
        if status not in ("SUCCESS", "PARTIAL", "FAILED"):
            raise ValueError("Invalid execution status")
        result = asdict(self)
        result["duration_seconds"] = monotonic() - result.pop("_start")
        result.update(status=status, disposition=disposition, ended=now())
        return json.dumps(result, ensure_ascii=True)
