# Backup Manager — Functional & Technical Specification V1.0

## Scope and architecture
Generic Linux/Ubuntu backup and restore engine, initially for Home Assistant on LNX, later WPM and NAS disks. Python 3 orchestrates rclone via subprocess (argument arrays, no shell); YAML describes functional behavior; cron provides one common schedule. No daemon, polling, application-level parallelism, checkpoints or push notifications. Use fcntl.flock for exclusive operations. Run as standard user, no implicit sudo. Keep application-specific logic in hooks.

## Configuration
Private Git repository contains operational config.yaml and config.example.yaml, without secrets. rclone.conf is local and untracked, for connectivity/authentication. Credentials and common crypt password/password2 reside in 1Password, independently recoverable. Example values below are illustrative.

```yaml
schedule: '0 3 * * *'
log_retention_days: 30
defaults:
  crypt: true
  verify: true
  retention_days: 30
jobs:
  - name: homeassistant
    enabled: true
    source: ~/dev/homeassistant/config
    mode: snapshot
    format: tgz
    destinations:
      - name: nas
        dest: local
        path: /mnt/nas/backups/homeassistant
        required_mount: /mnt/nas
        crypt: true
      - name: cloud
        dest: gdrive
        path: Backups/LNX/homeassistant
        crypt: true
    exclude: ['*.log', '*.log.*', '__pycache__/**']
    pre_backup:
      - command: [docker, stop, homeassistant]
    post_backup:
      - command: [docker, start, homeassistant]
  - name: nas
    enabled: false
    source: /mnt/disk1
    required_mount: /mnt/disk1
    mode: mirror
    format: tree
    destinations:
      - name: disk2
        dest: local
        path: /mnt/disk2
        required_mount: /mnt/disk2
        crypt: false
```

Validate entire YAML before operational changes: syntax, duplicate keys/names, unknown fields, types, mandatory values, cron expression, modes/formats, destination types, hooks, retention, unsafe/overlapping paths. Aggregate errors, exit nonzero without changing data or crontab. Warnings may continue when safe (e.g. no enabled jobs). Job names unique globally, destination names unique within job. Paths explicit, no implicit job suffix. Source required_mount and destination required_mount must be checked for actual accessible expected mounts, not mere directory existence; fail closed before transfer, especially mirror. Prevent writes to underlying local directories if mounts are absent. SMB provisioning belongs to workstation_setup.

## Backup modes and formats
- mirror/tree: rclone sync, propagates deletions within explicit destination scope only.
- copy/tree: rclone copy, no propagated deletions, no history of overwritten files.
- snapshot/tgz: complete timestamped tar.gz archive, rclone copy.
Other combinations are invalid. Apply exclusions consistently; excluded existing destination files must not be implicitly deleted. Tree uses rclone --links; Unix permissions/ownership and timestamps are backend-dependent. TGZ preserves standard tar metadata and symlinks; restoration of ownership depends on privileges. No separate metadata engine.

## Execution
Process enabled jobs and destinations sequentially; failure of one does not prevent others. Generate TGZ once in private temporary directory after checking disk space; validate archive before transfer. No generic staging for tree. Hooks pre_backup/post_backup/pre_restore/post_restore are optional lists of command argument arrays, with configurable timeout (300 seconds default). Failed pre hook aborts job; attempt post cleanup whenever preparation began, including handled failures. For TGZ run post_backup after archive creation/validation and before network transfers, minimizing HA downtime; for tree cleanup follows transfers. Record hook failures. Never execute hooks during dry-run. Clean only owned residual temporary files at next operational run; no resume. Native rclone retries within a run allowed. No global rollback. Tree interruptions can leave partial updates; document limitation.

## Encryption and verification
Per-destination crypt defaults true. Dynamically resolve encrypted rclone remotes from logical dest/path and shared secrets, with content, filename and directory encryption. No manual crypt remote per destination, no custom crypto. Backup and restore share resolver. Protect local credential files and temporary plaintext, redact secrets from logs, errors and command diagnostics. Rclone obfuscation is not sufficient protection. Validate actual rclone capabilities before implementation.

Verify defaults true, overridable per job. TGZ always validate local archive; verify destination transfer when enabled. Each archive has an independently encrypted JSON manifest (job, timestamp, format, size, SHA-256, version), published only after successful transfer and configured verification. Missing/invalid manifest or checksum mismatch means invalid backup, report ERROR, exclude from restore, never automatically delete corrupted archives. Manifest is a candidate marker, not proof of integrity. Tree verification uses rclone check/cryptcheck or equivalent appropriate to backend and mode; copy permits extra destination files. Verification failure marks destination failed, blocks purge, preserves previous valid backups. Restore integrity verification mandatory regardless of backup verify setting. Establish how tree integrity is verified independently of original source before implementation; do not claim guarantees unsupported by backend.

## Retention
TGZ only; default 30 days, job override, zero disables. Tree does not inherit retention and explicit retention on tree is an error. Purge only after new successful verified backup on that destination, keep at least one valid backup, scope to job archives, never auto-delete corrupted archives. If verification disabled, no purge without successful verification. No tiered retention.

## Scheduling and concurrency
backup.py install validates then idempotently creates/updates only its own cron entry, preserves unrelated entries, uses absolute executable/config paths. One common schedule, reinstall on change. Shared exclusive lock for backup/restore; reject concurrent operations without waiting, log warning, automatic release on process termination. Read-only status/history remain available.

## Restore
List backups; select job, named destination, latest valid or historical TGZ by date (disambiguate multiple on same day), tree current version, original or alternate target. Restore from another compatible machine without LNX. Identify historical format independently of current format. Decrypt and verify before modifying target; safe archive extraction (no path traversal or escaping links). If overwriting existing data, display operation details and require exact interactive YES before hooks or target modification; reject noninteractive overwrite, no --force or bypass. Restore hooks optional. No implicit destructive deletion of unrelated target data. Dry-run reports plans, never executes hooks, creates archives, modifies data, purges or asks ACK; report limitations when hook-generated data unavailable.

## Reporting
Timestamped local log and JSON report per execution, including start/end/duration, overall SUCCESS/PARTIAL/FAILED, identifiable skipped/rejected runs, per-job/destination outcomes, transfer counts/bytes when available, hooks, verification, purges, warnings/errors. Pull via status/history. Log/report retention independent, 30 days default, zero disables, keep latest report; purge regardless of backup outcome. No secrets.

## CLI
backup.py validate | install | run [job] [--dry-run] | status | history
restore.py list JOB; restore.py run JOB [--latest | --date DATE] [--from NAME] [--target PATH] [--dry-run]. Resolve ambiguity explicitly. No force option.

## Deployment and acceptance
Standalone first; later workstation_setup provisions dependencies, repo, config, 1Password credentials, rclone authentication, SMB mounts and cron idempotently. cifs-utils already added by user. No workstation_setup edits during core implementation. Disaster recovery from another machine with repository, credentials and valid destination. Validate all gates in ROADMAP.md, including real encrypted backup and end-to-end restore. No completion claim until deployment and disaster recovery demonstrated.

## Implementation constraints
Raise ambiguous requirements rather than silently choosing behavior. Export report.md at repo root after every phase; never commit it. Operational YAML is tracked in private Git, secrets, rclone.conf, logs, reports and temporary files are not. Out of scope: per-job schedules, daemon, parallel jobs, push, custom crypto/transfer engine, resume, tree version history, advanced retention, GUI, additional providers, forced overwrite.
