# Backup Manager

Use Linux with Python 3.10+ and the existing shared environment managed by workstation_setup. Never create a project environment or delete, recreate or upgrade the shared environment. Only workstation_setup may provision or upgrade dependencies (OQ-P3-06). requirements-dev.txt includes requirements.txt.

```sh
"$HOME/.venv/bin/python" backup.py validate --config config.example.yaml
"$HOME/.venv/bin/python" -m unittest discover -v
```

Without `--config`, validation reads `config.yaml` next to the scripts. Use the example as a starting point for the private repository. Both sample jobs are disabled. Keep operational YAML secret-free, including hook arguments. Keep credentials and rclone.conf outside Git. Validation returns 0 even with warnings and 2 for invalid configuration or CLI use. It never runs hooks, checks live storage, installs cron entries or creates operational state.

## Configuration reference

Use one UTF-8 YAML mapping without explicit tags or merge keys. Unknown fields and duplicate keys are errors. Use true/false for booleans and plain decimal integers for counts. Quote numeric-looking names and arguments. Names start with an ASCII letter, digit or underscore and can also contain dots and hyphens thereafter.

- Require `schedule` and a list of `jobs`. Use five cron fields with wildcards, lists, ascending ranges, wildcard/range steps and optional three-letter month or weekday names. Sunday is 0 or 7. No macros or inline commands. An empty list or all-disabled jobs produces a warning.
- Optional `log_retention_days` defaults to 30. Optional `defaults` accepts `crypt` and `verify` (both true) and `retention_days` (30). Retention values are nonnegative. Zero disables the corresponding purge.
- Each job requires a globally unique `name`, `source`, `mode`, `format` and nonempty `destinations`. Allowed pairs are mirror/tree, copy/tree and snapshot/tgz. Optional `enabled` defaults to true. Jobs may override `verify`. Only TGZ inherits or accepts `retention_days`. Optional `exclude` is a list of patterns.
- Each destination requires a job-local unique `name`, `dest` (local or gdrive) and explicit `path`. It can override `crypt`. Drive paths are relative to the remote. Local paths are absolute or start with `~/`. Root, traversal, dot components and ambiguous separators are rejected. Sources may be shared. Destinations must be disjoint from all sources and other destinations on the same backend, including disabled jobs.
- For mounted local storage, specify the exact `required_mount` on the source job or destination. It must strictly contain the path and is mandatory under /mnt, /media and /run/media. Other mount locations cannot be inferred. Offline checks compare path components. The separate runtime preflight rejects symlink components, missing sources, absent declared mounts and inaccessible directories. Only unmounted destinations can have missing children beneath a writable existing ancestor. Mount paths alone cannot authenticate a device or share or prevent changes after preflight.
- Optional `pre_backup`, `post_backup`, `pre_restore` and `post_restore` each take a list of mappings such as `[{command: [example, arg], timeout: 60}]`. Commands are nonempty string arrays. Timeout is a positive integer in seconds, default 300.

## Phase 3 backup commands

Use workstation_setup to provide rclone on PATH. The local integration suite used Ubuntu rclone 1.60.1. Tests requiring it skip when unavailable. Review the mount restriction below before enabling a job.

```sh
"$HOME/.venv/bin/python" backup.py run --dry-run --config config.example.yaml
"$HOME/.venv/bin/python" backup.py run documents --dry-run
"$HOME/.venv/bin/python" backup.py run documents
"$HOME/.venv/bin/python" backup.py run
"$HOME/.venv/bin/python" backup.py status
"$HOME/.venv/bin/python" backup.py history
```

Run defaults to config.yaml beside the script. It skips disabled jobs, processes destinations sequentially and takes the shared home-directory lock. Keep source and destination trees disjoint from this repository and lock. Exit 0 includes skipped runs, 1 indicates failed or partial execution, 2 invalid input and 4 lock contention. Restore remains unavailable. Read-only status shows the latest execution, including dry runs and rejections. History prints newest first. Protect logs/, reports/ and tmp/ as owner-only directories. The next locked operational run cleans marked residual staging directories.

### Storage safety (OQ-P3-01 and OQ-P3-02)

Use an existing real directory below every required mount. For example, use /mnt/photos/library with required_mount /mnt/photos. The same constraint applies to future restore. Do not omit declarations. Mount roots are unsafe because rclone --links can interpret a bare descriptor as an empty source. Use Linux /proc, a single canonical /etc/fstab entry and a matching live mount. The engine never mounts, unmounts, repairs or edits fstab.

Supported declarations use a direct /dev node or UUID= for ext2/3/4, xfs, vfat, exfat and ntfs3, or an exact //server/share for cifs. Prefer a unique UUID. Device names can be reassigned. UUID lookup requires lsblk and /dev/disk/by-uuid to agree. Unsupported or ambiguous configurations fail closed. Keep paths free of symlinks, bind aliases and nested mounts. Directory descriptors and repeated kernel checks protect operations at command boundaries. Concurrent child replacement, mount changes during sync, server redirection, stale or incomplete responses and blocked network I/O remain risks. A share name cannot authenticate the server. Keep an independent backup before enabling mirror.

### Installation (OQ-P3-04 and OQ-P3-06)

Reserve actual activation for Phase 6. The command `"$HOME/.venv/bin/python" backup.py install --config config.yaml` modifies the user crontab. It checks the full configuration and fstab declarations, probes tools for enabled jobs and manages one line marked `# Backup Manager [managed]`. Reinstall after schedule changes. The interpreter, script and configuration paths are absolute. Avoid percent signs and backslashes in these paths. Resolve duplicate or conflicting entries manually. Avoid concurrent edits because crontab replacement has no atomic comparison. Check cron PATH, HOME and noninteractive credential access at deployment.

Run checks requirements for selected enabled jobs before creating execution state. Read-only history and status require no provider tools. A missing capability calls for workstation_setup. Reports identify the probed rclone version. Phase 7 provisions rclone from the official distribution, all other dependencies and managed fstab entries. Back up fstab before adding missing entries, preserve compliant and unrelated entries, reject conflicts, validate and ensure repeated runs make no further changes.

### Credentials and recovery (OQ-P3-07)

Drive uses the gdrive remote in ~/.config/rclone/rclone.conf, with the bmcrypt name reserved. Use owner-only directories (0700) and files (0600). Crypt uses op CLI and the cli-access-only vault, item Backup-Manager-Crypt, fields password and password2. Provide the workstation service account through OP_SERVICE_ACCOUNT_TOKEN or ~/.config/1password/service-account-token. Never store credentials in YAML or arguments. Obscured values in rclone's child environment are sensitive. Protect the account from other processes running as the same user. Run trusted hooks only.

In Phases 7 and 8 keep a separate secure rclone.conf copy in 1Password. Restore through workstation_setup only when absent, with owner-only permissions. Never overwrite an existing local file automatically or commit one. Require operator approval, versioned storage, read-back validation and rollback for refresh after OAuth or configuration changes. Test recovery independently of LNX and the backup destinations.

### Integrity and retention (OQ-P3-03, OQ-P3-05 and OQ-P3-08)

Mirror propagates deletions. Copy permits extras. Both use rclone --links, so reserve the .rclonelink suffix and use rclone filter patterns against translated names. Verification uses check --download against the live source. Interrupted transfers can leave partial changes. A successful check alone cannot establish future source-independent tree integrity. Snapshot uses rclone listings and Python tar, then validates gzip and tar locally. Each UUID-suffixed UTC archive has a matching JSON manifest. Crypt encrypts both objects. Verification downloads plaintext through rclone for SHA-256 comparison. Historical retention reads manifests and listing metadata only. Incomplete pairs generate individual warnings. Use one writer per destination. Quiesce mutable sources with hooks.

Dry-run skips hooks, staging and deletion. It records rclone tree estimates and counts potentially expired snapshot pairs without validating their contents. It still uses credentials, lists destinations and writes execution records. Check reports for failures and limitations. No restore or disaster recovery guarantee has been demonstrated.


Phase 4 requires native tree verification against the available backup, without a separate inventory. It cannot prove historical source integrity. Snapshot restore requires full SHA-256 verification. Retention cannot detect same-size historical corruption. Only a verified new archive and validated marker permit deletion. Zero retention or disabled verification suppresses it. Listings must be reliable and consistent before and after publication. The new pair is kept. Each inconsistent historical pair is preserved independently. A failed deletion can leave an orphan that requires manual review.
