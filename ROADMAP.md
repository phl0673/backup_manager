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

## Approved dependencies between phases

- Phase 3 applies OQ-P3-01 and OQ-P3-02 mount identity and real child rules, OQ-P3-03 native verification, OQ-P3-04 simulated cron installation, OQ-P3-05 metadata-only historical checks, OQ-P3-06 capability checks and OQ-P3-08 isolated retention. OQ-P3-07 is a documented recovery requirement only.
- Phase 4 enforces OQ-P3-02 on mounted restore paths, OQ-P3-03 mandatory native comparison with the available tree (no historical proof) and OQ-P3-05 full snapshot SHA-256.
- Phase 6 activates cron and validates real schedules, preservation and idempotence under OQ-P3-04.
- Phase 7 workstation_setup owns OQ-P3-01 idempotent fstab provisioning with backup, conflict rejection, preservation and validation, OQ-P3-06 official rclone and all system and shared Python dependencies, and OQ-P3-07 1Password recovery of missing rclone.conf with owner-only access and controlled refresh. Never overwrite an existing configuration.
- Phase 8 proves OQ-P3-07 recovery independent of LNX and backup destinations, then validates disaster recovery.

## Phase 4 completion decisions

QG5 covers OQ-P4-01 exact snapshot IDs, OQ-P4-02 visible latest-only fallback, OQ-P4-03 numeric ownership and safe mode recovery, OQ-P4-04 internal link chains and dangling links with perimeter validation, and OQ-P4-05 bounded descriptors under a reduced limit. OQ-P4-06 adds the required backup-side invalidation, verified publication and restore-side validation of an encrypted-as-configured sibling tree marker. Exercise missing and inconsistent markers, valid empty trees, copy extras, failure isolation and interrupted updates under QG2 through QG5. Keep mandatory native tree verification. Subsequent infrastructure testing must check sibling permissions, provider consistency and mounted recovery before production use.
