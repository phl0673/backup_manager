# Backup Manager

Use Linux with Python 3.10+ and the existing shared environment managed by workstation_setup. Never create a project environment or delete, recreate or upgrade the shared environment. Only workstation_setup may provision or upgrade dependencies (OQ-P3-06). requirements-dev.txt includes requirements.txt.

```sh
"$HOME/.venv/bin/python" backup.py validate --config config.example.yaml
"$HOME/.venv/bin/python" -m unittest discover -v
```

Without `--config`, validation reads `config.yaml` next to the scripts. Commit only the sanitized template `config.example.yaml`. Never commit live operational configuration, even in a private repository. Keep `config.yaml` local and owner-only (0600), or use a private path outside the checkout with `--config`. Keep local copies, credential exports, reports and snapshot data out of Git. Both sample jobs are disabled. Keep operational YAML secret-free, including hook arguments. Keep credentials and rclone.conf outside Git. Validation returns 0 even with warnings and 2 for invalid configuration or CLI use. It never runs hooks, checks live storage, installs cron entries or creates operational state.

## Linux prerequisites and offline tests

Run as an ordinary user on Linux with procfs, POSIX file permissions, advisory
locks and descriptor-relative filesystem operations. Mount checks use
`/etc/fstab`, `/proc/self/mountinfo` and, for block devices, `lsblk`.
The runtime requires PyYAML. See `requirements.txt` and `requirements-dev.txt`
for the supported package ranges.

- Filesystem transfers and restores use rclone. Drive also needs a private
  configured remote. Crypt and OVH use the 1Password CLI (`op`). OVH uses
  Python HTTPS with system CA trust and synchronized time.
- Scheduling needs `crontab`. Hooks require their configured executables.
  Offline validation needs none of these external commands.
- For full regression, put rclone and util-linux `lsblk` on PATH and provide
  writable temporary storage. The tests use disposable local data, simulated
  crontabs and mocked provider access. Missing tools can skip tests. Check
  the final count and skips before accepting a run.

The verified Linux setup used Python 3.14.4, PyYAML 6.0.4, coverage.py 7.18.0,
rclone 1.60.1-DEV and lsblk 2.41.3. These versions describe the test
environment. Run in a clean source copy with no operational files.

```sh
command -v rclone && command -v lsblk
"$HOME/.venv/bin/python" -m coverage run --branch -m unittest discover -v
"$HOME/.venv/bin/python" -m coverage report -m --precision=2
```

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

Run defaults to config.yaml beside the script. It skips disabled jobs, processes destinations sequentially and takes the shared home-directory lock. Keep source and destination trees disjoint from this repository and lock. Exit 0 includes skipped runs, 1 indicates failed or partial execution, 2 invalid input and 4 lock contention. Read-only status shows the latest execution, including dry runs and rejections. History prints newest first. Protect logs/, reports/ and tmp/ as owner-only directories. The next locked operational run cleans marked residual staging directories.

### Storage safety (OQ-P3-01 and OQ-P3-02)

Use an existing real directory below every required mount. For example, use /mnt/photos/library with required_mount /mnt/photos. The same constraint applies to restore. Do not omit declarations. Mount roots are unsafe because rclone --links can interpret a bare descriptor as an empty source. Use Linux /proc, a single canonical /etc/fstab entry and a matching live mount. The engine never mounts, unmounts, repairs or edits fstab.

Supported declarations use a direct /dev node or UUID= for ext2/3/4, xfs, vfat, exfat and ntfs3, or an exact //server/share for cifs. Prefer a unique UUID. Device names can be reassigned. UUID lookup requires lsblk and /dev/disk/by-uuid to agree. Unsupported or ambiguous configurations fail closed. Keep paths free of symlinks, bind aliases and nested mounts. Directory descriptors and repeated kernel checks protect operations at command boundaries. Concurrent child replacement, mount changes during sync, server redirection, stale or incomplete responses and blocked network I/O remain risks. A share name cannot authenticate the server. Keep an independent backup before enabling mirror.

### Installation (OQ-P3-04 and OQ-P3-06)

Reserve actual activation for Phase 6. The command `"$HOME/.venv/bin/python" backup.py install --config config.yaml` modifies the user crontab. It checks the full configuration and fstab declarations, probes tools for enabled jobs and manages one line marked `# Backup Manager [managed]`. Reinstall after schedule changes. The interpreter, script and configuration paths are absolute. Avoid percent signs and backslashes in these paths. Resolve duplicate or conflicting entries manually. Avoid concurrent edits because crontab replacement has no atomic comparison. Check cron PATH, HOME and noninteractive credential access at deployment.

Run checks requirements for selected enabled jobs before creating execution state. Read-only history and status require no provider tools. A missing capability calls for workstation_setup. Reports identify the probed rclone version. Phase 7 provisions rclone from the official distribution, all other dependencies and managed fstab entries. Back up fstab before adding missing entries, preserve compliant and unrelated entries, reject conflicts, validate and ensure repeated runs make no further changes.

### Credentials and recovery (OQ-P3-07)

Drive uses the gdrive remote in ~/.config/rclone/rclone.conf, with the bmcrypt name reserved. Use owner-only directories (0700) and files (0600). Crypt uses op CLI and the cli-access-only vault, item Backup-Manager-Crypt, fields password and password2. Provide the workstation service account through OP_SERVICE_ACCOUNT_TOKEN or ~/.config/1password/service-account-token. Never store credentials in YAML or arguments. Obscured values in rclone's child environment are sensitive. Protect the account from other processes running as the same user. Run trusted hooks only.

In Phases 7 and 8 keep a separate secure rclone.conf copy in 1Password. Restore through workstation_setup only when absent, with owner-only permissions. Never overwrite an existing local file automatically or commit one. Require operator approval, versioned storage, read-back validation and rollback for refresh after OAuth or configuration changes. Test recovery independently of LNX and the backup destinations.

### Integrity and retention (OQ-P3-03, OQ-P3-05 and OQ-P3-08)

Mirror propagates deletions. Copy permits extras. Both use rclone --links, so reserve the .rclonelink suffix and use rclone filter patterns against translated names. Verification uses check --download against the live source. Interrupted transfers can leave partial changes. A successful check alone cannot establish future source-independent tree integrity. Snapshot uses rclone listings and Python tar, then validates gzip and tar locally. Each UUID-suffixed UTC archive has a matching JSON manifest. Crypt encrypts both objects. Verification downloads plaintext through rclone for SHA-256 comparison. Historical retention reads manifests and listing metadata only. Incomplete pairs generate individual warnings. Use one writer per destination. Quiesce mutable sources with hooks.

Dry-run skips hooks, staging and deletion. It records rclone tree estimates and counts potentially expired snapshot pairs without validating their contents. It still uses credentials, lists destinations and writes execution records. Check reports for failures and limitations. Production recovery has not been demonstrated.


Restore requires native tree verification against the available backup, without a separate inventory. It cannot prove historical source integrity. Snapshot restore requires full SHA-256 verification. Retention cannot detect same-size historical corruption. Only a verified new archive and validated marker permit deletion. Zero retention or disabled verification suppresses it. Listings must be reliable and consistent before and after publication. The new pair is kept. Each inconsistent historical pair is preserved independently. A failed deletion can leave an orphan that requires manual review.

## Phase 4 restore commands

Use the shared interpreter. These examples assume a configured job named documents. Replace the illustrative timestamp with one printed by list. Omit --config to use config.yaml beside the scripts.

```sh
"$HOME/.venv/bin/python" restore.py list documents --config config.yaml
"$HOME/.venv/bin/python" restore.py run documents --from archive --latest --target ~/Recovered --dry-run
"$HOME/.venv/bin/python" restore.py run documents --from archive --date 2026-01-02 --target ~/Recovered
"$HOME/.venv/bin/python" restore.py run documents --from archive --date 20260102T030000000000Z --target ~/Recovered
"$HOME/.venv/bin/python" restore.py run documents --from archive --latest
```

The last command targets the original source. Review a dry run first. Explicit restore is available for disabled backup jobs too. With multiple destinations, specify --from. List emits one JSON object per destination without acquiring the operational lock. It inspects metadata and flags anomalies. Content verification happens only during restore.

- Omit the date for the latest valid snapshot or the current tree. Dates are UTC. A day with multiple candidates requires the full listed timestamp in --date. Resolve tied timestamps with --id and the exact listed stem. Dated snapshots can be selected even after switching to tree format. A tree has no date history. Keep formats separate. If snapshot files and tree data coexist, use an explicit date for a snapshot.
- Latest tries metadata-valid snapshots newest first. Invalid content is reported and skipped. A requested historical snapshot never falls back to another date. Transport, storage and space failures stop the run. A dry run may identify a candidate that later fails verification.
- Snapshots require private local space for the compressed archive and target space for its expanded files. Restore verifies SHA-256, gzip and tar structure, paths and links regardless of backup verification settings. It merges inspected members only. It restores ordinary modes and modification times on files and newly created directories. Existing directory metadata is not explicitly reset. Numeric ownership is attempted without escalation. SUID, SGID, ACLs and extended attributes are omitted. Links must resolve safely within the restore boundary. Sparse members and special files are rejected.
- Tree restore uses native rclone with --links. It reads through the available data before writing, copies without sync deletion and checks restored data with --download --one-way. This permits unrelated files. There is no independent historical proof. A consistent empty tree with a valid marker is a valid backup. Avoid changing either tree during restore.
- Target paths must be local and disjoint from backup storage, application state and credential directories. Alternate targets must also be separate from configured sources. An alternate mounted target requires an existing child below the matching fstab entry. Common mount roots require a declaration. Avoid nested mounts and bind aliases. A new unmounted target may be created.
- Overwriting requires a terminal and the exact answer YES before hooks or writes. There is no force option. A nonempty directory with only unrelated entries can be merged without confirmation. Unsafe type conflicts are rejected. Keep the target and storage quiescent. Command-boundary checks cannot exclude changes during rclone execution.
- Restore dry runs take the shared lock and create local execution records. They skip cleanup, pruning, transfer, content verification, hooks and confirmation. Tree conflict estimates use metadata. Snapshot contents are unknown until retrieval, so a nonempty target is marked as a possible overwrite.
- Use backup.py status and history for restore reports. Exit 4 means lock contention. A failed operation after writes begin can leave a partial target. Inspect the report and data before retrying. Post hooks are attempted after preparation begins, including on handled interruption. No rollback or automatic resume is provided.

### Phase 4 selection and recovery rules

**OQ-P4-01 and OQ-P4-02**. Copy the full id printed by list. For example, use `"$HOME/.venv/bin/python" restore.py run documents --from archive --id documents-20260102T030000000000Z-0123456789abcdef0123456789abcdef --dry-run`. Do not append .tgz. Choose exactly one destination and at most one selector. Only implicit or explicit --latest may skip corrupt candidates. Look for warnings on stderr, the selected ID and UTC timestamp, and rejected_candidates and fallback in the report. An unavailable remote stops the operation.

**OQ-P4-03**. TGZ restores numeric UID and GID when permitted, including container identities. Permission denial produces an ownership warning. Check these warnings before returning a workload to service. Existing merge directories retain their ownership and modes. No sudo or ID translation is used.

**OQ-P4-04 and OQ-P4-05**. Internal relative chains are supported. A safe dangling link is restored with a warning. Absolute links, cycles, escapes and uncertain resolution are rejected, including through existing target links. Repeated no-follow directory walks compare identities while limiting open handles. Keep both trees quiescent throughout recovery. Native tree file copies use individual rclone copyto operations in private sibling work directories under pinned target parents, followed by a downloaded one-way check. This trades more subprocesses for tighter write containment.

**OQ-P4-06**. For a tree at parent/data, reserve a sibling under parent named `.backup-manager-tree-` plus the lowercase SHA-256 of the basename data, without a newline. The logical file current.json uses the same crypt setting and keys as the data. Do not use this reserved prefix in configured paths or restore targets. The parent must allow creation of the sibling or an administrator must provide a writable, dedicated directory. The marker is never inside the sync path. Do not change encryption in place or share these directories with other writers.

A real backup removes and checks the old marker before changing tree data. After transfer and configured verification, it lists the resulting destination, including copy extras, and publishes and reads back the new marker. Counts include translated links and their logical sizes, excluding directories. Discovery reports the validated manifest. A valid zero-file tree preserves unrelated target data. Missing, invalid and inconsistent markers block tree recovery. For a legacy tree, retain a safe independent copy before running a new successful backup, especially when using mirror. Dry runs never establish a marker. File counts and total bytes cannot detect all content changes or independently prove historical integrity.

## Phase 5 safety checks

Reserve separate paths for application state, active YAML, the shared environment and credential stores. Validation rejects overlaps with those protected locations. Credential files must be private, singly linked and reached without redirection. Keep hooks trusted and run from a clean environment. Never pass secrets as hook parameters. Backup checks for undeclared fstab boundaries and nested mounts at runtime, including paths outside common mount directories.

Before updating a tree, the engine checks for snapshot names and inspects existing local destination entries. Native local transfers can change an external file through a hard link or an existing symlink. Resolve conflicting links manually, keep data and marker directories dedicated and quiescent, and never switch format or encryption in place. These checks cannot prevent replacement during a running subprocess. A failed tree transfer may already have changed data. Inspect the destination before retrying.

TGZ creation uses the restore archive safety checks. Unsafe links can prevent publication. Retention rechecks the listing and new manifest after scanning history when deletion is planned. Keep independent copies and investigate any reported corruption before the next purge. Historical retention does not remember earlier restore failures.

Both dry-run commands keep old execution records. A report publication failure returns a nonzero exit and prints the available outcome. Check stderr and the exit code even if a previous status report looks successful.

## Standalone OVH EU DNS snapshots

Add this optional top-level mapping alongside the required schedule and jobs.
For a dedicated configuration use `jobs: []`. Replace the example zone and
choose a separate private local root per zone.

```yaml
ovh:
  zone: example.org
  output: ~/ovh-dns-backups
  retention_days: 365
```

Use an ASCII zone name and an absolute or ~/ path with an existing trusted
parent. Keep the output outside Git, protected state, job sources, destinations
and mounted shares. Symlink components and common mount roots are refused.
Existing backup directories must belong to the caller with mode 0700.

Validate offline with `python backup.py validate`. After implementation review
and authorization, run `python backup.py --ovh` using the shared Python.
Both commands accept a trailing `--config PATH` and default to config.yaml
beside backup.py. The standalone option runs only this local export. It
does not accept a job, dry-run or another command. Ordinary runs, hooks,
install and scheduled jobs never select the module automatically.

Use the existing 1Password CLI service account setup. Grant read access to
`op://cli-access-only/OVH-DNS-BACKUP-API/{field}` for application_key,
application_secret and consumer_key. Keep values out of YAML and command
arguments. Only authorize GET on /domain/zone/{zone}/export, /record and
/record/* under that zone. The module reads no proxy settings. Up-to-date
system time is required for signing. Each of N + 4 HTTPS reads has a
15-second timeout and redirects are refused.

The shared lock, private logs, JSON history and execution record retention
apply. Exit codes are 0 for success, 1 for failure, 2 for invalid input and
4 for lock contention. Find the UTC snapshot name in the OVH job's
`namespace` field. Under `output/published/<timestamp>/`, run
`sha256sum --check SHA256SUMS` to verify zone.txt, records.json and
metadata.json. Files are plaintext mode 0600. The unsigned manifest detects
accidental changes. Repeated ID and export reads detect drift without
guaranteeing a transactional snapshot. Interrupted runs may leave private
.staging- directories. There is no remote transfer or restore.

OVH retention defaults to 365 days even for existing configurations. Set
a positive integer independently of job and log retention. Under the shared
lock, a verified publication triggers local cleanup for this zone only.
Age is measured in 24-hour days from UTC directory timestamps relative to
the new publication. The boundary, new snapshot and later timestamps stay.
Only exact private snapshots with matching contents and hashes qualify.
Unknown, damaged, linked and staging entries stay in place. Review logs
for skips and deletions. A cleanup error leaves the verified job successful
and marks the run PARTIAL (exit 1). Check the affected directory manually
if removal stopped partway through. Keep the output exclusive to this job.
