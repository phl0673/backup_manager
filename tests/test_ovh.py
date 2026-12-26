import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from engine import backup, cli, config
from engine.services import ovh as dns


ZONE = "example.org"
NATIVE = "$TTL 3600\n@ IN SOA ns.example.org. admin.example.org. (1 2 3 4 5)\n"
KEYS = {"OVH_BACKUP_" + key: "synthetic-" + key
        for key in ("APPLICATION_KEY", "APPLICATION_SECRET", "CONSUMER_KEY")}


class BackupTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "backup"
        self.log = io.StringIO()
        stack.enter_context(contextlib.redirect_stdout(self.log))
        stack.enter_context(contextlib.redirect_stderr(self.log))
        stack.enter_context(patch.dict(os.environ, {"OP_SERVICE_ACCOUNT_TOKEN": "synthetic-token"}, clear=True))
        state = self.root.parent / "manager"
        state.mkdir()
        self.state = state
        stack.enter_context(patch.multiple(backup, ROOT=state, LOCK=state / "lock"))
        stack.enter_context(patch.object(dns.dependencies, "probe", return_value="--no-newline"))
        self.capture = stack.enter_context(patch.object(dns.credentials, "capture"))
        self.capture.side_effect = lambda cmd, env: KEYS["OVH_BACKUP_" + cmd[-1].split("/")[-1].upper()]
        self.path = state / "config.yaml"
        self.base = """schedule: '0 3 * * *'
jobs:
  - name: regular
    enabled: true
    mode: snapshot
    format: tgz
    source: /srv/documents
    destinations:
      - {name: disk, dest: local, path: /srv/archive}
"""
        self.path.write_text(self.base + f"ovh: {{zone: Example.ORG., output: {self.root}}}")
        self.rows = [dict(id=i, zone=ZONE, ttl=None, fieldType=kind,
                          subDomain=None, target="sample", extra="é")
                     for i, kind in enumerate(("MX", "TXT", "AAAA"), 1)]
        self.responses = [NATIVE, [3, 1, 2], *self.rows, [1, 2, 3], NATIVE]
        self.original_request = dns.Zone.get
        self.request = stack.enter_context(patch.object(dns.Zone, "get", autospec=True))
        self.request.side_effect = self.responses

    def execute(self):
        return cli.main(argv=["--ovh", "--config", str(self.path)])

    def test_artifacts(self):
        self.assertEqual(self.execute(), 0, self.log.getvalue())
        paths = []
        for call in self.request.call_args_list:
            client, path = call.args
            self.assertEqual(client.domain, ZONE)
            paths.append(path)
        self.assertEqual(paths, ["/export", "/record", "/record/1", "/record/2",
                                 "/record/3", "/record", "/export"])
        folder, = (self.root / "published").iterdir()
        self.assertRegex(folder.name, r"^\d{8}T\d{12}Z$")
        self.assertEqual((folder / "zone.txt").read_text(), NATIVE)
        self.assertEqual(json.loads((folder / "records.json").read_text()), self.rows)
        meta = json.loads((folder / "metadata.json").read_text())
        self.assertEqual((meta["zone"], meta["record_count"]), (ZONE, 3))
        self.assertTrue(meta["timestamp_utc"].endswith("Z"))
        for directory in (self.root, folder.parent, folder):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        for file in folder.iterdir():
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("synthetic-", file.read_text())
        lines = (folder / "SHA256SUMS").read_text().splitlines()
        self.assertEqual(len(lines), 3)
        for line in lines:
            digest, name = line.split()
            self.assertEqual(digest, hashlib.sha256((folder / name).read_bytes()).hexdigest())

    def test_invalid_inputs(self):
        for name in ("bad/zone.org", "a..org", "a.org?x", "a.org\n", "localhost"):
            with self.assertRaises(ValueError):
                dns.zone_name(name)
        for index, bad in [(0, ""), (0, {}), (1, []), (1, [1, 1]), (1, [True]),
                           (2, {}), (2, dict(self.rows[0], zone="else.org")),
                           (2, dict(self.rows[0], id=2)), (5, [3]), (6, NATIVE+";changed")]:
            with self.subTest(index=index, bad=bad):
                responses = self.responses.copy()
                responses[index] = bad
                self.request.side_effect = responses
                self.assertEqual(self.execute(), 1)
                self.assertFalse(list((self.root / "published").iterdir()))

    def test_failures_private(self):
        for error in (RuntimeError("synthetic-secret"), ValueError("synthetic-secret")):
            self.request.side_effect = error
            self.assertEqual(self.execute(), 1)
        self.rows[0]["target"] = KEYS["OVH_BACKUP_APPLICATION_SECRET"]
        self.request.side_effect = self.responses
        self.assertEqual(self.execute(), 1)
        self.assertNotIn("synthetic-", self.log.getvalue())
        self.assertFalse(list((self.root / "published").iterdir()))

    def test_proxy_credentials_never_used(self):
        for name, value in KEYS.items():
            os.environ[name.replace("BACKUP_", "")] = value
        self.assertEqual(self.execute(), 1)
        for name in KEYS:
            del os.environ[name.replace("BACKUP_", "")]
        self.capture.side_effect = None
        self.capture.return_value = ""
        self.assertEqual(self.execute(), 1)
        self.request.assert_not_called()

    def test_unsafe_storage(self):
        self.root.mkdir()
        self.root.chmod(0o755)
        self.assertEqual(self.execute(), 1)
        self.root.chmod(0o700)
        (self.root / "published").symlink_to(self.root)
        self.assertEqual(self.execute(), 1)
        self.request.assert_not_called()

    def test_atomic_failure(self):
        self.assertEqual(self.execute(), 0)
        original = list((self.root / "published").iterdir())
        for operation in ("os.fsync", "pathlib.Path.rename"):
            self.request.side_effect = self.responses
            with patch(operation, side_effect=OSError("synthetic-secret")):
                self.assertEqual(self.execute(), 1)
            self.assertEqual(list((self.root / "published").iterdir()), original)
            self.assertEqual(list(self.root.iterdir()), [self.root / "published"])
        self.assertNotIn("synthetic-", self.log.getvalue())

    def test_existing_signer_offline(self):
        # Exercise the real transport up to the HTTPS boundary.
        with patch("urllib.request.build_opener") as build, \
                patch.object(dns.Zone, "get", self.original_request):
            response = build.return_value.open.return_value.__enter__.return_value
            response.read.side_effect = [json.dumps(v).encode() for v in self.responses]
            self.assertEqual(self.execute(), 0, self.log.getvalue())
            self.assertEqual(build.return_value.open.call_count, 7)
            for call in build.return_value.open.call_args_list:
                req, = call.args
                self.assertEqual(req.get_method(), "GET")
                self.assertTrue(req.full_url.startswith(
                    "https://eu.api.ovh.com/1.0/domain/zone/example.org/"))
                self.assertTrue(req.get_header("X-ovh-signature").startswith("$1$"))
                self.assertIsNone(req.data)
                stamp = req.get_header("X-ovh-timestamp")
                signed = "+".join((KEYS["OVH_BACKUP_APPLICATION_SECRET"],
                                   KEYS["OVH_BACKUP_CONSUMER_KEY"], "GET", req.full_url, "", stamp))
                self.assertEqual(req.get_header("X-ovh-signature"),
                                 "$1$" + hashlib.sha1(signed.encode()).hexdigest())
                self.assertEqual(call.kwargs["timeout"], 15)

    def test_isolation(self):
        with patch.object(backup, "jobs") as jobs, patch.object(backup, "cleanup") as cleanup,                 patch.object(dns.dependencies, "check") as check:
            self.assertEqual(self.execute(), 0)
            for func in (jobs, cleanup, check):
                func.assert_not_called()
        self.assertEqual([call.args[0] for call in self.capture.call_args_list], [
            ["op", "read", "--no-newline", "op://cli-access-only/OVH-DNS-BACKUP-API/" + field]
            for field in ("application_key", "application_secret", "consumer_key")])
        self.assertEqual(json.loads(self.log.getvalue())["operation"], "ovh")
        with patch.object(backup, "run", return_value=0) as run:
            self.assertEqual(cli.main(argv=["run", "regular", "--config", str(self.path)]), 0)
            self.assertEqual(run.call_args.args[0].jobs, config.parse(self.base).jobs)
            self.assertEqual(run.call_args.args[1:], ("regular", False))
        self.assertEqual(self.capture.call_count, 3)

    def test_validation(self):
        for value in ("null", "{}", "{zone: x.org, output: relative}",
                      "{zone: x.org, output: /srv/archive}",
                      "{zone: x.org, output: /srv/documents/sub}",
                      "{zone: x.org, output: /mnt/backup}",
                      "{zone: bad, output: /srv/out}", "{zone: x.org, output: /srv/out, key: synthetic-value}",
                      "{zone: x.org, output: /srv/out, output: /srv/out}",
                      f"{{zone: x.org, output: {self.state}}}"):
            with self.subTest(value=value):
                self.path.write_text(self.base + "ovh: " + value)
                self.assertEqual(self.execute(), 2)
        self.path.write_text(self.base)
        self.assertEqual(self.execute(), 2)
        for restore, args in [(False, ["--ovh", "run"]), (False, ["run", "--ovh"]),
                              (False, ["--ovh", "--dry-run"]), (True, ["--ovh"])]:
            with self.assertRaises(SystemExit) as exc:
                cli.main(restore, args)
            self.assertEqual(exc.exception.code, 2)
        self.capture.assert_not_called()
        self.assertNotIn("synthetic-", self.log.getvalue())

    def test_read_only(self):
        self.assertIsNone(dns.NoRedirect().redirect_request(None))
        with patch.object(dns.Zone, "get", self.original_request):
            with self.assertRaises(dns.BackupError):
                dns.Zone(ZONE, {}).get("/refresh")
            with patch("urllib.request.build_opener", side_effect=ValueError("synthetic-secret")):
                self.assertEqual(self.execute(), 1)
        self.capture.side_effect = RuntimeError("synthetic-secret")
        self.assertEqual(self.execute(), 1)
        for file in [*backup.records(), *backup.records("logs")]:
            self.assertNotIn("synthetic-", file.read_text())
        self.assertNotIn("synthetic-", self.log.getvalue())

    def test_staged_corruption(self):
        with patch.object(Path, "read_bytes", return_value=b"damaged"):
            self.assertEqual(self.execute(), 1)
        self.assertFalse(list((self.root / "published").iterdir()))

    def seed(self, days, micros=0):
        from datetime import timedelta
        when = self.now - timedelta(days=days, microseconds=micros)
        folder = self.root / "published" / when.strftime(dns.STAMP)
        folder.mkdir(parents=True, mode=0o700)
        for directory in (self.root, folder.parent):
            directory.chmod(0o700)
        for name, data in dns.artifacts(ZONE, when, NATIVE, self.rows).items():
            (folder / name).write_bytes(data)
            (folder / name).chmod(0o600)
        return folder

    now = dns.datetime(2028, 3, 1, 0, 0, 0, 123456, tzinfo=dns.timezone.utc)

    def publish(self, code=0):
        with patch.object(dns, "publication_time", return_value=self.now):
            self.assertEqual(self.execute(), code, self.log.getvalue())
        return json.loads(self.log.getvalue())

    def test_retention_config(self):
        text = self.path.read_text()
        self.assertEqual(config.parse(text).ovh.retention_days, 365)
        for value in (1, 90, 10000000000):
            candidate = text[:-1] + f", retention_days: {value}}}"
            self.assertEqual(config.parse(candidate).ovh.retention_days, value)
        for value in ("0", "-1", "true", "false", "null", "1.5", "'3'", "[]", "{}"):
            with self.subTest(value=value), self.assertRaises(config.ConfigError):
                config.parse(text[:-1] + f", retention_days: {value}}}")

    def test_retention_utc_boundary(self):
        expired = self.seed(365, 1)
        boundary = self.seed(365)
        recent = self.seed(365, -1)
        latest = self.seed(-5)
        os.utime(recent, (1, 1))
        os.utime(expired, (2000000000, 2000000000))
        job = self.publish()["jobs"][0]
        self.assertEqual(job["purged"], 1)
        self.assertFalse(expired.exists())
        self.assertEqual({p.name for p in recent.parent.iterdir()},
                         {boundary.name, recent.name, latest.name, "20280301T000000123456Z"})
        log = next(iter(backup.records("logs"))).read_text()
        self.assertIn("deleted " + expired.name, log)
        self.assertIn("skipped " + boundary.name, log)

    def test_custom_retention(self):
        self.path.write_text(self.path.read_text()[:-1] + ", retention_days: 1}")
        expired = self.seed(1, 1)
        kept = self.seed(1)
        self.publish()
        self.assertFalse(expired.exists())
        self.assertTrue(kept.exists())

    def test_skip_unrecognized_and_links(self):
        outside = self.seed(400)
        link = outside.parent / "20200101T010000000000Z"
        moved = self.root / "outside"
        outside.rename(moved)
        link.symlink_to(moved)
        nested = self.seed(401) / "zone.txt"
        nested.unlink()
        nested.symlink_to(moved / "zone.txt")
        extra = self.seed(402) / "extra"
        extra.touch()
        invalid = link.parent / "20230230T000000000000Z"
        stage = link.parent / ".staging-private"
        for path in (invalid, stage, self.root / ".staging-other"):
            path.mkdir()
        plain = link.parent / "20190101T000000000000Z"
        plain.touch()
        bad = self.seed(403) / "SHA256SUMS"
        bad.write_bytes(b"bad")
        self.assertEqual(self.publish()["jobs"][0]["purged"], 0)
        self.assertTrue(link.is_symlink() and nested.is_symlink())
        self.assertEqual((moved / "zone.txt").read_text(), NATIVE)
        for path in (extra, invalid, stage, plain, bad, self.root / ".staging-other"):
            self.assertTrue(path.exists())

    def test_malformed_snapshot_contents(self):
        for i, rows in enumerate(([], [None], [self.rows[1], self.rows[0]],
                                  [dict(self.rows[0], zone="other.org")])):
            (self.seed(400+i) / "records.json").write_text(json.dumps(rows))
        (self.seed(410) / "metadata.json").write_text("{}")
        (self.seed(411) / "zone.txt").write_text("invalid")
        self.assertEqual(self.publish()["jobs"][0]["purged"], 0)

    def test_failed_collection_blocks_retention(self):
        old = self.seed(400)
        self.request.side_effect = OSError()
        with patch.object(dns, "retain") as retain:
            self.publish(1)
            retain.assert_not_called()
        self.assertTrue(old.exists())

    def test_failed_readback_blocks_retention(self):
        old = self.seed(400)
        with patch.object(dns, "read_artifacts", return_value={}), patch.object(dns, "retain") as retain:
            self.publish(1)
            retain.assert_not_called()
        self.assertTrue(old.exists())

    def test_retention_unlink_failure(self):
        old = self.seed(400)
        real = os.unlink

        def fail(name, **kwargs):
            if name == "zone.txt":
                raise PermissionError("synthetic-secret")
            return real(name, **kwargs)

        with patch("os.unlink", side_effect=fail):
            result = self.publish(1)
        job = result["jobs"][0]
        self.assertEqual((result["status"], job["status"], job["purged"]), ("PARTIAL", "SUCCESS", 0))
        self.assertIn(old.name, result["errors"][0])
        self.assertTrue((old / "zone.txt").exists())
        self.assertTrue((old.parent / job["namespace"] / "SHA256SUMS").is_file())
        log = next(iter(backup.records("logs"))).read_text()
        self.assertIn("retention failed", log)
        self.assertNotIn("synthetic-secret", log)

    def test_retention_scan_failure(self):
        with patch.object(dns, "retain", side_effect=OSError()):
            result = self.publish(1)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertIn("retention failed", result["errors"][0])

    def test_retention_lock(self):
        old = self.seed(400)
        with backup.exclusive_lock(backup.LOCK), patch.object(dns, "retain") as retain:
            self.assertEqual(self.execute(), 4)
            retain.assert_not_called()
        self.capture.assert_not_called()
        self.assertTrue(old.exists())

    def test_retention_collision(self):
        old = self.seed(400)
        collision = self.seed(0)
        with patch.object(dns, "retain") as retain:
            self.publish(1)
            retain.assert_not_called()
        self.assertTrue(old.exists() and collision.exists())

    def test_retention_identity_change(self):
        old = self.seed(400)
        same = os.path.samestat
        def changed(left, right):
            return left.st_ino != old.stat().st_ino and same(left, right)
        with patch("os.path.samestat", side_effect=changed):
            result = self.publish(1)
        self.assertIn(old.name, result["errors"][0])
        self.assertEqual(len(list(old.iterdir())), 4)

    def test_retention_mount_boundaries(self):
        old = self.seed(400)
        mount_id = dns.storage.mount_id
        for path, code in ((old, 0), (old / "zone.txt", 1), (old.parent, 1)):
            with self.subTest(path=path):
                def different_mount(fd):
                    return -1 if os.fstat(fd).st_ino == path.stat().st_ino else mount_id(fd)
                self.request.side_effect = self.responses
                self.log.seek(0)
                self.log.truncate()
                self.now = self.now.replace(microsecond=self.now.microsecond+1)
                with patch.object(dns.storage, "mount_id", side_effect=different_mount):
                    result = self.publish(code)
                self.assertEqual(result["jobs"][0]["purged"], 0)
                self.assertEqual(len(list(old.iterdir())), 4)
