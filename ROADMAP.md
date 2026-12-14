# Backup Manager — Roadmap V1.0

1. Specification & Architecture — decisions approved; consolidated baseline pending repository review.
2. Core Engine & Configuration — repository skeleton, CLI scaffolding, YAML validation, shared types, path/mount safety, locking, reporting foundations. QG1: invalid config has no operational side effects; test defaults, duplicate keys/names, unknown fields, cron, unsafe paths and mode/format combinations.
3. Backup Engine — hooks, archive creation, tree transfers, dynamic crypt, multiple destinations, verification, manifests, retention, dry-run, cron and reporting. QG2: modes, exclusions, independent failures, retention, hooks, dry-run. QG3: encrypted content/names, decryption, secret protection, temporary permissions and destination isolation.
4. Restore Engine — discovery, historical selection, named destinations, verification, safe extraction, target selection, interactive ACK, hooks and dry-run. QG5: latest/historical/tree restore, alternate target, integrity, reject noninteractive overwrite, compare restored originals.
5. Quality Gates & Security — full regression, integration and failure injection. QG4: missing source/destination mounts, disk space, transfer and verification failures, interruption, corruption, cleanup, concurrency and hook failures. Re-run QG1–QG5. No live destructive tests.
6. LNX / Home Assistant deployment — real encrypted backup and restore to alternate target, verify service restart before transfer, cron and monitoring. QG6 standalone install and cron idempotence, preserve unrelated entries.
7. Workstation_setup integration — separate approved change, dependencies, repository, credentials, mounts, rclone authentication, cron. Complete QG6 with redeployment and non-regression.
8. Disaster Recovery — QG7 recover config/credentials and restore from another compatible machine without original LNX. Document evidence and limitations.

Each phase requires review of report.md and explicit approval before advancing. Unit and integration tests plus real infrastructure evidence where applicable. No phase is passed merely because code exists. Definition of Done: all requirements and applicable gates pass, real encrypted backup and restoration demonstrated, deployment and disaster recovery validated, documentation complete.
