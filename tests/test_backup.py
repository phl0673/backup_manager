import json
import os
import shutil
import signal
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from engine import backup, credentials, snapshot
from engine.cli import main
from engine.config import parse
from engine.runtime import Exit, exclusive_lock


class Fixture(unittest.TestCase):
    def setUp(self):
        if not getattr(self, "real_dependencies", False):
            probe = patch("engine.dependencies.check", return_value="rclone v0.0-test")
            probe.start()
            self.addCleanup(probe.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "state"
        self.root.mkdir()
        self.src = self.base / "src"
        self.dest = self.base / "dest"
        self.src.mkdir()
        self.dest.mkdir()
        self.snap = self.dest / "plain/snapshot_tgz/docs"
        self.mirror = self.dest / "plain/mirror_tree/docs"
        self.copied = self.dest / "plain/copy_tree/docs"
        (self.src / "sub").mkdir()
        (self.src / "sub/file").write_text("private contents")
        (self.src / "skip.log").touch()
        (self.src / "link").symlink_to("sub/file")
        self.config = parse(f"""schedule: '* * * * *'
defaults: {{crypt: false}}
jobs:
  - name: docs
    source: {self.src}
    mode: snapshot
    format: tgz
    exclude: ['*.log']
    destinations:
      - {{name: disk, dest: local, path: {self.dest}}}
""")
        self.job = self.config.jobs[0]
        self.disk = self.job.destinations[0]
        self.lock = self.base / "lock"
        self.output = StringIO()
        for context in (patch.multiple(backup, ROOT=self.root, LOCK=self.lock),
                        patch.dict(os.environ, HOME=str(self.base), OP_SERVICE_ACCOUNT_TOKEN="TEST_TOKEN"),
                        redirect_stdout(self.output)):
            context.__enter__()
            self.addCleanup(context.__exit__, None, None, None)

    def invoke(self, job=None, dry=False, expected=0, extra=()):
        code = backup.run(replace(self.config, jobs=(job or self.job, *extra)), None, dry)
        self.assertEqual(code, expected, self.output.getvalue())
        self.report = json.loads(backup.records()[0].read_text())
        self.result = self.report["jobs"][0]
        return next(iter(self.result["destinations"]), None)

    def tree(self, mode="mirror", **kwargs):
        return replace(self.job, format="tree", mode=mode, retention_days=None, **kwargs)

    def hook(self, script, timeout=5):
        from engine.models import Hook
        return Hook((sys.executable, "-c", script), timeout)


class Safety(Fixture):
    def test_invalid_cli(self):
        path = self.base / "bad"
        path.write_text("invalid")
        self.assertEqual(main(argv=["run", "--config", str(path)]), Exit.INVALID)
        self.assertFalse(self.lock.exists())
        self.assertEqual(backup.run(self.config, "missing", False), Exit.INVALID)
        self.assertEqual(backup.run(replace(self.config, jobs=(replace(self.job, source=self.root),)),
                                    None, False), Exit.INVALID)

    def test_busy_and_readonly(self):
        with exclusive_lock(self.lock):
            self.assertEqual(backup.run(self.config, None, False), Exit.BUSY)
        self.invoke(replace(self.job, enabled=False))
        for action in ("history", "status"):
            self.assertEqual(backup.show(action), Exit.OK)
        self.assertIn("rejected", self.output.getvalue())
        for path in backup.records() + backup.records("logs"):
            os.utime(path, (0, 0))
        backup.prune(0)
        self.assertEqual(len(backup.records()), 2)
        backup.prune(1)
        self.assertEqual(len(backup.records()), 1)

    def test_hook_failure_and_cleanup(self):
        for command in ("import sys; sys.exit(1)", "import time; time.sleep(5)"):
            hooks = dict(self.job.hooks, pre_backup=(self.hook(command, 1),),
                         post_backup=(self.hook("print('SENTINEL')"),))
            self.invoke(replace(self.job, hooks=hooks), expected=1)
            self.assertEqual(self.result["hooks"]["post_backup.1"], "SUCCESS")
        self.assertEqual(self.result["hooks"]["pre_backup.1"], "TIMEOUT")
        self.assertNotIn("SENTINEL", self.output.getvalue())

    def test_interrupt(self):
        hooks = dict(self.job.hooks, post_backup=(self.hook("pass"),))
        with patch.object(snapshot, "create", side_effect=lambda *a: os.kill(os.getpid(), signal.SIGTERM)):
            self.invoke(replace(self.job, hooks=hooks), expected=1)
        self.assertEqual(self.result["hooks"]["post_backup.1"], "SUCCESS")
        self.assertEqual(self.report["disposition"], "interrupted")
        self.assertFalse(list((self.root / "tmp").iterdir()))

    def test_missing_mount_and_change(self):
        with patch("engine.commands.process") as proc:
            self.invoke(self.tree(required_mount=self.src), expected=1)
            self.invoke(self.tree(destinations=(replace(self.disk, required_mount=self.dest),)), expected=1)
            with patch("engine.storage.mount_id", side_effect=[1, 1, 1, 2]):
                self.invoke(self.tree(), expected=1)
            proc.assert_not_called()

    def test_credential_boundary(self):
        with patch("engine.credentials.capture", return_value="SAME"):
            self.assertRaises(ValueError, credentials.passwords)
        with patch("engine.credentials.capture", side_effect=["one", "two", "aa", "bb"]) as read:
            self.assertEqual(credentials.passwords(), ("aa", "bb"))
            self.assertNotIn("one", read.call_args_list[2].args[0])
            self.assertNotIn("OP_SERVICE_ACCOUNT_TOKEN", read.call_args_list[2].args[1])
        os.environ.pop("OP_SERVICE_ACCOUNT_TOKEN")
        token = self.base / ".config/1password/service-account-token"
        token.parent.mkdir(parents=True, mode=0o700)
        token.write_text("FAKE")
        token.chmod(0o644)
        self.assertRaises(PermissionError, credentials.passwords)

    def test_low_space_and_residual(self):
        residual = backup.directory("tmp") / "snapshot-abcdefgh"
        residual.mkdir(mode=0o700)
        (residual / ".backup-manager").touch(mode=0o600)
        unrelated = residual.with_name("snapshot-ijklmnop")
        unrelated.mkdir(mode=0o700)
        with patch("engine.snapshot.Rclone.run", return_value=b"[]"), \
                patch("shutil.disk_usage") as usage:
            usage.return_value.free = 1
            self.invoke(expected=1)
        self.assertFalse(residual.exists())
        self.assertTrue(unrelated.exists())
        self.assertFalse(list(self.dest.iterdir()))


@unittest.skipUnless(shutil.which("rclone"), "requires real rclone")
class Local(Fixture):
    real_dependencies = True

    def test_tree(self):
        for mode in ("copy", "mirror"):
            self.invoke(self.tree(mode))
        for path in (self.mirror, self.copied):
            (path / "old").touch()
            (path / "skip.log").touch()
        (self.src / "new").touch()
        result = self.invoke(self.tree(), True)
        self.assertEqual(result["deletes"], 1)
        self.assertTrue(self.report["rclone_version"].startswith("rclone v"))
        self.assertFalse((self.mirror / "new").exists())
        self.invoke(self.tree("copy"))
        self.assertTrue((self.copied / "old").exists())
        self.invoke(self.tree())
        self.assertFalse((self.mirror / "old").exists())
        self.assertTrue((self.mirror / "skip.log").exists())
        self.assertTrue((self.mirror / "link").is_symlink())

    def test_snapshot(self):
        other = self.base / "new"
        flag = self.base / "done"
        hooks = dict(self.job.hooks, post_backup=(self.hook(
            f"from pathlib import Path; assert not list(Path('{self.dest}').iterdir()); Path('{flag}').touch()"),))
        job = replace(self.job, hooks=hooks, destinations=(self.disk, replace(self.disk, name="b", path=other)))
        self.invoke(job, True)
        self.assertFalse(flag.exists())
        self.assertFalse(other.exists())
        self.invoke(job)
        self.assertTrue(flag.exists())
        archive = next(self.snap.glob("*.tgz"))
        self.assertEqual(archive.read_bytes(), (other / "plain/snapshot_tgz/docs" / archive.name).read_bytes())
        with tarfile.open(archive) as tar:
            self.assertTrue(tar.getmember("link").issym())
            self.assertNotIn("skip.log", tar.getnames())
            self.assertIn("sub/file", tar.getnames())
        self.assertEqual(snapshot.digest(archive), json.loads(archive.with_suffix(".json").read_text())["sha256"])

    def test_encrypted(self):
        original = credentials.capture
        def fake_op(args, env, data=b""):
            if args[0] == "op":
                return "SYNTHETIC-" + args[-1].split("/")[-1]
            return original(args, env, data)
        with patch.object(credentials, "capture", fake_op):
            dest = replace(self.disk, crypt=True)
            self.invoke(replace(self.job, destinations=(dest,)))
            tree = replace(dest, path=self.dest / "tree-target")
            self.invoke(self.tree("copy", destinations=(tree,)))
        for item in self.dest.rglob("*"):
            self.assertNotIn(item.name, ("sub", "link", "file"))
            if item.is_file():
                self.assertTrue(item.read_bytes().startswith(b"RCLONE"))
        self.assertNotIn("SYNTHETIC", self.output.getvalue())

    def test_isolation(self):
        bad = replace(self.disk, name="bad", required_mount=self.dest)
        self.invoke(self.tree(destinations=(bad, self.disk)), expected=1,
                    extra=(replace(self.job, name="later", destinations=(replace(self.disk, path=self.base/"other"),)),))
        self.assertEqual(self.report["status"], "PARTIAL")
        self.assertEqual(self.report["jobs"][1]["status"], "SUCCESS")

    def test_retention(self):
        self.invoke()
        old = next(self.snap.glob("*.tgz"))
        stamp = "20010101T000000000000Z"
        archive = self.snap / ("docs-" + stamp + "-" + "a"*32 + ".tgz")
        old.rename(archive)
        marker = old.with_suffix(".json")
        data = json.loads(marker.read_text())
        data["timestamp"] = stamp
        marker.unlink()
        archive.with_suffix(".json").write_text(json.dumps(data))
        self.assertEqual(self.invoke(dry=True)["deletes"], 1)
        self.invoke(replace(self.job, retention_days=0))
        self.invoke(replace(self.job, verify=False))
        self.assertTrue(archive.exists())
        self.assertEqual(self.invoke()["purged"], 1)
        self.assertFalse(archive.exists())
        damaged = next(self.snap.glob("*.tgz"))
        damaged.write_bytes(b"bad")
        self.assertTrue(self.invoke()["warnings"])
        self.assertTrue(damaged.exists())
        damaged.unlink()
        self.assertTrue(self.invoke()["warnings"])
        self.assertTrue(damaged.with_suffix(".json").exists())

    def test_verification_failure(self):
        with patch("engine.snapshot.checksum", return_value="wrong"):
            result = self.invoke(expected=1)
        self.assertEqual(result["verification"], "FAILED")
        self.assertFalse(list(self.snap.glob("*.json")))


class Boundaries(Fixture):
    def test_external_output_and_transfer_failure(self):
        fake = self.base / "rclone"
        backup.tree.directory(self.mirror).mkdir(parents=True)
        self.mirror.mkdir()
        fake.write_text('#!/bin/sh\ncase "$1" in mkdir) exit 0;; lsjson) echo "[]"; exit 0;; esac\n'
                        "echo SENTINEL >&2\necho SENTINEL\nexit 9\n")
        fake.chmod(0o700)
        with patch.dict(os.environ, PATH=str(self.base)):
            result = self.invoke(self.tree(), expected=1)
        self.assertEqual(result["error"], "Tree transfer failed")
        for path in backup.records() + backup.records("logs"):
            self.assertNotIn("SENTINEL", path.read_text())

    def test_nested_report(self):
        report = backup.Report("backup")
        report.jobs.append(backup.Outcome("safe", "FAILED", hooks={"SENTINEL": "password=unsafe"},
                                          destinations=[backup.Outcome("disk", "FAILED", error="SENTINEL")]))
        raw = report.finish("FAILED", secrets=["SENTINEL"])
        self.assertNotIn("unsafe", raw)
        self.assertNotIn("SENTINEL", raw)

    def test_drive_resolution(self):
        from engine.commands import Rclone
        config = self.base / ".config/rclone/rclone.conf"
        config.parent.mkdir(parents=True, mode=0o700)
        config.touch(mode=0o600)
        dest = replace(self.disk, dest="gdrive", path=Path("photos/data"), crypt=True)
        with patch.object(credentials, "passwords", return_value=("one", "two")), \
                patch.object(Rclone, "run", return_value=b"gdrive: drive"):
            remote = Rclone(None, dest)
        self.assertEqual(remote.env["RCLONE_CONFIG_BMCRYPT_REMOTE"], "gdrive:photos/data")
        self.assertEqual(remote.file("x"), "bmcrypt:x")
        self.assertNotIn("OP_SERVICE_ACCOUNT_TOKEN", remote.env)

    def test_collision(self):
        from unittest.mock import Mock
        remote = Mock()
        remote.run.return_value = b'[{"IsDir":false,"Name":"old.tgz","Size":6}]'
        with self.assertRaises(FileExistsError):
            snapshot.publish(self.job, remote, None, (Path("old.tgz"), Path("old.json")))
        self.assertEqual(remote.run.call_count, 1)

    def test_post_failure_and_tree_verification(self):
        backup.tree.directory(self.mirror).mkdir(parents=True)
        self.mirror.mkdir()
        hooks = dict(self.job.hooks, post_backup=(self.hook("raise SystemExit(1)"), self.hook("pass")))
        def fail_check(action, *args, **kwargs):
            if action == "check":
                raise OSError()
            return b"[]"
        with patch("engine.commands.Rclone.run", side_effect=fail_check):
            result = self.invoke(self.tree(hooks=hooks), expected=1)
        self.assertEqual(result["verification"], "FAILED")
        self.assertEqual(self.result["hooks"]["post_backup.2"], "SUCCESS")
        self.assertEqual(self.result["error"], "Cleanup hook failed")

    def test_selected_job_cli(self):
        path = self.base / "config.yaml"
        path.write_text(f"""schedule: '0 3 * * *'
jobs:
  - name: first
    source: {self.src}
    mode: copy
    format: tree
    destinations: [{{name: a, dest: local, path: {self.dest}, crypt: false}}]
  - name: second
    source: {self.src}
    mode: copy
    format: tree
    destinations: [{{name: b, dest: local, path: {self.base}/other, crypt: false}}]
""")
        with patch("engine.commands.Rclone.run", return_value=b"[]") as command:
            self.assertEqual(main(argv=["run", "second", "--config", str(path), "--dry-run"]), 0)
        self.assertEqual([call.args[0] for call in command.call_args_list if call.args[0] != "lsjson"], ["copy"])
        self.assertEqual(json.loads(self.output.getvalue())["jobs"][0]["name"], "second")

    def test_change_during_operation(self):
        from engine.storage import Guard
        with Guard() as guard:
            guard.bind(self.src)
            self.src.rename(self.base / "original")
            self.src.mkdir()
            self.assertRaises(OSError, guard.check)

    def test_unsafe_staging(self):
        (self.root / "tmp").symlink_to(self.dest)
        self.assertEqual(backup.run(self.config, None, False), Exit.FAILED)
        self.assertEqual(json.loads(backup.records()[0].read_text())["disposition"], "aborted")

    def test_invalid_archive(self):
        path = self.base / "invalid.tgz"
        with tarfile.open(path, "w:gz") as archive:
            archive.add(self.src, arcname="unexpected")
        self.assertRaises(ValueError, snapshot.validate, path)

    def test_hook_start_error(self):
        from engine.models import Hook
        hooks = dict(self.job.hooks, pre_backup=(Hook((str(self.base / "absent"),), 1),))
        self.invoke(replace(self.job, hooks=hooks), expected=1)
        self.assertEqual(self.result["hooks"]["pre_backup.1"], "FAILED")

    @unittest.skipUnless(shutil.which("rclone"), "requires real rclone")
    def test_drive_wrong_type_offline(self):
        from engine.commands import Rclone
        from engine.storage import Guard
        config = self.base / ".config/rclone/rclone.conf"
        config.parent.mkdir(parents=True, mode=0o700)
        config.write_text("[gdrive]\ntype = local\n")
        config.chmod(0o600)
        dest = replace(self.disk, dest="gdrive", path=Path("data"))
        with Guard() as guard:
            self.assertRaises(ValueError, Rclone, guard, dest)
            config.write_text("[gdrive]\ntype = drive\n")
            self.assertEqual(Rclone(guard, dest).root, "gdrive:data")

    def test_private_stage_and_fallback_token(self):
        with backup.staging() as stage:
            self.assertEqual(stage.stat().st_mode & 0o777, 0o700)
        self.assertFalse(stage.exists())
        os.environ.pop("OP_SERVICE_ACCOUNT_TOKEN")
        token = self.base / ".config/1password/service-account-token"
        token.parent.mkdir(parents=True, mode=0o700)
        token.touch(mode=0o600)
        token.write_text("invalid token")
        self.assertRaises(ValueError, credentials.passwords)
        token.write_text("SYNTHETIC\n")
        with patch.object(credentials, "capture", side_effect=["one", "two", "aa", "bb"]) as read:
            self.assertEqual(credentials.passwords(), ("aa", "bb"))
            self.assertEqual(read.call_args_list[0].args[1]["OP_SERVICE_ACCOUNT_TOKEN"], "SYNTHETIC")

    def test_duplicate_remote_and_invalid_hash(self):
        from unittest.mock import Mock
        remote = Mock()
        remote.run.return_value = b'[{"IsDir":false,"Name":"x","Size":6},{"IsDir":false,"Name":"x","Size":7}]'
        self.assertRaises(ValueError, snapshot.listing, remote)
        remote.run.return_value = b"bad  x"
        self.assertRaises(ValueError, snapshot.checksum, remote, "x")

    def test_tree_preparation_and_cleanup_order(self):
        backup.tree.directory(self.mirror).mkdir(parents=True)
        self.mirror.mkdir()
        flag = self.base / "ready"
        hooks = dict(self.job.hooks,
                     pre_backup=(self.hook(f"from pathlib import Path; Path('{flag}').touch()"),),
                     post_backup=(self.hook(f"from pathlib import Path; Path('{flag}').unlink()"),))
        def check(*args, **kwargs):
            self.assertTrue(flag.exists())
            return b"[]"
        with patch("engine.tree.publish"), patch("engine.tree.invalidate"), patch("engine.commands.Rclone.run", side_effect=check) as command:
            self.invoke(self.tree(hooks=hooks))
            self.assertIn("sync", [call.args[0] for call in command.call_args_list])
        self.assertFalse(flag.exists())
