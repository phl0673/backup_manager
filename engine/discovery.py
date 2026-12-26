"""Read-only destination inspection. Metadata never establishes content validity."""
import re
from datetime import datetime

from . import snapshot, tree as manifests
from .recovery import Rejected


def discover(job, remote, rejected=None, *, inspect_tree=True):
    names = snapshot.listing(remote, missing=False, links=True)
    if job.format == "tgz":
        snapshot.check_namespace(job, names)
    records, warnings = [], []
    recognized = set()
    for stem, stamp, days in snapshot.candidates(job, names):
        archive, marker = stem + ".tgz", stem + ".json"
        recognized.update((archive, marker, stem + ".corrupt.json"))
        data = ("invalid timestamp" if days is None or days < 0 else
                snapshot.manifest(job, remote, names, archive, marker, stamp, strict=True))
        if isinstance(data, str):
            warnings.append(f"{stem} ({data})")
            if rejected is not None:
                rejected.append(dict(id=stem, timestamp=stamp, reason=data))
        else:
            records.append(dict(id=stem, **data))
    for name in names.keys() - recognized:
        if re.fullmatch(r".+" + snapshot.PAIR, name):
            warnings.append("Foreign snapshot filename")
        elif name.startswith(job.name + "-") and name.endswith((".tgz", ".json")):
            warnings.append("Unrecognized snapshot filename")
    tree = None
    if job.format == "tree" and inspect_tree:
        try:
            tree = manifests.read(remote, job)
        except (OSError, ValueError, RecursionError):
            warnings.append("Missing, invalid or inconsistent tree manifest")
    if tree and recognized:
        warnings.append("Mixed storage. Current tree cannot be isolated safely")
        tree = None
    return records[::-1], warnings, tree


def choose(job, records, warnings, tree, date, identifier=None, rejected=()):
    if identifier is not None:
        matches = [r for r in records if r["id"] == identifier]
        if len(matches) != 1:
            raise Rejected("Unknown, invalid or ambiguous snapshot ID")
        return matches
    if date is not None:
        if not records and job.format == "tree":
            raise Rejected("Tree backups have no historical selection")
        try:
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date):
                prefix = datetime.strptime(date, "%Y-%m-%d").strftime("%Y%m%d")
            elif re.fullmatch(r"[0-9]{8}T[0-9]{12}Z", date):
                datetime.strptime(date, snapshot.STAMP)
                prefix = date
            else:
                raise ValueError
        except ValueError:
            raise Rejected("Use YYYY-MM-DD or an exact listed UTC timestamp") from None
        records = [r for r in records if r["timestamp"].startswith(prefix)]
        if len(records) > 1 or any(r["timestamp"].startswith(prefix) for r in rejected):
            raise Rejected("Ambiguous or invalid date. Specify a unique valid snapshot ID")
    elif tree:
        return []
    elif job.format == "tree" and warnings:
        raise Rejected("Uncertain tree contents. Select a snapshot explicitly by date")
    if not records:
        raise Rejected("No matching valid backup")
    if len(records) > 1 and records[0]["timestamp"] == records[1]["timestamp"]:
        raise Rejected("Ambiguous snapshot timestamp")
    return records
