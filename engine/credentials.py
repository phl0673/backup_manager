"""Child environments and noninteractive credential resolution."""
import os
import stat
import subprocess
from pathlib import Path


def environment():
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("OP_", "RCLONE_"))}


def private(path, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("Unsafe private storage")


def capture(args, env, data=b""):
    result = subprocess.run(args, input=data, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=60, check=True)
    return result.stdout.decode()


def passwords():
    token = os.environ.get("OP_SERVICE_ACCOUNT_TOKEN")
    if not token:
        path = Path.home() / ".config/1password/service-account-token"
        private(path.parent, True)
        private(path)
        token = path.read_text().rstrip("\n")
    if not token or any(c.isspace() for c in token):
        raise ValueError("Invalid service account")
    env = dict(environment(), OP_SERVICE_ACCOUNT_TOKEN=token)
    values = [capture(["op", "read", "--no-newline",
                       f"op://cli-access-only/Backup-Manager-Crypt/{field}"], env)
              for field in ("password", "password2")]
    if values[0] == values[1] or any(not v or "\n" in v or "\r" in v for v in values):
        raise ValueError("Invalid crypt fields")
    return tuple(capture(["rclone", "obscure", "-", "--config", "/dev/null"],
                         environment(), v.encode() + b"\n").strip() for v in values)
