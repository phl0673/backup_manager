from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Hook:
    command: tuple[str, ...]
    timeout: int


@dataclass(frozen=True)
class Destination:
    name: str
    dest: str
    path: Path
    required_mount: Path | None
    crypt: bool


@dataclass(frozen=True)
class Job:
    name: str
    enabled: bool
    source: Path
    required_mount: Path | None
    mode: str
    format: str
    destinations: tuple[Destination, ...]
    verify: bool
    retention_days: int | None
    exclude: tuple[str, ...]
    hooks: dict[str, tuple[Hook, ...]]


@dataclass(frozen=True)
class Config:
    schedule: str
    log_retention_days: int
    jobs: tuple[Job, ...]

    @property
    def warnings(self):
        return () if any(j.enabled for j in self.jobs) else ("No enabled jobs",)
