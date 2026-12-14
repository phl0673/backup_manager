# Backup Manager

Phase 2 provides offline configuration validation on Linux with Python 3.10+ and PyYAML. Only validation is operational. The remaining commands shown by each script's help return 3 and print an implementation notice.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python backup.py validate --config config.example.yaml
.venv/bin/python -m unittest discover -v
```

Without `--config`, validation reads `config.yaml` next to the scripts. Use the example as a starting point for the private repository. Both sample jobs are disabled. Keep operational YAML secret-free, including hook arguments. Keep credentials and rclone.conf outside Git. Validation returns 0 even with warnings and 2 for invalid configuration or CLI use. It never runs hooks, checks live storage, installs cron entries or creates operational state.

## Configuration reference

Use one UTF-8 YAML mapping without explicit tags or merge keys. Unknown fields and duplicate keys are errors. Use true/false for booleans and plain decimal integers for counts. Quote numeric-looking names and arguments. Names start with an ASCII letter, digit or underscore and can also contain dots and hyphens thereafter.

- Require `schedule` and a list of `jobs`. Use five cron fields with wildcards, lists, ascending ranges, wildcard/range steps and optional three-letter month or weekday names. Sunday is 0 or 7. No macros or inline commands. An empty list or all-disabled jobs produces a warning.
- Optional `log_retention_days` defaults to 30. Optional `defaults` accepts `crypt` and `verify` (both true) and `retention_days` (30). Retention values are nonnegative. Zero disables the corresponding purge.
- Each job requires a globally unique `name`, `source`, `mode`, `format` and nonempty `destinations`. Allowed pairs are mirror/tree, copy/tree and snapshot/tgz. Optional `enabled` defaults to true. Jobs may override `verify`. Only TGZ inherits or accepts `retention_days`. Optional `exclude` is a list of patterns.
- Each destination requires a job-local unique `name`, `dest` (local or gdrive) and explicit `path`. It can override `crypt`. Drive paths are relative to the remote. Local paths are absolute or start with `~/`. Root, traversal, dot components and ambiguous separators are rejected. Sources may be shared. Destinations must be disjoint from all sources and other destinations on the same backend, including disabled jobs.
- For mounted local storage, specify the exact `required_mount` on the source job or destination. It must contain or equal the path and is mandatory under /mnt, /media and /run/media. Other mount locations cannot be inferred. Offline checks compare path components. The separate runtime preflight rejects symlink components, missing sources, absent declared mounts and inaccessible directories. Missing destination children require a writable existing ancestor. Mount paths alone cannot authenticate a device or share or prevent changes after preflight.
- Optional `pre_backup`, `post_backup`, `pre_restore` and `post_restore` each take a list of mappings such as `[{command: [example, arg], timeout: 60}]`. Commands are nonempty string arrays. Timeout is a positive integer in seconds, default 300. Phase 2 validates definitions only.

See SPECIFICATION.md and ROADMAP.md for later phases. No backup or recovery capability is available yet.
