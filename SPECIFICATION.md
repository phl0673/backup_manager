# Backup Manager — Functional & Technical Specification V1.0

## Scope and architecture
Generic Linux/Ubuntu backup and restore engine, initially for Home Assistant on LNX, later WPM and NAS disks. Python 3 orchestrates rclone via subprocess (argument arrays, no shell); YAML describes functional behavior; cron provides one common schedule. No daemon, polling, application-level parallelism, checkpoints or push notifications. Use fcntl.flock for exclusive operations. Run as standard user, no implicit sudo. Keep application-specific logic in hooks.

## Configuration
Commit only the sanitized template `config.example.yaml`. Never commit live operational configuration, including `config.yaml` or host-specific copies, even to a private repository. Keep operational YAML secret-free and owner-only (0600). Use a private local file or an external path supplied via `--config`. rclone.conf is local and untracked, for connectivity/authentication. Credentials and common crypt password/password2 reside in 1Password, independently recoverable. Example values below are illustrative.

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
    source: /mnt/disk1/data
    required_mount: /mnt/disk1
    mode: mirror
    format: tree
    destinations:
      - name: disk2
        dest: local
        path: /mnt/disk2/data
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

Verify defaults true, overridable per job. TGZ always validate local archive; verify destination transfer when enabled. Each archive has an independently encrypted JSON manifest (job, timestamp, format, size, SHA-256, version), published only after successful transfer and configured verification. A missing or invalid manifest or checksum mismatch invalidates a backup. Report ERROR on publication or restore, exclude from restore and never automatically delete known corrupted archives. Historical retention uses OQ-P3-08 warnings. Manifest is a candidate marker, not proof of integrity. Tree verification uses rclone check/cryptcheck or equivalent appropriate to backend and mode; copy permits extra destination files. Verification failure marks destination failed, blocks purge, preserves previous valid backups. Restore integrity verification mandatory regardless of backup verify setting. OQ-P3-03 defines the limits of independent verification.

## Retention
TGZ only; default 30 days, job override, zero disables. Tree does not inherit retention and explicit retention on tree is an error. Purge only after new successful verified backup on that destination, keep at least one valid backup, scope to job archives, never auto-delete corrupted archives. If verification disabled, no purge without successful verification. No tiered retention.

## Scheduling and concurrency
backup.py install validates then idempotently creates/updates only its own cron entry, preserves unrelated entries, uses absolute executable/config paths. One common schedule, reinstall on change. Shared exclusive lock for backup/restore; reject concurrent operations without waiting, log warning, automatic release on process termination. Read-only status/history remain available.

## Restore
List backups; select job, named destination, latest valid or historical TGZ by date, exact timestamp or unique filename stem, tree current version, original or alternate target. Restore from another compatible machine without LNX. Identify historical format independently of current format. Decrypt and verify before modifying target; safe archive extraction (no path traversal or escaping links). If overwriting existing data, display operation details and require exact interactive YES before hooks or target modification; reject noninteractive overwrite, no --force or bypass. Restore hooks optional. No implicit destructive deletion of unrelated target data. Dry-run reports plans, never executes hooks, creates archives, modifies data, purges or asks ACK; report limitations when hook-generated data unavailable.

## Reporting
Timestamped local log and JSON report per execution, including start/end/duration, overall SUCCESS/PARTIAL/FAILED, identifiable skipped/rejected runs, per-job/destination outcomes, transfer counts/bytes when available, hooks, verification, purges, warnings/errors. Pull via status/history. Log/report retention independent, 30 days default, zero disables, keep latest report; purge regardless of backup outcome. No secrets.

## CLI
backup.py validate | install | run [job] [--dry-run] | status | history
restore.py list JOB; restore.py run JOB [--latest | --date DATE | --id STEM] [--from NAME] [--target PATH] [--dry-run]. Resolve ambiguity explicitly. No force option.

## Deployment and acceptance
Standalone first; later workstation_setup provisions dependencies, repo, config, 1Password credentials, rclone authentication, SMB mounts and cron idempotently. cifs-utils already added by user. No workstation_setup edits during core implementation. Disaster recovery from another machine with repository, credentials and valid destination. Validate all gates in ROADMAP.md, including real encrypted backup and end-to-end restore. No completion claim until deployment and disaster recovery demonstrated.

## Implementation constraints
Raise ambiguous requirements rather than silently choosing behavior. Export report.md at repo root after every phase; never commit it. Operational YAML is tracked in private Git, secrets, rclone.conf, logs, reports and temporary files are not. Out of scope: per-job schedules, daemon, parallel jobs, push, custom crypto/transfer engine, resume, tree version history, advanced retention, GUI, additional providers, forced overwrite.

## Approved Phase 3 decisions

- **OQ-P3-01**. Use only /etc/fstab for expected mount identity. Require one supported exact declaration per required_mount. Compare Linux mountinfo target, type, filesystem root, device and mount ID with the declaration and open directory handles. Match disk identity by block device (resolve UUID uniquely) or match the exact CIFS server and share. Check accessibility and repeat identity checks around operations. Reject missing, ambiguous, unsupported, redirected or inconsistent storage. No YAML identity extensions. Backup Manager never manages filesystems, mounts, repairs or fstab. Phase 7 workstation_setup must back up fstab before changes, add only missing managed entries, keep compliant and unrelated entries, reject conflicts without overwriting, validate the result and converge idempotently.
- **OQ-P3-02**. Require an existing real directory strictly below every required mount for source, destination and Phase 4 restore. Reject roots and traversal in configuration and preflight, reject symlink components at runtime. Pin directories and use descriptor-relative child paths. A bare descriptor with --links can look empty. Changes inside a subprocess, nested or aliased mounts, stale server data, network loss and blocked I/O remain risks. A UNC name does not authenticate a server.
- **OQ-P3-03**. Use native rclone tree checks. No independent SHA-256 inventory or integrity database. Phase 4 must verify restored trees against the available backup. This cannot prove equality with a historical source.
- **OQ-P3-04**. Install validates configuration, fstab declarations and required tools before modifying the user crontab. Maintain one marked line with absolute shared Python, script and configuration paths. Reinstallation updates its schedule only when needed. Preserve comments, environment and unrelated jobs. Reject ambiguous ownership and surface read/write failures. Simulate in development. Activation belongs to Phase 6.
- **OQ-P3-05**. Validate each new local TGZ, compute SHA-256, transfer and, when enabled, compare destination bytes before manifest publication. Validate the published manifest. For historical retention inspect only listing and manifest metadata, including job, filename, timestamp, format, version, digest syntax, archive presence and size. Same-size corruption can escape detection. Never download historical archive content solely for retention. Phase 4 must check the full SHA-256 before restore.
- **OQ-P3-06**. Only workstation_setup provisions or upgrades system and Python dependencies. Phase 7 must provision official-distribution rclone and all prerequisites including the shared $HOME/.venv, requirements files, cron, mount utilities, op and configured hook tools. Check capabilities required by the command before operational side effects. Direct failures to workstation_setup. Report rclone version without pinning one.
- **OQ-P3-07**. Maintain an independent secure rclone.conf copy in 1Password, always outside Git. Phase 7 workstation_setup must restore only when absent with owner-only permissions. Never overwrite an existing local file automatically. Define an operator-approved, versioned refresh after OAuth or configuration changes, with private handling, read-back validation and rollback to the last good copy. Phase 8 must test recovery on a separate host without LNX or access to backup destinations, before testing data recovery.
- **OQ-P3-08**. Evaluate historical pairs independently per destination. Warn and preserve missing counterparts, invalid markers, mismatches and other inconsistent pairs while expiring unrelated eligible pairs. Require positive retention, a successfully verified new pair, complete reliable listing and continued mount safety. Keep the new pair and at least one valid backup. Stop on deletion failure. Partial deletion may leave a protected orphan.

## Approved Phase 4 decisions

- **OQ-P4-01**. List the exact archive stem as the snapshot ID. Accept one of --latest, --date (UTC day or existing full timestamp) and --id (exact stem without extension). Require one destination or explicit --from. Refuse missing, ambiguous or invalid selections. Keep the existing TGZ names and manifests without a catalog.
- **OQ-P4-02**. Only implicit or explicit latest may move past inconsistent or corrupt newer snapshots. Warn the operator, record rejected IDs and reasons, report fallback and display the selected identifier and timestamp before restore. Abort on access, authentication or transport failure and when no valid backup remains. An explicit date or ID never falls back.
- **OQ-P4-03**. Preserve ordinary TGZ modes, modification times, supported links and original numeric UID/GID where permitted. Warn when ownership cannot be applied. Strip SUID and SGID. No privilege escalation, identity mapping, ACLs or extended attributes. Native tree metadata depends on the backend.
- **OQ-P4-04**. Both formats support internal relative symlink chains and warn about safe internal dangling links. Resolve all components against incoming entries and existing target data. Reject absolute, escaping, circular or ambiguous links, writes through symlinks and unsafe hard links. Recheck around confirmation and hooks.
- **OQ-P4-05**. Keep descriptor usage bounded independently of directory count. Reopen through no-follow components, verify mount and directory identities, release handles promptly and clean up on failure or interruption. Never raise descriptor limits to make a restore work.
- **OQ-P4-06**. A current tree requires a per-destination version 1 success manifest containing job, UTC timestamp, format tree, file count and total logical bytes. Use the same encryption as the data. Reserve a sibling directory named .backup-manager-tree- followed by the lowercase SHA-256 of the destination basename in filesystem bytes. Its logical marker is current.json. Keep the configured data path unchanged. Check invalidation of the old marker before any data update. Fail closed if absence cannot be established. Publish only after transfer and configured verification, count the actual resulting tree including retained copy files, and read back and validate. No marker changes during simulation. Missing, invalid or inconsistent markers require warnings and restore refusal. Never adopt legacy trees automatically. A successful backup must establish the marker. Valid empty trees restore without deleting target files. Native verification remains mandatory. Aggregates cannot prove historical content integrity. No historical tree versions, per-file inventory, new database or custom encryption.
