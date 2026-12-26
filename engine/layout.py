"""One physical base, disjoint job namespaces. Never probe legacy payloads."""
import copy
import json
import stat
from dataclasses import replace

from . import snapshot
from .commands import Rclone, unique_object

SPACES = tuple(f"{security}/{kind}" for security in ("plain", "crypt")
               for kind in ("mirror_tree", "copy_tree", "snapshot_tgz"))


def namespace(job, dest):
    return f"{'crypt' if dest.crypt else 'plain'}/{job.mode}_{job.format}"


def resolve(job, dest, space=None):
    space = space or namespace(job, dest)
    if space not in SPACES:
        raise ValueError("Invalid namespace")
    mode, fmt = space.split("/")[1].split("_")
    return (replace(job, mode=mode, format=fmt),
            replace(dest, path=dest.path / space / job.name, crypt=space.startswith("crypt/"),
                    base=dest.path))


def existing(job, dest, guard):
    """Enumerate only declared namespace components, without reading payloads."""
    if dest.dest == "local":
        guard.bind(dest.path, dest.required_mount)

        def present(path):
            try:
                info = path.lstat()
            except FileNotFoundError:
                return False
            if not stat.S_ISDIR(info.st_mode):
                raise OSError("Unsafe namespace component")
            return True
    else:
        plain = Rclone(guard, replace(dest, crypt=False))
        parents = {}

        def present(path):
            if path.parent not in parents:
                plain.root = "gdrive:" + str(path.parent)
                parents[path.parent] = snapshot.listing(plain, links=True)
            names = parents[path.parent]
            if names.get(path.name) is not None:
                raise ValueError("Unsafe namespace component")
            return path.name in names

    for space in SPACES:
        candidate, location = resolve(job, dest, space)
        path = location.path
        if present(path.parent.parent) and present(path.parent) and present(path):
            yield space, candidate, location


def open_remote(guard, dest, write=False):
    local = None
    if dest.dest == "local":
        local = guard.bind(dest.path, dest.required_mount, destination=write, managed=dest.base)
    remote = Rclone(guard, dest, local)
    visible(remote, missing=write)
    return remote, None if dest.crypt else local


def visible(remote, *, missing=False):
    """Count physical and decrypted objects independently, including directories."""
    if not remote.destination.crypt:
        return
    raw = copy.copy(remote)
    raw.root = remote.env["RCLONE_CONFIG_BMCRYPT_REMOTE"]
    raw.env = {k: v for k, v in remote.env.items() if not k.startswith("RCLONE_")}

    def inventory(view):
        rows = json.loads(view.run("lsjson", view.root, "-R", "--links", missing=missing),
                          object_pairs_hook=unique_object)
        if not isinstance(rows, list):
            raise ValueError("Malformed encrypted listing")
        seen = set()
        for row in rows:
            name = row["Path"]
            if not name or name in seen or type(row["IsDir"]) is not bool:
                raise ValueError("Ambiguous encrypted listing")
            seen.add(name)
        return len(rows), sum(row["IsDir"] for row in rows)

    if inventory(raw) != inventory(remote):
        raise ValueError("Incompatible encrypted storage")
