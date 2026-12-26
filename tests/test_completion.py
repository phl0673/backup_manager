import json
import os
import shutil
import stat
import subprocess
import sys
import unittest
from contextlib import redirect_stderr
from dataclasses import replace
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from engine import backup, dependencies, install, mounts, snapshot
from engine.cli import main
from engine.commands import RemoteError
from engine.config import ConfigError, parse
from engine.paths import check_access
from engine.runtime import Outcome
from engine.storage import Guard, mount_id, open_directory
from tests.test_backup import Fixture


class MountSafety(Fixture):
    def setUp(self):
        super().setUp()
        self.tab = self.base / "fstab"
        self.info = self.base / "mountinfo"
        mock = patch.multiple(mounts, FSTAB=self.tab, MOUNTINFO=self.info)
        mock.start()
        self.addCleanup(mock.stop)
        self.point = self.src
        fd = open_directory(self.point)
        self.mid = mount_id(fd)
        os.close(fd)
        self.dev = self.point.stat().st_dev
        self.number = f"{os.major(self.dev)}:{os.minor(self.dev)}"
        self.line = f"//nas/pictures {self.point} cifs defaults 0 0\n"
        self.row = f"{self.mid} 1 {self.number} / {self.point} rw - cifs //nas/pictures rw\n"
        self.tab.write_text("# test\n" + self.line)
        self.info.write_text(self.row)

    @unittest.skipUnless(shutil.which("rclone"), "requires real rclone")
    def test_descriptor_transfer_with_simulated_mount(self):
        target = self.point / "target"
        target.mkdir()
        dest = replace(self.disk, required_mount=self.point, path=target)
        job = self.tree(source=self.point / "sub", required_mount=self.point, destinations=(dest,))
        self.assertEqual(self.invoke(job)["verification"], "SUCCESS")
        self.assertEqual((target / "plain/mirror_tree/docs/file").read_text(), "private contents")
        (self.point / "sub/file").write_text("new backup")
        self.invoke(job)
        self.assertEqual((target / "plain/mirror_tree/docs/file").read_text(), "new backup")

    def test_exact_identity_and_replacement(self):
        child = self.point / "sub"
        with Guard() as guard:
            bound = guard.bind(child, self.point)
            self.assertTrue(Path(bound).samefile(child))
            self.info.write_text(self.row.replace("pictures", "other"))
            self.assertRaises(OSError, guard.check)
            self.info.write_text(self.row.replace(str(self.mid) + " ", "999999 ", 1))
            self.assertRaises(OSError, guard.check)
            self.info.write_text(self.row)
            child.rename(self.point / "before")
            child.mkdir()
            self.assertRaises(OSError, guard.check)

    def test_declaration_conflicts(self):
        for text in ("", "broken", self.line * 2, self.line.replace("defaults", "bind"),
                     self.line.replace("cifs", "auto"), self.line.replace("pictures", "share/path"),
                     self.line.replace("src", "src/"), self.line.replace("defaults", "defaults bad")):
            self.tab.write_text(text)
            self.assertRaises(OSError, mounts.declaration, self.point)

    def test_nested_mount(self):
        self.info.write_text(self.row + self.row.replace("src", "src/sub/nested"))
        self.assertRaises(OSError, check_access, self.point / "sub", self.point)

    def test_kernel_mismatches(self):
        for row in ("", "truncated", self.row * 2, self.row.replace("src", "src2"), self.row.replace("nas", "alias"),
                    self.row.replace("cifs", "ext4"), self.row.replace(" / ", " /sub "),
                    self.row.replace(self.number, "123:456")):
            self.info.write_text(row)
            self.assertRaises(OSError, mounts.live, self.point, self.point / "sub")

    def test_uuid_resolution_and_wrong_disk(self):
        self.tab.write_text(f"UUID=ab12-cd34 {self.point} ext4 defaults\n")
        self.info.write_text(self.row.replace("cifs //nas/pictures", "ext4 /dev/sda"))
        with patch.object(mounts, "capture") as lsblk, patch.object(mounts, "device") as device:
            device.return_value = self.dev
            for rows in ("", "/dev/sda ab12-cd34\n/dev/sdb ab12-cd34"):
                lsblk.return_value = rows
                self.assertRaises(OSError, mounts.live, self.point, self.point / "sub")
            lsblk.return_value = "/dev/sda ab12-cd34"
            self.assertEqual(mounts.live(self.point, self.point / "sub")[0], self.mid)
            device.side_effect = lambda path: self.dev + ("by-uuid" in str(path))
            self.assertRaises(OSError, mounts.live, self.point, self.point / "sub")
            device.side_effect = lambda path: self.dev + (str(path) == "/dev/sdb")
            self.info.write_text(self.info.read_text().replace("sda", "sdb"))
            self.assertRaises(OSError, mounts.live, self.point, self.point / "sub")
            self.tab.write_text(f"/dev/sdb {self.point} ext4 defaults")
            self.assertRaises(OSError, mounts.live, self.point, self.point / "sub")
        self.assertRaises(OSError, mounts.device, self.info)
        with patch.object(Path, "stat", return_value=SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=8)):
            self.assertEqual(mounts.device("/dev/example"), 8)

    def test_mounted_children(self):
        for path in (self.point, self.point / "sub/../sub", self.point / "link", self.point / "absent"):
            self.assertRaises(OSError, check_access, path, self.point, destination=True)
        check_access(self.point / "sub", self.point, destination=True)
        with patch("engine.storage.mount_id", return_value=self.mid + 1), Guard() as guard:
            self.assertRaises(OSError, guard.bind, self.point / "sub", self.point)
        with patch("engine.storage.mount_id", side_effect=[self.mid, self.mid, 0, 0]), Guard() as guard:
            self.assertRaises(OSError, guard.bind, self.point / "sub", self.point)
        with self.assertRaises(OSError):
            open_directory(self.src / "link")

    def test_mirror_blocked_both_directions(self):
        self.info.write_text("")
        (self.dest / "keep").touch()
        with patch("engine.commands.process") as proc:
            self.invoke(self.tree(source=self.point / "sub", required_mount=self.point), expected=1)
            target = replace(self.disk, path=self.point / "sub", required_mount=self.point)
            self.invoke(self.tree(source=self.dest, destinations=(target,)), expected=1)
            proc.assert_not_called()
        self.assertTrue((self.dest / "keep").exists())
        self.assertFalse((self.point / "sub/keep").exists())

    def test_root_config(self):
        text = """schedule: '* * * * *'
jobs:
- name: docs
  source: /mnt/a
  required_mount: /mnt/a
  mode: mirror
  format: tree
  destinations: [{name: b, dest: local, path: /mnt/b, required_mount: /mnt/b}]
"""
        with self.assertRaises(ConfigError) as error:
            parse(text)
        self.assertEqual(str(error.exception).count("below required_mount"), 2)
        parse(text.replace("source: /mnt/a", "source: /mnt/a/docs").replace("path: /mnt/b", "path: /mnt/b/docs"))


class Cron(Fixture):
    def setUp(self):
        super().setUp()
        self.python = self.base / ".venv/bin/python"
        self.python.parent.mkdir(parents=True)
        self.python.symlink_to(sys.executable)
        self.path = self.base / "my backup.yaml"
        self.path.write_text("schedule: '0 1 * * *'\njobs: []")
        self.args = ["install", "--config", str(self.path)]
        self.errors = StringIO()
        stderr = redirect_stderr(self.errors)
        stderr.__enter__()
        self.addCleanup(stderr.__exit__, None, None, None)
        fake = patch("engine.install.subprocess.run")
        self.command = fake.start()
        self.addCleanup(fake.stop)
        self.table = b"# existing\nMAILTO=admin\n5 4 * * * echo hi\n"
        self.command.side_effect = self.simulate

    def simulate(self, argv, input, **kwargs):
        self.assertEqual(argv[0], "crontab")
        if argv[1] == "-":
            self.table = input
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        return subprocess.CompletedProcess(argv, 0, self.table, b"")

    def test_install_reinstall_schedule(self):
        previous = self.table
        self.assertEqual(main(argv=self.args), 0)
        first = self.table
        self.assertTrue(first.startswith(previous))
        for path in (self.python, self.path, install.SCRIPT):
            self.assertIn(bytes(path), first)
        self.assertEqual(main(argv=self.args), 0)
        self.assertEqual(self.command.call_count, 4)
        self.path.write_text("schedule: '0 5 * * *'\njobs: []")
        self.assertEqual(main(argv=self.args), 0)
        self.assertEqual(self.table, first.replace(b"0 1 *", b"0 5 *"))
        self.table = b"# " + first.splitlines()[-1]
        self.assertEqual(main(argv=self.args), 1)
        self.table = first * 2
        self.assertEqual(main(argv=self.args), 1)
        self.table = b"0 1 * * * python backup.py run\n"
        self.assertEqual(main(argv=self.args), 1)

    def test_no_table_and_errors(self):
        empty = subprocess.CompletedProcess([], 1, b"", b"no crontab for example\n")
        failure = subprocess.CompletedProcess([], 1, b"", b"SENTINEL")
        ok = subprocess.CompletedProcess([], 0, b"other", b"")
        for results, code in (([empty, empty, ok], 0), ([failure], 1), ([empty, ok], 1),
                              ([empty, empty, failure], 1), ([FileNotFoundError()], 1)):
            self.command.side_effect = results
            self.assertEqual(main(argv=self.args), code)
        self.assertNotIn("SENTINEL", self.errors.getvalue())
        self.assertIn("workstation_setup", self.errors.getvalue())

    def test_invalid_before_read(self):
        self.path.write_text("bad")
        self.assertEqual(main(argv=self.args), 2)
        self.path.write_text(Path("config.example.yaml").read_text())
        with patch.object(mounts, "declaration", side_effect=OSError):
            self.assertEqual(main(argv=self.args), 1)
        self.python.unlink()
        self.assertEqual(main(argv=self.args), 1)
        self.command.assert_not_called()
        self.assertRaises(ValueError, install.update, "", "* * * * *", self.python, Path("/bad%"))


class Dependencies(Fixture):
    real_dependencies = True

    def test_missing_and_incompatible_before_effects(self):
        for responses in ([FileNotFoundError()], ["SENTINEL"], ["rclone v9.2", "copy"]):
            with patch.object(dependencies, "capture", side_effect=responses):
                self.assertEqual(backup.run(self.config, None, False), 1)
        self.assertIn("workstation_setup", self.output.getvalue())
        self.assertNotIn("SENTINEL", self.output.getvalue())
        self.assertFalse(self.lock.exists())
        self.assertFalse(list(self.root.iterdir()))

    def test_selected_tools(self):
        from engine.models import Hook
        bad = replace(self.job, hooks=dict(self.job.hooks, post_backup=(Hook(("/absent",), 5),)))
        config = replace(self.config, jobs=(bad,))
        self.assertIsNone(dependencies.check(config, "other"))
        self.assertRaises(dependencies.DependencyError, dependencies.check, config)
        with patch.object(dependencies, "capture", side_effect=["rclone v2.0", "read only"]) as probe:
            dest = replace(self.disk, crypt=True)
            self.assertRaises(dependencies.DependencyError, dependencies.check,
                              replace(self.config, jobs=(replace(self.job, destinations=(dest,)),)))
            self.assertEqual(probe.call_args.args[0], ["op", "read", "--help"])
            self.assertNotIn("OP_SERVICE_ACCOUNT_TOKEN", probe.call_args.args[1])

    @unittest.skipUnless(shutil.which("lsblk"), "requires lsblk")
    def test_inventory_command_supported(self):
        dependencies.probe(*mounts.LSBLK)

    def test_mount_probes(self):
        config = replace(self.config, jobs=(replace(self.job, required_mount=self.base),))
        with patch.object(mounts, "declaration", side_effect=OSError):
            self.assertRaises(OSError, dependencies.check, config, install=True)
        with patch.object(mounts, "declaration", return_value=("UUID=abc", "ext4")), \
                patch.object(dependencies, "capture", side_effect=OSError):
            self.assertRaisesRegex(dependencies.DependencyError, "lsblk", dependencies.check, config)

    @unittest.skipUnless(shutil.which("rclone"), "requires real rclone")
    def test_drive_capabilities_offline(self):
        dest = replace(self.disk, dest="gdrive", path=Path("test"))
        config = replace(self.config, jobs=(replace(self.job, destinations=(dest,)),))
        self.assertIn("rclone v", dependencies.check(config))

    def test_python_dependency(self):
        with patch.dict(sys.modules, yaml=None), redirect_stderr(StringIO()) as stderr:
            self.assertEqual(main(argv=["validate"]), 1)
            self.assertIn("workstation_setup", stderr.getvalue())
            self.assertEqual(main(argv=["history"]), 0)


class Retention(Fixture):
    def setUp(self):
        super().setUp()
        self.stamp = "20010101T000000000000Z"
        self.data = dict(version=1, job="docs", format="tgz", timestamp=self.stamp,
                         size=12, sha256="a"*64)
        self.objects = {}
        self.old = self.add_pair(0)
        self.new = self.add_pair(1)
        self.pair = tuple(self.base / (self.new + suffix) for suffix in (".tgz", ".json"))
        for path in self.pair:
            path.write_bytes(self.objects[path.name])
        self.remote = Mock(root="remote", file=lambda name: name)
        self.remote.run.side_effect = self.run_remote
        self.result = Outcome("disk", "SUCCESS", verification="SUCCESS")

    def add_pair(self, i, **values):
        stem = f"docs-{self.stamp}-{i:032x}"
        self.objects[stem + ".tgz"] = b"x"*12
        self.objects[stem + ".json"] = json.dumps(self.data | values).encode()
        return stem

    def run_remote(self, cmd, name, *args, **kwargs):
        if cmd == "lsjson":
            return json.dumps([dict(Name=n, Size=len(v), IsDir=False) for n, v in self.objects.items()])
        if cmd == "cat":
            self.assertTrue(name.endswith(".json"))
            return self.objects[name]
        self.assertEqual(cmd, "deletefile")
        del self.objects[name]

    def retain(self):
        before = {n: len(v) for n, v in self.objects.items() if not n.startswith(self.new)}
        snapshot.retain(self.job, self.remote, self.result, self.pair, before)

    def test_mixed_without_historical_download(self):
        del self.objects[self.add_pair(2) + ".tgz"]
        del self.objects[self.add_pair(3) + ".json"]
        self.add_pair(4, size=1)
        self.add_pair(5, job="else")
        self.add_pair(6, sha256="invalid")
        self.objects[self.add_pair(7) + ".json"] = b"{bad"
        self.objects[self.add_pair(8) + ".json"] = b'{"a":1,"a":2}'
        self.objects[self.add_pair(9) + ".json"] = b""
        self.objects[self.old.replace("20010101", "20019999") + ".json"] = b"bad"
        self.objects["docs-SENTINEL.tgz"] = b"bad"
        keep = {n for n in self.objects if not n.startswith(self.old)}
        self.retain()
        self.assertEqual(set(self.objects), keep)
        self.assertEqual(len(self.result.warnings), 10)
        self.assertNotIn("SENTINEL", str(self.result.warnings))
        self.assertEqual(self.result.purged, 1)

    def test_incomplete_listing_or_disabled(self):
        for response in (RemoteError(), "[]", "{}", "truncated", '[{"Name":"x"}]'):
            self.remote.run.side_effect = [response]
            with self.assertRaises((ValueError, RemoteError)):
                self.retain()
        self.result.verification = "DISABLED"
        self.assertRaises(ValueError, self.retain)
        self.assertEqual(len(self.objects), 4)

    def test_unreadable_pair_isolated(self):
        other = self.add_pair(2)

        def unreadable(cmd, name, *args, **kwargs):
            if name == other + ".json":
                raise RemoteError()
            return self.run_remote(cmd, name, *args, **kwargs)

        self.remote.run.side_effect = unreadable
        self.retain()
        self.assertIn(other + ".tgz", self.objects)
        self.assertEqual(self.result.purged, 1)
        self.assertIn("unreadable manifest", self.result.warnings[0])

    def test_interrupted_deletion_preserves_orphan(self):
        def interrupt(cmd, name, *args, **kwargs):
            if cmd == "deletefile" and name.endswith(".tgz"):
                raise RemoteError()
            return self.run_remote(cmd, name, *args, **kwargs)
        self.remote.run.side_effect = interrupt
        self.assertRaises(RemoteError, self.retain)
        self.assertEqual(self.result.retention, "FAILED")
        self.retain()
        self.assertIn(self.old + ".tgz", self.objects)
        self.assertEqual(self.result.purged, 0)
        self.assertIn("missing manifest", self.result.warnings[0])

    def test_publication_lost_during_history_scan(self):
        def changed(cmd, name, *args, **kwargs):
            if cmd == "cat" and name == self.old + ".json":
                del self.objects[self.new + ".tgz"]
            return self.run_remote(cmd, name, *args, **kwargs)
        self.remote.run.side_effect = changed
        self.assertRaises(ValueError, self.retain)
        self.assertIn(self.old + ".tgz", self.objects)
        self.assertIn(self.old + ".json", self.objects)
        self.assertEqual(self.result.purged, 0)

    def test_mount_failure_before_deletion(self):
        def changed(cmd, *args, **kwargs):
            if cmd == "cat":
                raise OSError("Mount changed")
            return self.run_remote(cmd, *args, **kwargs)
        self.remote.run.side_effect = changed
        self.assertRaises(OSError, self.retain)
        self.assertEqual(len(self.objects), 4)

    def test_bad_published_marker(self):
        self.remote.run.side_effect = ["[]", None, None, b"wrong"]
        with patch.object(snapshot, "checksum", return_value=self.data["sha256"]):
            self.assertRaises(ValueError, snapshot.publish, self.job, self.remote, self.result, self.pair)
        self.assertEqual(self.result.verification, "FAILED")

    @unittest.skipUnless(shutil.which("rclone"), "requires real rclone")
    def test_independent_local_destinations(self):
        other = self.base / "other"
        other.mkdir()
        for directory in (self.snap, other / "plain/snapshot_tgz/docs"):
            directory.mkdir(parents=True)
            for name, raw in self.objects.items():
                if name.startswith(self.old):
                    (directory / name).write_bytes(raw)
        (self.snap / (self.old + ".json")).write_text("bad")
        job = replace(self.job, destinations=(self.disk, replace(self.disk, name="second", path=other)))
        self.invoke(job)
        self.assertEqual([d["purged"] for d in self.result["destinations"]], [0, 1])
        self.assertTrue(self.report["warnings"])
        self.assertTrue((self.snap / (self.old + ".tgz")).exists())
        self.assertFalse((other / (self.old + ".tgz")).exists())


class Diagnostics(Fixture):
    def test_reject_unsafe_archive_members(self):
        os.mkfifo(self.src / "pipe")
        for name in ("../outside", "/absolute", "sub/file.rclonelink", "pipe"):
            listing = json.dumps([dict(Path=name, Size=0, IsDir=False)])
            with patch("engine.commands.Rclone.run", return_value=listing) as command:
                self.invoke(expected=1)
                self.assertEqual(command.call_count, 1)
            self.assertFalse(list(self.dest.iterdir()))

    def test_unavailable_kernel_mount_id(self):
        with patch.object(Path, "read_text", return_value="pos: 0"):
            with Guard() as guard:
                self.assertRaises(OSError, guard.bind, self.src)

    def test_malformed_report_does_not_expose_contents(self):
        self.invoke(replace(self.job, enabled=False))
        backup.records()[0].write_text("SENTINEL")
        self.assertEqual(backup.show("status"), 1)
        self.assertNotIn("SENTINEL", self.output.getvalue())

    def test_listing_warning_is_fatal_and_private(self):
        fake = self.base / "rclone"
        fake.write_text("""#!/bin/sh
echo '{"level":"warning","msg":"SENTINEL"}' >&2
echo '[]'
""")
        fake.chmod(0o700)
        with patch.dict(os.environ, PATH=str(self.base)):
            self.invoke(dry=True, expected=1)
        self.assertFalse(list(self.dest.iterdir()))
        self.assertNotIn("SENTINEL", self.output.getvalue())

    def test_unavailable_private_reports(self):
        (self.root / "reports").symlink_to(self.dest)
        self.assertEqual(backup.run(self.config, None, False), 1)
        self.assertFalse(self.lock.exists())
        self.assertFalse(list(self.dest.iterdir()))
