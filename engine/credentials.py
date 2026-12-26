"""Child environments and noninteractive credential resolution."""
import os
import stat
import subprocess
from pathlib import Path


def environment():
    keys = ("PATH", "HOME", "TZ", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_MESSAGES",
            "LC_COLLATE", "LC_MONETARY", "LC_NUMERIC", "LC_TIME", "LC_ADDRESS", "LC_NAME",
            "LC_MEASUREMENT", "LC_PAPER", "LC_TELEPHONE", "LC_IDENTIFICATION")
    return {key: os.environ[key] for key in keys if key in os.environ}


def private(path, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not directory and info.st_nlink != 1:
        raise PermissionError("Shared private file")
    if not kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("Unsafe private storage")


def capture(args, env, data=b""):
    result = subprocess.run(args, input=data, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=60, check=True)
    return result.stdout.decode()


def credential_file(relative):
    path = Path.home() / ".config" / relative
    if path.resolve(strict=True) != path:
        raise PermissionError("Redirected credential path")
    private(path.parent, True)
    private(path)
    return path


def service_environment():
    token = os.environ.get("OP_SERVICE_ACCOUNT_TOKEN")
    if not token:
        path = credential_file("1password/service-account-token")
        token = path.read_text().rstrip("\n")
    if not token or any(c.isspace() for c in token):
        raise ValueError("Invalid service account")
    return dict(environment(), OP_SERVICE_ACCOUNT_TOKEN=token)


def passwords():
    env = service_environment()
    values = [capture(["op", "read", "--no-newline",
                       f"op://cli-access-only/Backup-Manager-Crypt/{field}"], env)
              for field in ("password", "password2")]
    if values[0] == values[1] or any(not v or "\n" in v or "\r" in v for v in values):
        raise ValueError("Invalid crypt fields")
    return tuple(capture(["rclone", "obscure", "-", "--config", "/dev/null"],
                         environment(), v.encode() + b"\n").strip() for v in values)
