"""Phase 5 regressions. All data, secrets, mount declarations and tools are isolated."""
import os
import shutil
from dataclasses import replace
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from engine import backup, credentials, recovery, snapshot, tree
from engine.cli import main
from engine.commands import Rclone
from tests.test_restore import RestoreFixture


class Faults(RestoreFixture):
    def test_protected_paths_before_operations(self):
        for path in (self.base / ".config", self.base / ".venv/bin", self.base / ".ssh"):
            job = self.tree(destinations=(replace(self.disk, path=path),))
            self.assertEqual(backup.run(replace(self.config, jobs=(job,)), None, False), 2)
        self.path = self.dest / "config.yaml"
        with patch("engine.config.load", return_value=self.config):
            for action in ("validate", "run"):
                self.assertEqual(main(argv=[action, "--config", str(self.path)]), 2)
        self.assertFalse(self.lock.exists())
        self.assertFalse(backup.records())

    def test_shared_and_redirected_token(self):
        os.environ.pop("OP_SERVICE_ACCOUNT_TOKEN")
        path = self.base / ".config/1password/service-account-token"
        path.parent.mkdir(parents=True, mode=0o700)
        path.touch(mode=0o600)
        path.write_text("TEST_VALUE")
        other = self.base / "other"
        os.link(path, other)
        with patch.object(credentials, "capture") as read:
            self.assertRaises(PermissionError, credentials.passwords)
            other.unlink()
            path.parents[1].rename(other)
            path.parents[1].symlink_to(other)
            self.assertRaises(PermissionError, credentials.passwords)
            read.assert_not_called()

    def test_missing_custom_and_nested_mount(self):
        keep = self.dest / "keep"
        keep.touch()
        self.tab.write_text(f"//nas/share {self.src} cifs defaults\n")
        info = self.base / "info"
        with patch.object(Rclone, "run") as run:
            self.invoke(self.tree(), expected=1)
            self.tab.write_text("")
            with patch("engine.mounts.MOUNTINFO", info):
                for line in (f"2 1 8:1 / {self.dest}/child rw - ext4 /dev/x rw", "incomplete"):
                    info.write_text(line)
                    self.invoke(self.tree(), expected=1)
            run.assert_not_called()
        self.assertTrue(keep.exists())

    def test_nested_staging_mount(self):
        residual = backup.directory("tmp") / "snapshot-abcdefgh"
        residual.mkdir(mode=0o700)
        (residual / ".backup-manager").touch(mode=0o600)
        info = self.base / "info"
        info.write_text(f"2 1 8:1 / {residual}/nested rw - ext4 /dev/x rw")
        with patch("engine.mounts.MOUNTINFO", info):
            self.assertRaises(OSError, backup.cleanup)
        self.assertTrue(residual.is_dir())

    def test_auth_failure_containment(self):
        dest = replace(self.disk, crypt=True)
        with patch.object(credentials, "capture", side_effect=OSError("TEST_TOKEN")):
            self.invoke(self.tree(destinations=(dest,)), expected=1)
        self.assertFalse(list(self.dest.iterdir()))
        for path in backup.records() + backup.records("logs"):
            self.assertNotIn("TEST_TOKEN", path.read_text())

    def test_malformed_snapshot_listing_and_changed_file_size(self):
        for raw in ("{}", '[{"Path":"sub/file","IsDir":false,"Size":1}]',
                    '[{"Path":"sub","Path":"sub","IsDir":true,"Size":-1}]'):
            with patch.object(Rclone, "run", return_value=raw) as cmd:
                self.invoke(expected=1)
                self.assertEqual(cmd.call_count, 1)
        self.assertFalse(list(self.dest.iterdir()))

    def test_listing_disagrees_before_hooks(self):
        self.mirror.mkdir(parents=True)
        marker = dict(timestamp="20240101T000000000000Z", files=1, bytes=7)
        with patch.object(tree, "read", return_value=marker), patch.object(
                Rclone, "run", return_value=b"[]"), patch("engine.restore.hooks") as hooks:
            result = self.cli(job=self.tree(), expected=1)
            self.assertIn("changed", result["error"])
            hooks.assert_not_called()
        self.assertFalse(self.target.exists())

    def test_in_place_change_after_confirmation(self):
        self.target.write_bytes(b"confirmed")
        info = self.target.stat()
        confirmed = info.st_dev, info.st_ino, info.st_ctime_ns
        os.utime(self.target, (1, 1))
        self.target.write_bytes(b"other writer")
        self.assertRaises(recovery.Rejected, recovery.publish_leaf, self.path, self.target, confirmed)
        self.assertEqual(self.target.read_bytes(), b"other writer")

    def test_report_publication_failure(self):
        with patch("engine.backup.os.replace", side_effect=OSError("TEST_TOKEN")), patch.object(
                Rclone, "run", return_value=b"[]"):
            self.assertEqual(backup.run(self.config, None, True), 1)
        self.assertNotIn("TEST_TOKEN", self.output.getvalue())
        self.assertIn("publication failed", self.output.getvalue())
        self.assertFalse(list((self.root / "reports").iterdir()))

    def test_dry_runs_do_not_prune(self):
        job = replace(self.job, enabled=False)
        self.invoke(job)
        previous = backup.records()[0]
        os.utime(previous, (0, 0))
        self.invoke(job, dry=True)
        self.assertTrue(previous.exists())
        with patch.object(backup, "prune", side_effect=OSError("SENTINEL")):
            self.invoke(job, expected=1)
        self.assertEqual(self.report["status"], "PARTIAL")
        self.assertIn("retention failed", self.report["errors"][0])
        self.assertNotIn("SENTINEL", self.output.getvalue())


@skipUnless(shutil.which("rclone"), "requires real rclone")
class Local(RestoreFixture):
    def test_destination_inode_aliases(self):
        outside = self.base / "outside"
        outside.write_bytes(b"unrelated")
        for mode, path in (("mirror", self.mirror), ("copy", self.copied)):
            self.invoke(self.tree(mode))
            marker = tree.directory(path) / tree.MARKER
            previous = marker.read_bytes()
            leaf = path / "sub/file"
            for link in (os.link, os.symlink):
                leaf.unlink()
                link(outside, leaf)
                result = self.invoke(self.tree(mode), expected=1)
                self.assertIn("Unsafe", result["error"])
                self.assertEqual(previous, marker.read_bytes())
                self.assertEqual(outside.read_bytes(), b"unrelated")

    def test_snapshot_history_blocks_mirror(self):
        self.invoke()
        self.mirror.mkdir(parents=True)
        for path in self.snap.iterdir():
            shutil.copyfile(path, self.mirror / path.name)
        saved = {p.name: p.read_bytes() for p in self.mirror.iterdir()}
        self.invoke(self.tree(), expected=1)
        self.assertEqual(saved, {p.name: p.read_bytes() for p in self.mirror.iterdir()})

    def test_unrestorable_archive_cannot_trigger_retention(self):
        self.invoke()
        saved = set(self.snap.iterdir())
        (self.src / "unsafe").symlink_to("/outside")
        self.invoke(expected=1)
        self.assertEqual(saved, set(self.snap.iterdir()))
        self.cli()
        self.assertEqual((self.target / "sub/file").read_bytes(), b"private contents")

    def test_substituted_source_ancestor(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "file").write_bytes(b"external secret!")
        original = snapshot.add_member

        def substitute(archive, dirs, name, kind, size):
            if name == Path("sub/file"):
                (self.src / "sub").rename(self.base / "saved")
                (self.src / "sub").symlink_to(outside)
            original(archive, dirs, name, kind, size)
        with patch.object(snapshot, "add_member", substitute):
            self.invoke(expected=1)
        self.assertTrue((self.src / "sub").is_symlink())
        self.assertFalse(list(self.dest.iterdir()))

    def test_staged_tamper_after_backup(self):
        script = f"from pathlib import Path; next(Path('{self.root}/tmp').glob('*/*.tgz')).write_bytes(b'changed')"
        job = replace(self.job, verify=False, hooks=dict(self.job.hooks, post_backup=(self.hook(script),)))
        self.invoke(job, expected=1)
        self.assertEqual(self.result["hooks"]["post_backup.1"], "SUCCESS")
        self.assertFalse(list(self.dest.iterdir()))

    def test_marker_directory_substitution(self):
        job = self.tree()
        self.invoke(job)
        previous = (self.mirror / "sub/file").read_bytes()
        (self.src / "sub/file").write_bytes(b"second")
        folder = tree.directory(self.mirror)
        original = tree.invalidate

        def substitute(remote):
            original(remote)
            folder.rename(self.base / "old")
            folder.mkdir()
            (folder / tree.MARKER).write_text("foreign")
        with patch.object(tree, "invalidate", substitute):
            self.invoke(job, expected=1)
        self.assertEqual((self.mirror / "sub/file").read_bytes(), previous)
        self.assertEqual((folder / tree.MARKER).read_text(), "foreign")

    def test_interrupt_after_sync(self):
        job = self.tree()
        self.invoke(job)
        (self.src / "sub/file").write_bytes(b"second")
        original = Rclone.run

        def interrupt(remote, action, *args, **kwargs):
            output = original(remote, action, *args, **kwargs)
            if action == "sync":
                raise KeyboardInterrupt
            return output
        with patch.object(Rclone, "run", interrupt):
            result = self.invoke(job, expected=1)
        self.assertEqual(self.report["disposition"], "interrupted")
        self.assertIn("partially modified", result["warnings"][0])
        self.assertEqual((self.mirror / "sub/file").read_bytes(), b"second")
        self.assertFalse((tree.directory(self.mirror) / tree.MARKER).exists())
        self.cli(job=job, expected=1)
        self.assertFalse(self.target.exists())

    def test_confirmed_hard_link_source_replaced_before_link(self):
        os.link(self.src / "sub/file", self.src / "zz")
        self.invoke()
        original = Path.symlink_to

        def substitute(leaf, *args, **kwargs):
            original(leaf, *args, **kwargs)
            # The regular member is already present, the hard link is pending.
            saved = self.target / "sub/file"
            saved.rename(self.target / "saved")
            saved.write_bytes(b"untrusted")
        with patch.object(Path, "symlink_to", substitute):
            result = self.cli(expected=1)
        self.assertIn("Hard link source changed", result["error"])
        self.assertEqual(result["status"], "PARTIAL")
        self.assertFalse((self.target / "zz").exists())
        self.assertEqual((self.target / "saved").read_bytes(), b"private contents")

    def test_link_resolution_changed_by_hook(self):
        (self.src / "dangling").symlink_to("existing")
        self.invoke()
        self.target.mkdir()
        script = f"from pathlib import Path; Path('{self.target}/existing').touch()"
        job = replace(self.job, hooks=dict(self.job.hooks, pre_restore=(self.hook(script),),
                                           post_restore=(self.hook("pass"),)))
        result = self.cli(job=job, expected=1)
        self.assertIn("resolution changed", result["error"])
        self.assertEqual(self.result["hooks"]["post_restore.1"], "SUCCESS")
        self.assertFalse((self.target / "dangling").is_symlink())

    def test_stale_destination_link_mirror(self):
        outside = self.base / "outside"
        outside.write_text("unchanged")
        self.invoke(self.tree())
        stale = self.mirror / "obsolete"
        stale.symlink_to(outside)
        self.invoke(self.tree())
        self.assertFalse(stale.is_symlink())
        self.assertEqual(outside.read_text(), "unchanged")

    def test_interrupted_second_destination(self):
        other = replace(self.disk, name="second", path=self.base / "other")
        job = self.tree(destinations=(self.disk, other))
        original = Rclone.run

        def stop(remote, action, *args, **kwargs):
            if action == "sync" and remote.destination.name == other.name:
                raise KeyboardInterrupt
            return original(remote, action, *args, **kwargs)
        with patch.object(Rclone, "run", stop):
            self.invoke(job, expected=1)
        self.assertEqual(self.report["status"], "PARTIAL")
        self.assertEqual(self.result["status"], "PARTIAL")
        self.assertEqual([d["status"] for d in self.result["destinations"]], ["SUCCESS", "FAILED"])
        self.cli("--from", "disk", job=job)
        self.assertEqual((self.target / "sub/file").read_bytes(), b"private contents")

    def test_changed_tree_name_same_aggregates(self):
        job = self.tree()
        self.invoke(job)
        script = f"from pathlib import Path; Path('{self.mirror}/sub/file').rename('{self.mirror}/sub/other')"
        job = replace(job, hooks=dict(job.hooks, pre_restore=(self.hook(script),)))
        result = self.cli(job=job, expected=1)
        self.assertIn("changed during restore preparation", result["error"])
        self.assertFalse(self.target.exists())
