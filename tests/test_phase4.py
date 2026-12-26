import json
import os
import resource
import shutil
import stat
import sys
import tarfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from engine import backup, recovery, snapshot, tree
from engine.cli import main
from engine.commands import Rclone, RemoteError
from engine.discovery import choose
from engine.runtime import Outcome
from tests.test_restore import RestoreFixture


class Decisions(RestoreFixture):
    def test_selectors(self):
        for other in (["--date", "2024-01-01"], ["--latest"]):
            with self.assertRaises(SystemExit) as exc:
                main(True, ["run", "docs", "--id", "example", *other])
            self.assertEqual(exc.exception.code, 2)
        record = {"id": "abc"}
        self.assertRaises(recovery.Rejected, choose, self.job, [record]*2, [], False, None, "abc")
        self.assertFalse(self.lock.exists())

    def test_permissions_and_ownership(self):
        item = tarfile.TarInfo("doc")
        item.mode, item.uid, item.gid, item.mtime = 0o6754, 2012, 2333, 1000000000
        result = Outcome("disk", "FAILED")
        self.target.touch()
        with patch("os.chown") as assign:
            recovery.metadata(self.target, item, result)
            assign.assert_called_once_with(self.target, 2012, 2333, follow_symlinks=True)
        self.assertFalse(result.warnings)
        with patch("os.chown", side_effect=PermissionError()):
            recovery.metadata(self.target, item, result)
        self.assertIn("UID 2012 GID 2333", result.warnings[0])
        self.assertEqual(self.target.stat().st_mtime, item.mtime)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o754)
        with patch("os.chown", side_effect=OSError("I/O")):
            self.assertRaises(OSError, recovery.metadata, self.target, item, result)

    def test_links_in_merged_tree(self):
        self.target.mkdir()
        (self.target / "real").touch()
        existing = self.target / "alias"
        existing.symlink_to("real")
        def link(to):
            return recovery.Entry("link", link=to)
        entries = {Path("first"): link("second"), Path("second"): link("alias")}
        self.assertEqual(recovery.links(entries, self.target), 0)
        existing.unlink()
        self.assertEqual(recovery.links(entries, self.target), 2)
        for ref in ("/tmp", "../outside", "second", "first", "real/file"):
            existing.symlink_to(ref)
            self.assertRaises(recovery.Rejected, recovery.links, entries, self.target)
            existing.unlink()
        for ref in ("a", "missing/../../escape", "/abs", "b"):
            self.assertRaises(recovery.Rejected, recovery.validate,
                              {Path("a"): link(ref), Path("b"): link("a")})

    def test_replaced_directory(self):
        from engine.storage import Guard
        self.target.mkdir()
        child = self.target / "child"
        child.mkdir()
        with Guard() as guard:
            guard.bind(self.target)
            dirs = recovery.Directories(self.target, guard, {})
            with dirs.open(Path("child")) as (_, pinned):
                child.rename(self.target / "moved")
                child.symlink_to(self.src)
                (pinned / "safe").touch()
            self.assertFalse((self.src / "safe").exists())
            with self.assertRaises(OSError), dirs.open(Path("child")):
                self.fail()
            child.unlink()
            child.mkdir()
            with self.assertRaises(recovery.Rejected), dirs.open(Path("child")):
                self.fail()

    def test_unreliable_marker_operations(self):
        meta = Mock()
        for listing in (b'[{"Name":"other","Size":1,"IsDir":false}]',
                        b'[{"Name":"current.json","Size":1,"IsDir":false}]'):
            meta.run.return_value = listing
            self.assertRaises(ValueError, tree.invalidate, meta)
        for result in (b"{}", b'[{"Path":"a","IsDir":false,"Size":-1}]',
                       b'[{"Path":"a","IsDir":0,"Size":1}]'):
            meta.run.return_value = result
            self.assertRaises(ValueError, tree.totals, meta)

    def test_manifest_validation(self):
        data = dict(version=1, job="docs", format="tree", timestamp="20240101T000000000000Z",
                    files=0, bytes=0)
        for bad in (dict(version=True), dict(job="other"), dict(format="tgz"), dict(extra=1),
                    dict(timestamp="bad"), dict(timestamp="20990101T000000000000Z"), dict(files=1)):
            self.assertRaises(ValueError, tree.validate, data | bad, self.job, (0, 0))

    def test_transport_failure_is_fatal(self):
        meta = Mock()
        meta.run.side_effect = RemoteError()
        self.assertRaises(RemoteError, snapshot.manifest, self.job, meta, {"a": 8, "m": 10},
                          "a", "m", "stamp", strict=True)


@unittest.skipUnless(shutil.which("rclone"), "requires real rclone")
class Real(RestoreFixture):
    def test_large_restore(self):
        for i in range(512):
            folder = self.src / f"d{i:04d}"
            folder.mkdir()
            (folder / "test").write_bytes(i.to_bytes(4, "big") * 256)
        self.invoke()
        original = resource.getrlimit(resource.RLIMIT_NOFILE)
        peak = 0
        observed = os.open

        def measure(*args, **kwargs):
            nonlocal peak
            fd = observed(*args, **kwargs)
            peak = max(peak, len(os.listdir("/proc/self/fd")) - 1)
            return fd
        limit = min(48, original[0])
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (limit, original[1]))
            with patch("os.open", measure):
                result = self.cli()
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, original)
        print(f"FD evidence: 512 generated directories, limit {limit}, sampled peak {peak}, "
              f"restored {result['files']} leaves", file=sys.__stderr__)
        self.assertLess(peak, limit)
        self.assertEqual(len(list(self.target.glob("d*/test"))), 512)
        for src in self.src.glob("d*/test"):
            self.assertEqual(src.read_bytes(), (self.target / src.relative_to(self.src)).read_bytes())

    def test_id_and_fallback(self):
        self.invoke()
        self.cli(action="list")
        item = json.loads(self.output.getvalue())["snapshots"][0]
        stem = item["id"]
        newer = "docs-" + item["timestamp"] + "-" + "f"*32
        for ext in (".json", ".tgz"):
            shutil.copyfile(self.snap / (stem + ext), self.snap / (newer + ext))
        self.cli("--latest", expected=1)
        self.cli("--id", stem, "--dry-run")
        self.cli("--id", stem+".tgz", expected=1)
        self.cli("--id", newer)
        shutil.rmtree(self.target)
        for ext in (".json", ".tgz"):
            (self.snap / (newer + ext)).unlink()
        (self.src / "sub/file").write_text("new revision")
        self.invoke()
        latest = max(self.snap.glob("*.tgz"))
        stamp = json.loads(latest.with_suffix(".json").read_text())["timestamp"]
        latest.write_bytes(b"x" * latest.stat().st_size)
        for selector, value in (("--date", stamp), ("--id", latest.stem)):
            self.cli(selector, value, expected=1)
            self.assertFalse(self.target.exists())
        result = self.cli("--latest")
        self.assertTrue(result["fallback"])
        self.assertEqual((self.target / "sub/file").read_text(), "private contents")
        self.assertEqual(result["backup_id"], stem)
        self.assertEqual(result["backup_timestamp"], item["timestamp"])
        self.assertEqual(result["rejected_candidates"][0]["id"], latest.stem)
        self.assertIn("checksum", result["rejected_candidates"][0]["reason"])
        self.assertIn("Falling back", self.err.getvalue())
        self.assertIn("Selected snapshot " + stem, self.err.getvalue())
        latest.with_suffix(".json").unlink()
        self.assertTrue(self.cli(answer="YES")["fallback"])
        self.assertIn("missing manifest", self.err.getvalue())

    def test_real_chain_and_dangling(self):
        (self.src / "chain").symlink_to("link")
        (self.src / "missing").symlink_to("not-present")
        for job in (self.job, self.tree()):
            with self.subTest(format=job.format):
                self.target = self.base / ("restored-" + job.format)
                job = replace(job, destinations=(replace(self.disk, path=self.base / job.format),))
                self.invoke(job)
                self.cli(job=job)
                self.assertEqual((self.target / "chain").read_text(), "private contents")
                self.assertEqual(os.readlink(self.target / "missing"), "not-present")
                self.assertTrue(any("dangling" in w for w in self.report["warnings"]))

    def test_empty_and_legacy(self):
        shutil.rmtree(self.src)
        self.src.mkdir()
        job = self.tree()
        self.cli(job=job, expected=1)
        self.assertTrue(self.report["warnings"])
        self.invoke(job)
        self.cli(job=job, action="list")
        self.assertEqual(json.loads(self.output.getvalue())["tree_manifest"]["files"], 0)
        self.target.mkdir()
        (self.target / "keep").touch()
        self.assertFalse(self.cli(job=job)["target_modified"])
        self.assertTrue((self.target / "keep").exists())
        (self.mirror / "added").touch()
        self.cli(job=job, expected=1)
        marker = tree.directory(self.mirror) / tree.MARKER
        marker.write_bytes(b"bad")
        self.cli(job=job, expected=1)

    def test_mirror_and_copy(self):
        for mode, count, size in (("copy", 3, 27), ("mirror", 2, 24)):
            path = self.copied if mode == "copy" else self.mirror
            marker = tree.directory(path) / tree.MARKER
            self.invoke(self.tree(mode))
            (path / "extra").write_bytes(b"old")
            self.invoke(self.tree(mode))
            data = json.loads(marker.read_text())
            self.assertEqual((data["files"], data["bytes"]), (count, size))
        self.invoke(self.tree(), dry=True)
        self.assertEqual(data, json.loads(marker.read_text()))

    def test_encrypted_marker(self):
        job = self.tree(destinations=(replace(self.disk, crypt=True),))
        with self.synthetic_op():
            self.invoke(job)
            marker, = tree.directory(self.dest / "crypt/mirror_tree/docs").iterdir()
            self.assertNotEqual(marker.name, tree.MARKER)
            self.assertTrue(marker.read_bytes().startswith(b"RCLONE"))
            self.cli(action="list", job=job)
            self.assertTrue(json.loads(self.output.getvalue())["current_tree"])
            self.invoke(job)
            self.cli(job=job)

    def test_tree_failures(self):
        marker = tree.directory(self.mirror) / tree.MARKER
        job = self.tree()
        original = Rclone.run

        def fault(remote, action, *args, **kwargs):
            if action == failure and (action != "cat" or not marker.exists() or changed[0]):
                if action == "sync":
                    raise KeyboardInterrupt
                raise RemoteError()
            if action == "sync":
                changed[0] = True
            return original(remote, action, *args, **kwargs)

        self.invoke(job)
        for failure in ("deletefile", "sync", "check", "copyto", "cat"):
            with self.subTest(failure=failure):
                changed = [False]
                if not marker.exists():
                    self.invoke(job, expected=1)
                    self.mirror.rename(self.base / ("interrupted-" + failure))
                    self.invoke(job)
                before = (self.mirror / "sub/file").read_bytes()
                (self.src / "sub/file").write_text(failure)
                with patch.object(Rclone, "run", fault):
                    self.invoke(job, expected=1)
                if failure == "deletefile":
                    self.assertTrue(marker.exists())
                    self.assertEqual((self.mirror / "sub/file").read_bytes(), before)
                else:
                    self.assertFalse(marker.exists())

    def test_destination_marker_isolation_and_conflicts(self):
        second = replace(self.disk, name="second", path=self.base/"two")
        job = self.tree(destinations=(self.disk, second))
        conflict = tree.directory(self.mirror)
        conflict.mkdir(parents=True)
        (conflict/"unrelated").write_bytes(b"keep")
        self.invoke(job, expected=1)
        self.assertEqual(self.report["status"], "PARTIAL")
        self.assertEqual((conflict/"unrelated").read_bytes(), b"keep")
        self.assertFalse(self.mirror.exists())
        self.assertTrue((tree.directory(second.path / "plain/mirror_tree/docs")/tree.MARKER).exists())
        self.cli("--from", "second", job=job)
        self.assertEqual((self.target/"sub/file").read_bytes(), (self.src/"sub/file").read_bytes())

    def test_existing_link_escape_refused_both_formats(self):
        (self.src/"chain").symlink_to("alias/file")
        self.target.mkdir()
        (self.target/"alias").symlink_to(self.src)
        for job in (self.job, self.tree()):
            job = replace(job, destinations=(replace(self.disk, path=self.base / job.format),))
            self.invoke(job)
            self.cli(job=job, expected=1)
            self.assertFalse((self.target/"chain").is_symlink())
            self.assertFalse((self.target/"sub").exists())

    def test_restore_ownership_warning_and_metadata(self):
        (self.src/"sub/file").chmod(0o6750)
        self.invoke()
        with patch("os.chown", side_effect=PermissionError()):
            result = self.cli()
        self.assertTrue(any("UID" in w for w in result["warnings"]))
        self.assertIn("numeric ownership", self.err.getvalue())
        self.assertEqual((self.target / "sub/file").stat().st_mode & 0o7777, 0o750)

    def test_latest_transport_abort(self):
        self.invoke()
        self.invoke()
        original = Rclone.run
        attempts = []

        def unavailable(remote, action, *args, **kwargs):
            if action == "copyto":
                attempts.append(action)
                raise RemoteError("SENTINEL")
            return original(remote, action, *args, **kwargs)

        with patch.object(Rclone, "run", unavailable):
            result = self.cli(expected=1)
        self.assertEqual(len(attempts), 1)
        self.assertFalse(result["fallback"])
        self.assertNotIn("SENTINEL", self.output.getvalue())
        self.assertFalse(self.target.exists())


class FailureSafety(RestoreFixture):
    def test_existing_special_and_directory_links(self):
        self.target.mkdir()
        (self.target / "child").mkdir()
        os.mkfifo(self.target / "child/fifo")
        link = recovery.Entry("link", link="child")
        entries = {Path("alias"): link}
        self.assertEqual(recovery.links(entries, self.target), 0)
        for link.link in ("child/fifo", "."):
            self.assertRaises(recovery.Rejected, recovery.links, entries, self.target)

    def test_replacement_during_write(self):
        original = self.base / "old"
        self.target.write_text("before")
        info = self.target.lstat()
        self.target.rename(original)
        self.target.write_text("replacement")
        self.assertRaises(recovery.Rejected, recovery.publish_leaf, original, self.target,
                          (info.st_dev, info.st_ino, info.st_ctime_ns))
        self.assertEqual(self.target.read_text(), "replacement")
        self.assertRaises(FileExistsError, recovery.publish_leaf, original, self.target, None)

    def test_metadata_path_conflicts(self):
        from engine.paths import parse_path
        self.assertRaises(ValueError, parse_path, str(tree.directory(self.mirror)))
        self.assertRaises(ValueError, parse_path, str(tree.directory(Path("remote"))), True)
        self.target.mkdir()
        child = self.target / "child"
        child.mkdir()
        entries = {Path("child"): recovery.Entry("dir")}
        known = {}
        recovery.collisions(self.target, entries, False, known)
        child.rename(self.target / "old")
        child.mkdir()
        self.assertRaises(recovery.Rejected, recovery.collisions, self.target, entries, False, known)

    def test_invalid_and_truncated_readback(self):
        meta = Mock()
        meta.run.side_effect = [b"[]"]
        self.assertRaises(ValueError, tree.read_marker, meta, self.job, (0, 0))
        meta.run.side_effect = [b'[{"Name":"current.json","Size":123,"IsDir":false}]', b"{}"]
        self.assertRaises(ValueError, tree.read_marker, meta, self.job, (0, 0))
        remote = Mock()
        remote.run.return_value = b"[]"
        meta.run.side_effect = [b"", b'[{"Name":"current.json","Size":123,"IsDir":false}]', b"", b"[]"]
        with patch.object(tree, "read_marker", return_value={"wrong": True}):
            remote.destination.crypt = False
            self.assertRaises(ValueError, tree.publish, remote, meta, self.job, self.base, Outcome("disk", "FAILED"), None)
        self.assertIn("deletefile", [call.args[0] for call in meta.run.call_args_list])

    def test_drive_sibling_without_network(self):
        from engine.storage import Guard
        dest = replace(self.disk, path=Path("backup/docs"), dest="gdrive", crypt=True)
        with Guard() as guard:
            remote = Mock(guard=guard, destination=dest, env={}, root="bmcrypt:")
            remote.run.return_value = b"[]"
            with tree.sidecar(remote) as meta:
                self.assertEqual(meta.env["RCLONE_CONFIG_BMCRYPT_REMOTE"],
                                 "gdrive:" + str(tree.directory(dest.path)))
                self.assertEqual(remote.env, {})

    def test_truncated_copy_preserves_target_and_closes_handles(self):
        from engine.storage import Guard
        path = self.base / "truncated"
        path.mkdir()
        (path / "file").touch()
        before = len(os.listdir("/proc/self/fd"))
        with Guard() as guard:
            self.assertRaises(recovery.Rejected, recovery.staged_files, path,
                              {Path("file"): recovery.Entry("file", 1)}, guard)
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)
        self.assertFalse(self.target.exists())

    def test_replaced_root(self):
        from engine.storage import Guard
        self.target.mkdir()
        with Guard() as guard:
            guard.bind(self.target)
            dirs = recovery.Directories(self.target, guard, {})
            self.target.rename(self.base/"old")
            self.target.mkdir()
            with self.assertRaises(recovery.Rejected), dirs.open(Path(".")):
                self.fail()

    def test_invalid_owner_ids(self):
        member = tarfile.TarInfo("file")
        member.uid = -1
        self.target.touch()
        result = Outcome("disk", "FAILED")
        with patch("os.chown") as assign:
            recovery.metadata(self.target, member, result)
            assign.assert_not_called()
        self.assertTrue(result.warnings)

    def test_changed_marker_after_copy(self):
        self.mirror.mkdir(parents=True)
        current = dict(timestamp="20240101T000000000000Z", files=1, bytes=1)
        def run(remote, action, *args, **kwargs):
            if action == "lsjson":
                return b'[{"Name":"f","Path":"f","Size":1,"IsDir":false}]'
            if action == "copy":
                (Path(args[1]) / "f").write_bytes(b"f")
        with patch("engine.tree.read", side_effect=[current, current, {}]), patch.object(Rclone, "run", run):
            result = self.cli(job=self.tree(), expected=1)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertIn("changed", result["error"])

    def test_mixed_marked_tree_and_snapshot(self):
        from engine.discovery import discover
        remote = Mock()
        name = "docs-20240101T000000000000Z-" + "0"*32 + ".tgz"
        remote.run.return_value = json.dumps([dict(Name=name, Size=3, IsDir=False)])
        with patch.object(tree, "read", return_value={"files": 1}):
            _, warnings, current = discover(self.tree(), remote)
        self.assertFalse(current)
        self.assertIn("Mixed", warnings[-1])
