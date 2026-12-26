import io
import json
import os
import shutil
import signal
import stat
import tarfile
import unittest
from contextlib import redirect_stderr
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from engine import backup, credentials, dependencies, recovery, restore, snapshot
from engine.cli import main
from engine.commands import Rclone
from engine.runtime import exclusive_lock
from tests.test_backup import Fixture


class RestoreFixture(Fixture):
    def setUp(self):
        super().setUp()
        self.target = self.base / "restored"
        self.path = self.base / "config.yaml"
        self.path.touch()
        self.tab = self.base / "fstab"
        self.tab.touch()
        self.err = io.StringIO()
        for context in (patch("engine.mounts.FSTAB", self.tab), redirect_stderr(self.err)):
            context.__enter__()
            self.addCleanup(context.__exit__, None, None, None)
        if not getattr(self, "real_dependencies", False):
            probe = patch("engine.dependencies.restore", return_value="rclone v1.2")
            probe.start()
            self.addCleanup(probe.stop)

    def cli(self, *args, job=None, action="run", expected=0, original=False, answer=None):
        config = replace(self.config, jobs=(job or self.job,))
        options = [action, (job or self.job).name, "--config", str(self.path), *args]
        if action == "run" and not original:
            options.extend(["--target", str(self.target)])
        stdin = io.StringIO(answer or "")
        stdin.isatty = lambda: answer is not None
        self.output.seek(0)
        self.output.truncate()
        with patch("engine.config.load", return_value=config), patch("sys.stdin", stdin):
            code = main(restore=True, argv=options)
        self.assertEqual(code, expected, self.output.getvalue() + self.err.getvalue())
        if action == "run" and expected not in (2, 4):
            self.report = json.loads(self.output.getvalue())
            self.result = self.report["jobs"][0]
            return self.result["destinations"][0]

    def synthetic_op(self):
        original = credentials.capture

        def fake(args, env, data=b""):
            if args[0] == "op" and "--help" not in args:
                return "SYNTHETIC-" + args[-1].split("/")[-1]
            return original(args, env, data)
        return patch.object(credentials, "capture", fake)


@unittest.skipUnless(shutil.which("rclone"), "requires real rclone")
class RoundTrip(RestoreFixture):
    real_dependencies = True

    def test_pty_original_config(self):
        import pty
        self.path.write_text(f"""schedule: '0 1 * * *'
jobs:
- name: docs
  source: {self.src}
  mode: snapshot
  format: tgz
  destinations: [{{name: disk, dest: local, path: {self.dest}, crypt: false}}]
""")
        (self.src / "sub/relative").symlink_to("../skip.log")
        self.assertEqual(main(False, ["run", "--config", str(self.path)]), 0)
        (self.src / "sub/file").write_text("wrong")
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        with os.fdopen(slave, "r") as terminal, patch("sys.stdin", terminal):
            os.write(master, b"YES\n")
            self.assertEqual(main(True, ["run", "docs", "--config", str(self.path)]), 0)
        self.assertIn("Type YES", self.err.getvalue())
        self.assertEqual((self.src / "sub/file").read_text(), "private contents")
        self.assertEqual(os.readlink(self.src / "sub/relative"), "../skip.log")

    def test_staged_tamper_after_preparation(self):
        self.invoke()
        hook = self.hook(f"from pathlib import Path; next(Path('{self.root}/tmp').glob('*/selected.tgz')).write_bytes(b'x')")
        job = replace(self.job, hooks=dict(self.job.hooks, pre_restore=(hook,), post_restore=(self.hook("pass"),)))
        result = self.cli(job=job, expected=1)
        self.assertIn("Staged archive changed", result["error"])
        self.assertEqual(self.result["hooks"]["post_restore.1"], "SUCCESS")
        self.assertFalse(self.target.exists())
        self.assertFalse(list((self.root / "tmp").iterdir()))

    def test_round_trips(self):
        (self.src / "sub/file").chmod(0o640)
        os.utime(self.src / "sub/file", (1000000000, 1000000000))
        (self.src / "binary").write_bytes(bytes(range(256))*23)
        for job in (self.job, self.tree("copy")):
            for crypt in (False, True):
                with self.subTest(format=job.format, crypt=crypt), self.synthetic_op():
                    name = f"{job.format}-{crypt}"
                    self.target = self.base / (name + "-restore")
                    dest = replace(self.disk, crypt=crypt, path=self.base / name)
                    selected = replace(job, verify=False, destinations=(dest,))
                    self.invoke(selected)
                    self.cli("--latest", "--from", "disk", job=selected)
                    self.assertTrue(self.report["rclone_version"])
                    for path in ("sub/file", "binary"):
                        self.assertEqual((self.target/path).read_bytes(), (self.src/path).read_bytes())
                    self.assertEqual(os.readlink(self.target / "link"), "sub/file")
                    self.assertFalse((self.target / "skip.log").exists())
                    if job.format == "tgz":
                        info = (self.target / "sub/file").stat()
                        self.assertEqual(stat.S_IMODE(info.st_mode), 0o640)
                        self.assertEqual(info.st_mtime, 1000000000)
                    self.assertFalse(list((self.root / "tmp").iterdir()))
                    for path in backup.records() + backup.records("logs"):
                        self.assertNotIn("SYNTHETIC", path.read_text())

    def test_original_and_hard_link(self):
        os.link(self.src / "sub/file", self.src / "second")
        self.invoke()
        (self.src / "sub/file").write_text("changed")
        (self.src / "extra").touch()
        result = self.cli(original=True, answer="YES\n")
        self.assertEqual(result["confirmation"], "YES")
        self.assertEqual((self.src / "sub/file").read_text(), "private contents")
        self.assertTrue((self.src / "second").samefile(self.src / "sub/file"))
        self.assertTrue((self.src / "extra").exists())

    def test_history(self):
        self.invoke()
        old = next(self.snap.glob("*.tgz"))
        stamp = json.loads(old.with_suffix(".json").read_text())["timestamp"]
        (self.src / "sub/file").write_text("new")
        self.invoke()
        self.cli(action="list")
        listed = json.loads(self.output.getvalue())["snapshots"]
        self.assertEqual(len(listed), 2)
        day = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}"
        if listed[0]["timestamp"][:8] == stamp[:8]:
            self.assertIn("Ambiguous", self.cli("--date", day, expected=1)["error"])
        self.cli("--date", stamp, job=self.tree())
        self.assertEqual((self.target / "sub/file").read_text(), "private contents")
        self.cli(answer="YES")
        self.assertEqual((self.target / "sub/file").read_text(), "new")
        newest = self.snap / (listed[0]["id"] + ".tgz")
        raw = newest.read_bytes()
        newest.write_bytes(b"X" + raw[1:])
        self.cli(answer="YES")
        self.assertTrue(self.report["errors"])
        self.assertEqual((self.target / "sub/file").read_text(), "private contents")

    def test_metadata_anomalies_and_corruption(self):
        job = replace(self.job, verify=False)
        self.invoke(job)
        archive = next(self.snap.glob("*.tgz"))
        marker = archive.with_suffix(".json")
        raw = marker.read_bytes()
        for value in (None, b"bad", raw.replace(b"docs", b"else")):
            marker.unlink(missing_ok=True)
            if value:
                marker.write_bytes(value)
            self.cli(action="list", job=job)
            listing = json.loads(self.output.getvalue())
            self.assertFalse(listing["snapshots"])
            self.assertTrue(listing["warnings"])
        marker.write_bytes(raw)
        archive.write_bytes(b"x" * archive.stat().st_size)
        self.cli(job=job, expected=1)
        self.assertFalse(self.target.exists())
        self.assertFalse(list((self.root / "tmp").iterdir()))
        archive.unlink()
        self.cli(action="list")
        self.assertIn("missing archive", self.output.getvalue())

    def test_tree_merge(self):
        self.invoke(self.tree())
        self.cli(action="list", job=self.tree())
        self.assertTrue(json.loads(self.output.getvalue())["current_tree"])
        self.cli("--date", "2020-03-01", job=self.tree(), expected=1)
        (self.src / "other").touch()
        (self.src / "sub/file").write_text("unexpected")
        self.cli(job=self.tree(), original=True, answer="YES")
        self.assertTrue((self.src / "other").exists())
        self.assertEqual((self.src / "sub/file").read_text(), "private contents")


class Safety(RestoreFixture):
    def setUp(self):
        super().setUp()
        self.mirror.mkdir(parents=True)
        self.mirror.joinpath("file").write_text("new")
        self.job = self.tree()
        marker = patch("engine.tree.read", return_value={"timestamp": "20240101T000000000000Z", "files": 1, "bytes": 3})
        marker.start()
        self.addCleanup(marker.stop)
        self.calls = []
        self.failure = None

        def run(remote, action, *args, **kwargs):
            self.calls.append(action)
            if action == self.failure and (action != "check" or "--one-way" in args):
                raise OSError("SENTINEL")
            if action == "lsjson":
                return b'[{"Name":"file","Path":"file","Size":3,"IsDir":false}]'
            if action == "copy":
                (Path(args[1]) / "file").write_text("new")
            return b""
        mock = patch.object(Rclone, "run", run)
        mock.start()
        self.addCleanup(mock.stop)

    def test_denials_before_hooks(self):
        self.target.mkdir()
        (self.target / "file").write_text("old")
        job = replace(self.job, hooks=dict(self.job.hooks, pre_restore=(self.hook("raise SystemExit(1)"),)))
        for answer in (None, "", "yes", " YES", "YES ", "NO", "Yes"):
            result = self.cli(answer=answer, expected=1, job=job)
            self.assertEqual(result["confirmation"], "REJECTED")
            self.assertFalse(self.result["hooks"])
            self.assertFalse(result["target_modified"])
            self.assertEqual((self.target / "file").read_text(), "old")
        self.assertIn(str(self.target), self.err.getvalue())
        self.assertIn("current-tree", self.err.getvalue())
        self.assertNotIn("copyto", self.calls)

    def test_dry(self):
        self.target.mkdir()
        (self.target / "file").write_text("old")
        hooks = dict(self.job.hooks, pre_restore=(self.hook("raise SystemExit(1)"),))
        result = self.cli("--dry-run", job=replace(self.job, hooks=hooks))
        self.assertEqual(result["verification"], "METADATA_ONLY")
        self.assertEqual(result["potential_overwrites"], 1)
        self.assertEqual(self.result["hooks"]["pre_restore.1"], "PLANNED")
        self.assertEqual(self.calls, ["lsjson", "lsjson"])
        self.assertFalse(self.err.getvalue())
        self.assertFalse((self.root / "tmp").exists())
        self.assertEqual((self.target / "file").read_text(), "old")

    def test_failed_hooks_and_timeout(self):
        for command in ("raise SystemExit(2)", "import time; time.sleep(3)"):
            hooks = dict(self.job.hooks, pre_restore=(self.hook(command, 1), self.hook("pass")),
                         post_restore=(self.hook("print('SENTINEL')"),))
            self.cli(job=replace(self.job, hooks=hooks), expected=1)
            self.assertEqual(self.result["hooks"]["post_restore.1"], "SUCCESS")
            self.assertNotIn("pre_restore.2", self.result["hooks"])
            self.assertFalse(self.target.exists())
        self.assertEqual(self.result["hooks"]["pre_restore.1"], "TIMEOUT")
        self.assertNotIn("SENTINEL", self.output.getvalue())

    def test_partial_cleanup_failure(self):
        hooks = dict(self.job.hooks, post_restore=(self.hook("raise SystemExit(1)"),))
        result = self.cli(job=replace(self.job, hooks=hooks), expected=1)
        self.assertTrue(result["target_modified"])
        self.assertEqual(self.report["status"], "PARTIAL")

    def test_partial_verification_failure(self):
        self.failure = "check"
        result = self.cli(expected=1)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(result["verification"], "FAILED")
        self.assertTrue((self.target / "file").exists())
        self.assertNotIn("SENTINEL", self.output.getvalue())

    def test_interruption_after_write(self):
        hooks = dict(self.job.hooks, post_restore=(self.hook("pass"),))
        original = Rclone.run

        def interrupt(remote, action, *args, **kwargs):
            if action == "check" and "--one-way" in args:
                os.kill(os.getpid(), signal.SIGTERM)
            return original(remote, action, *args, **kwargs)

        with patch.object(Rclone, "run", interrupt):
            self.cli(expected=1, job=replace(self.job, hooks=hooks))
        self.assertEqual(self.report["disposition"], "interrupted")
        self.assertEqual(self.report["status"], "PARTIAL")
        self.assertEqual(self.result["hooks"]["post_restore.1"], "SUCCESS")

    def test_target_replacement_at_confirmation(self):
        self.target.mkdir()
        (self.target / "file").touch()

        def swap(*args):
            self.target.rename(self.base / "old")
            self.target.mkdir()

        with patch.object(restore, "confirm", swap):
            self.cli(expected=1)
        self.assertFalse(list(self.target.iterdir()))
        self.assertNotIn("copyto", self.calls)

    def test_replaced_leaf_during_confirmation(self):
        self.target.mkdir()
        leaf = self.target / "file"
        leaf.write_text("before")

        def swap(*args):
            leaf.rename(self.target / "old")
            leaf.write_text("new identity")
        with patch.object(restore, "confirm", swap):
            self.cli(expected=1)
        self.assertEqual(leaf.read_text(), "new identity")
        self.assertNotIn("copyto", self.calls)

    def test_new_conflict_after_hook(self):
        self.target.mkdir()
        hook = self.hook(f"from pathlib import Path; Path('{self.target}/file').write_text('hook')")
        self.cli(job=replace(self.job, hooks=dict(self.job.hooks, pre_restore=(hook,))), expected=1)
        self.assertEqual((self.target / "file").read_text(), "hook")

    def test_mount_missing_and_changed(self):
        self.target.mkdir()
        mounted = replace(self.job, source=self.target, required_mount=self.base)
        self.cli(job=mounted, original=True, expected=1)
        dev = self.base.stat().st_dev
        from engine.storage import mount_id, open_directory
        fd = open_directory(self.base)
        num = mount_id(fd)
        os.close(fd)
        original = (num, "//nas/data", "cifs", dev)
        with patch("engine.mounts.live", side_effect=[original, original, original, (num+1, *original[1:])]):
            self.cli(job=mounted, original=True, expected=1)
        self.assertNotIn("copyto", self.calls)
        self.assertFalse(list(self.target.iterdir()))
        self.cli(job=replace(self.job, destinations=(replace(self.disk, required_mount=self.base),)),
                 expected=1)

    def test_target_boundaries(self):
        for target in (self.root, self.lock, self.dest / "child", self.src / "sub",
                       Path("/mnt/unknown/dir"), self.path, self.base / ".ssh", Path("/")):
            self.target = target
            self.cli(expected=2)
        self.assertFalse(self.calls)
        self.target = self.base / "alias"
        self.target.symlink_to(self.src)
        self.cli(expected=1)
        self.target.unlink()
        self.target.mkdir()
        (self.target / "file").symlink_to(self.src / "sub/file")
        self.cli(expected=1)
        self.assertEqual((self.src / "sub/file").read_text(), "private contents")

    def test_unavailable_space_or_content(self):
        self.failure = "copy"
        self.cli(expected=1)
        self.failure = None
        with patch("engine.recovery.shutil.disk_usage") as usage:
            usage.return_value.free = 0
            self.assertIn("space", self.cli(expected=1)["error"])
        self.assertFalse(self.target.exists())

    def test_ambiguous_destinations(self):
        second = replace(self.disk, path=self.base/"absent", name="second")
        job = replace(self.job, destinations=(self.disk, second))
        self.cli(job=job, expected=2)
        self.cli("--from", "unknown", job=job, expected=2)
        self.cli("--from", "disk", job=job)
        self.cli(job=job, action="list", expected=1)
        self.assertEqual(len(self.output.getvalue().splitlines()), 2)

    def test_lock(self):
        with exclusive_lock(self.lock):
            self.cli(expected=4)
            self.cli(action="list")
            self.assertTrue(json.loads(self.output.getvalue())["current_tree"])
        self.assertFalse(self.target.exists())

    def test_missing_dependencies(self):
        self.cli(action="list")
        self.assertFalse(self.lock.exists())
        with patch.object(dependencies, "restore", side_effect=dependencies.DependencyError("rclone")):
            with patch("engine.config.load", return_value=self.config):
                self.assertEqual(main(True, ["run", "docs"]), 1)
        self.assertIn("workstation_setup", self.err.getvalue())
        self.assertFalse(self.lock.exists())


class ArchiveSafety(RestoreFixture):
    def packed(self, members):
        self.snap.mkdir(parents=True, exist_ok=True)
        archive = self.snap / "docs-20240101T000000000000Z-00000000000000000000000000000000.tgz"
        with tarfile.open(archive, "w:gz") as tar:
            for name, kind, link in [(".", tarfile.DIRTYPE, ""), *members]:
                item = tarfile.TarInfo(name)
                item.type, item.linkname = kind, link
                tar.addfile(item)
        return archive

    def test_archive_rejections(self):
        for name, kind, link in [
                ("../escape", tarfile.REGTYPE, ""), ("/abs", tarfile.REGTYPE, ""),
                ("link", tarfile.SYMTYPE, "../outside"), ("link", tarfile.SYMTYPE, "/abs"),
                ("link", tarfile.SYMTYPE, "link"), ("hard", tarfile.LNKTYPE, "../escape"),
                ("hard", tarfile.LNKTYPE, "missing"), ("dir/../x", tarfile.REGTYPE, ""),
                ("fifo", tarfile.FIFOTYPE, ""), ("block", tarfile.BLKTYPE, ""),
                (".", tarfile.DIRTYPE, ""), ("file", tarfile.SYMTYPE, "file/x")]:
            with self.subTest(name=name, link=link):
                path = self.packed([(name, kind, link), ("file/x", tarfile.REGTYPE, "")])
                with tarfile.open(path) as archive, self.assertRaises(recovery.Rejected):
                    recovery.inspect_archive(archive, path)
        self.assertFalse(self.target.exists())

    @unittest.skipUnless(shutil.which("rclone"), "requires real rclone")
    def test_unsafe_but_matching_digest(self):
        path = self.packed([("../outside", tarfile.REGTYPE, "")])
        meta = dict(job="docs", version=1, format="tgz", timestamp="20240101T000000000000Z",
                    size=path.stat().st_size, sha256=snapshot.digest(path))
        path.with_suffix(".json").write_text(json.dumps(meta))
        self.cli("--date", "2024-01-01", "--dry-run")
        self.assertFalse((self.root/"tmp").exists())
        self.cli("--date", "2024-01-01", expected=1)
        self.assertFalse(self.target.exists())
        self.assertFalse(list((self.root/"tmp").iterdir()))


class EdgeCases(RestoreFixture):
    def test_selection_rejects_ties_and_invalid_dates(self):
        from engine.discovery import choose
        record = {"timestamp": "20240101T000000000000Z"}
        for date in ("2024-02-31", "yesterday", "2024-02-01", "20240231T000000000000Z"):
            self.assertRaises(recovery.Rejected, choose, self.job, [record], [], False, date)
        self.assertRaises(recovery.Rejected, choose, self.job, [record, record], [], False, None)
        self.assertRaises(recovery.Rejected, choose, self.job, [record, record], [], False,
                          record["timestamp"])

    def test_mixed_storage_and_foreign_markers(self):
        self.mirror.mkdir(parents=True)
        items = [dict(Name=n, Size=2, IsDir=False) for n in
                 ("docs-invalid.tgz", "other.json", "else-20240101T000000000000Z-"+"b"*32+".json", "docs-20240101T000000000000Z-"+"a"*32+".tgz")]
        with patch.object(Rclone, "run", return_value=json.dumps(items).encode()):
            self.cli(job=self.tree(), action="list")
            data = json.loads(self.output.getvalue())
            self.assertFalse(data["current_tree"])
            self.assertEqual(len(data["warnings"]), 4)
            self.cli(expected=1, job=self.tree())
            self.assertTrue(self.report["warnings"])
        self.assertFalse(self.target.exists())

    def test_tree_changed_after_confirmation(self):
        self.mirror.mkdir(parents=True)
        def files(size):
            return json.dumps([dict(Name="a", Path="a", Size=size, IsDir=False)])
        with patch("engine.tree.read", return_value={"timestamp": "test", "files": 1, "bytes": 1}), patch.object(Rclone, "run", side_effect=[files(1), files(1), b"", b"", files(2)]), patch.object(recovery, "staged_files"):
            self.assertIn("changed", self.cli(job=self.tree(), expected=1)["error"])
        self.assertFalse(self.target.exists())

    def test_tree_bad_metadata_or_symlinks(self):
        from unittest.mock import Mock
        remote = Mock()
        file = dict(Path="file", IsDir=False, Size=1)
        link = dict(Path="link.rclonelink", IsDir=False, Size=1)
        for items in ([file, file], [dict(file, Name="other")], [dict(file, IsDir=0)], [dict(file, Size=-1)],
                      [link], [dict(file, Path="../other")], [file, dict(file, Path="file/nested")]):
            remote.run.side_effect = [json.dumps(items), b"too long"]
            self.assertRaises(recovery.Rejected, recovery.tree_entries, remote, None, False)

    def test_nested_target_mount(self):
        info = self.base / "mountinfo"
        info.write_text(f"51 4 8:1 / {self.target}/nested rw - ext4 /dev/example rw\n")
        with patch("engine.mounts.MOUNTINFO", info):
            self.cli(expected=1)
        self.assertFalse(self.target.exists())

    def test_active_undeclared_disk(self):
        info = self.base / "mountinfo"
        self.target = self.base / "mounted" / "data"
        info.write_text(f"51 4 8:1 / {self.target.parent} rw - ext4 /dev/example rw\n")
        with patch("engine.mounts.MOUNTINFO", info):
            self.cli(expected=1)
        self.assertFalse(self.target.exists())

    def test_alternate_mount_from_fstab(self):
        self.mirror.mkdir(parents=True)
        self.target.mkdir()
        mount = self.target
        self.tab.write_text(f"//nas/data {mount} cifs defaults\n")
        self.cli(expected=2)
        self.target = mount / "child"
        self.cli(expected=1)
        self.assertFalse(self.target.exists())
        self.target.mkdir()
        from engine.storage import mount_id, open_directory
        fd = open_directory(mount)
        num = mount_id(fd)
        os.close(fd)
        identity = (num, "//nas/data", "cifs", mount.stat().st_dev)
        with patch("engine.tree.read", return_value={"timestamp": "test", "files": 1, "bytes": 3}), patch("engine.mounts.live", return_value=identity) as live, patch.object(
                Rclone, "run", return_value=b'[{"Name":"f","Path":"f","Size":3,"IsDir":false}]'):
            self.cli("--dry-run", job=self.tree())
            live.assert_called_with(mount, self.target)

    def test_tar_end_and_root(self):
        import gzip
        path = self.base / "bad.tgz"
        for root in ("wrong", ".", None):
            with tarfile.open(path, "w:gz") as tar:
                if root:
                    member = tarfile.TarInfo(root)
                    member.type = tarfile.DIRTYPE
                    tar.addfile(member)
            if root == ".":
                with gzip.open(path, "ab") as stream:
                    stream.write(b"second payload")
            with tarfile.open(path) as tar, self.assertRaises(recovery.Rejected):
                recovery.inspect_archive(tar, path)


class RestoreDependencies(RestoreFixture):
    real_dependencies = True

    def test_missing_tool_and_hooks(self):
        with patch.object(dependencies, "capture", side_effect=FileNotFoundError):
            with patch("engine.config.load", return_value=self.config):
                self.assertEqual(main(True, ["run", "docs"]), 1)
        from engine.models import Hook
        for stage in ("pre_restore", "post_restore"):
            hooks = dict(self.job.hooks)
            hooks[stage] = (Hook(("/absent-hook",), 3),)
            job = replace(self.job, hooks=hooks)
            self.assertRaises(dependencies.DependencyError, dependencies.restore, job,
                              job.destinations)
        self.assertIn("workstation_setup", self.err.getvalue())
        self.assertFalse(self.lock.exists())
        self.assertFalse(backup.records())

    def test_mount_probes(self):
        with patch.object(dependencies, "capabilities"), patch.object(dependencies, "probe") as probe:
            dependencies.restore(self.job, self.job.destinations, mount=self.base)
            probe.assert_not_called()
            self.tab.write_text(f"UUID=ffaa {self.base} ext4 defaults\n")
            dependencies.restore(self.job, self.job.destinations, mount=self.base)
            probe.assert_called_once_with(*restore.mounts.LSBLK)
