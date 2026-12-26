"""Owner-approved Phase 5 decisions, exercised against temporary namespaces only."""
import json
import os
import shutil
import signal
from dataclasses import replace
from unittest import skipUnless
from unittest.mock import patch

from engine import backup, credentials, snapshot, tree
from engine.commands import Rclone, RemoteError
from tests.test_restore import RestoreFixture


class Policies(RestoreFixture):
    def test_child_environments_and_cron_hook(self):
        values = dict(HOME=str(self.base), PATH="/usr/bin:/bin", LANG="C", TZ="UTC",
                      OP_SERVICE_ACCOUNT_TOKEN="op-synthetic", RANDOM_KEY="external",
                      HTTP_PROXY="sensitive", RCLONE_CONFIG_PASS="unwanted")
        with patch.dict(os.environ, values, clear=True):
            self.assertEqual(credentials.environment(), {k: values[k] for k in ("PATH", "HOME", "LANG", "TZ")})
            with patch.object(credentials, "capture", side_effect=["one", "two", "aaa", "bbb"]) as capture:
                remote = Rclone(None, replace(self.disk, crypt=True), "local")
                for call in capture.call_args_list:
                    args, env = call.args[:2]
                    self.assertEqual("OP_SERVICE_ACCOUNT_TOKEN" in env, args[0] == "op")
                    self.assertNotIn("RANDOM_KEY", env)
                    self.assertNotIn("op-synthetic", str(args))
                self.assertNotIn("OP_SERVICE_ACCOUNT_TOKEN", remote.env)
                self.assertIn("RCLONE_CONFIG_BMCRYPT_PASSWORD", remote.env)
                self.assertNotIn("RCLONE_CONFIG_BMCRYPT_PASSWORD", Rclone(None).env)
            output = self.base / "hook-env"
            hook = self.hook(f"import json,os; open('{output}', 'w').write(json.dumps(dict(os.environ)))")
            job = replace(self.job, hooks=dict(self.job.hooks, pre_backup=(hook,)))
            with patch.object(snapshot, "create", side_effect=OSError):
                self.invoke(job, expected=1)
            received = json.loads(output.read_text())
            self.assertEqual(received["HOME"], str(self.base))
            self.assertEqual(received["TZ"], "UTC")
            self.assertFalse({"OP_SERVICE_ACCOUNT_TOKEN", "RANDOM_KEY", "HTTP_PROXY",
                              "RCLONE_CONFIG_PASS"} & received.keys())
            self.assertTrue(self.result["hooks_executed"])
            self.assertEqual(self.result["hook_side_effects"], "unknown")

    def test_hook_process_start_failure(self):
        from engine.models import Hook
        hook = Hook((str(self.base / "absent"),), 1)
        self.invoke(replace(self.job, hooks=dict(self.job.hooks, pre_backup=(hook,))), expected=1)
        self.assertFalse(self.result["hooks_executed"])
        self.assertEqual(self.result["hook_side_effects"], "not_applicable")

    def test_namespace_redirect(self):
        (self.dest / "plain").symlink_to(self.src)
        with patch.object(Rclone, "run") as run:
            self.invoke(self.tree(), expected=1)
            run.assert_not_called()
        self.assertFalse((self.src / "mirror_tree").exists())


@skipUnless(shutil.which("rclone"), "requires real rclone")
class Integration(RestoreFixture):
    def test_history_across_shared_namespaces(self):
        legacy = self.dest / "old.tgz"
        legacy.write_bytes(b"untouched")
        other = replace(self.job, name="second")
        self.invoke(extra=(other,))
        archive, = self.snap.glob("*.tgz")
        self.assertTrue(list((self.snap.parent / "second").glob("*.tgz")))
        self.invoke(self.tree())
        self.invoke(self.tree("copy"))
        crypt = replace(self.job, destinations=(replace(self.disk, crypt=True),))
        with self.synthetic_op():
            (self.src / "sub/file").write_text("new encrypted revision")
            self.invoke(crypt)
            self.cli(action="list", job=self.tree())
            data = json.loads(self.output.getvalue())
            self.assertEqual(set(data["trees"]), {"plain/mirror_tree", "plain/copy_tree"})
            self.assertEqual({r["namespace"] for r in data["snapshots"]},
                             {"plain/snapshot_tgz", "crypt/snapshot_tgz"})
            self.assertIn("Ambiguous", self.cli(job=self.tree(), expected=1)["error"])
            self.cli("--id", archive.stem, job=crypt)
            self.assertEqual((self.target / "sub/file").read_text(), "private contents")
            encrypted = next(r for r in data["snapshots"] if r["namespace"].startswith("crypt"))
            self.cli("--date", encrypted["timestamp"], job=self.tree(), answer="YES")
            self.assertEqual((self.target / "sub/file").read_text(), "new encrypted revision")
        self.assertEqual(legacy.read_bytes(), b"untouched")

    def test_public_identifiers_and_hook_effects(self):
        job = replace(self.job, name="password-docs", destinations=(replace(self.disk, name="token"),))
        self.invoke(job)
        self.cli(job=job, action="list")
        item = json.loads(self.output.getvalue())["snapshots"][0]
        self.assertTrue(item["id"].startswith("password-docs-"))
        self.target.mkdir()
        (self.target / "sub").mkdir()
        (self.target / "sub/file").write_text("original")
        hook = self.hook("raise SystemExit(2)")
        failing = replace(job, hooks=dict(job.hooks, pre_restore=(hook,)))
        dry = self.cli("--dry-run", job=failing)
        self.assertFalse(dry["hooks_executed"])
        self.assertEqual(dry["hook_side_effects"], "not_applicable")
        failed = self.cli(job=failing, expected=1, answer="YES")
        self.assertTrue(failed["hooks_executed"])
        self.assertEqual(failed["hook_side_effects"], "unknown")
        self.assertFalse(failed["target_modified"])
        self.assertEqual((self.target / "sub/file").read_text(), "original")
        result = self.cli("--id", item["id"], job=job, answer="YES")
        self.assertEqual(result["name"], "token")
        self.assertEqual(result["backup_id"], item["id"])
        self.assertEqual(self.result["name"], "password-docs")
        self.assertIn(item["id"], self.err.getvalue())
        self.assertIn("from token", self.err.getvalue())
        self.assertNotIn("TEST_TOKEN", self.output.getvalue() + self.err.getvalue())

    def test_invisible_or_foreign_storage(self):
        crypt = replace(self.disk, crypt=True)
        job = self.tree(destinations=(crypt,))
        with self.synthetic_op():
            self.invoke(job)
            root = self.dest / "crypt/mirror_tree/docs"
            before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
            original = credentials.passwords
            with patch.object(credentials, "passwords", return_value=original()[::-1]):
                self.invoke(job, expected=1)
                self.cli(job=job, expected=1)
            (root / "unmanaged").touch()
            self.invoke(job, expected=1)
            self.assertTrue((root / "unmanaged").exists())
            for path, data in before.items():
                self.assertEqual(path.read_bytes(), data)
        self.snap.mkdir(parents=True)
        (self.snap / "foreign").touch()
        self.invoke(expected=1)
        self.assertEqual([p.name for p in self.snap.iterdir()], ["foreign"])

    def test_corrupt_flag_survives_history_expiration(self):
        self.invoke()
        archive, = self.snap.glob("*.tgz")
        stamp = "20010101T000000000000Z"
        old = self.snap / ("docs-" + stamp + "-" + "a"*32 + ".tgz")
        marker = archive.with_suffix(".json")
        data = json.loads(marker.read_text())
        marker.unlink()
        archive.rename(old)
        old.with_suffix(".json").write_text(json.dumps(data | dict(timestamp=stamp)))
        old.write_bytes(b"x"*old.stat().st_size)
        flag = old.with_suffix(".corrupt.json")
        self.cli(action="list")
        self.cli("--dry-run")
        self.assertFalse(flag.exists())
        result = self.cli(expected=1)
        self.assertEqual(result["corruption_markers"][0]["status"], "VERIFIED")
        self.assertEqual(json.loads(flag.read_text())["id"], old.stem)
        for folder in ("reports", "logs"):
            shutil.rmtree(self.root / folder)
        saved = {p: p.read_bytes() for p in self.snap.iterdir()}
        self.assertEqual(self.invoke()["purged"], 0)
        self.cli(action="list")
        data = json.loads(self.output.getvalue())
        self.assertEqual(len(data["snapshots"]), 1)
        self.assertEqual(data["rejected_candidates"][0]["id"], old.stem)
        self.cli("--id", old.stem, expected=1)
        self.assertEqual(saved, {p: p.read_bytes() for p in saved})
        flag.write_bytes(b"broken")
        self.assertEqual(self.invoke()["purged"], 0)
        self.assertTrue(old.exists())
        self.assertEqual(flag.read_bytes(), b"broken")

    def test_encrypted_flag(self):
        from engine import layout
        from engine.storage import Guard
        job = replace(self.job, destinations=(replace(self.disk, crypt=True),))
        with self.synthetic_op(), Guard() as guard:
            self.invoke(job)
            _, dest = layout.resolve(job, job.destinations[0])
            remote, _ = layout.open_remote(guard, dest)
            name = next(n for n in snapshot.listing(remote) if n.endswith(".tgz"))
            bad = self.base / "bad"
            bad.write_bytes(b"X" * snapshot.listing(remote)[name])
            remote.run("copyto", str(bad), remote.file(name), "--ignore-times")
            self.cli(job=job, expected=1)
            self.assertIn(name[:-4] + ".corrupt.json", snapshot.listing(remote))
            self.assertEqual(len(list(dest.path.iterdir())), 3)
            for path in dest.path.iterdir():
                self.assertNotIn("docs", path.name)
                self.assertTrue(path.read_bytes().startswith(b"RCLONE"))
            self.cli(action="list", job=job)
            self.assertFalse(json.loads(self.output.getvalue())["snapshots"])

    def test_marker_failure_and_transient_transfer(self):
        self.invoke()
        archive, = self.snap.glob("*.tgz")
        flag = archive.with_suffix(".corrupt.json")
        original = Rclone.run

        def truncate(remote, action, *args, **kwargs):
            result = original(remote, action, *args, **kwargs)
            if action == "copyto":
                from pathlib import Path
                Path(args[1]).write_bytes(b"truncated")
            return result
        with patch.object(Rclone, "run", truncate):
            self.cli(expected=1)
        self.assertFalse(flag.exists())
        archive.write_bytes(b"X"*archive.stat().st_size)
        with patch.object(snapshot, "mark", side_effect=RemoteError("TEST_TOKEN")):
            self.cli(expected=1)
        self.assertIn("Suspend retention", self.err.getvalue())
        self.assertNotIn("TEST_TOKEN", self.err.getvalue())
        self.assertFalse(flag.exists())

    def test_grouped_prepublication_failures(self):
        job = self.tree()
        self.invoke(job)
        self.target.mkdir()
        (self.target / "sub").mkdir()
        original_file = self.target / "sub/file"
        original_file.write_text("unchanged")
        original = Rclone.run
        for failure in ("copy", "check"):
            def stop(remote, action, *args, **kwargs):
                if action == failure:
                    if action == "copy":
                        os.kill(os.getpid(), signal.SIGTERM)
                    raise RemoteError()
                return original(remote, action, *args, **kwargs)
            with patch.object(Rclone, "run", stop):
                result = self.cli(job=job, answer="YES", expected=1)
            self.assertFalse(result["target_modified"])
            self.assertEqual(original_file.read_text(), "unchanged")
            self.assertFalse(list((self.root / "tmp").iterdir()))

    def test_large_bulk_roundtrip(self):
        for i in range(512):
            (self.src / f"payload-{i}").write_bytes(str(i).encode()*20)
        job = self.tree()
        self.invoke(job)
        calls = []
        original = Rclone.run

        def bulk(remote, action, *args, **kwargs):
            calls.append(action)
            return original(remote, action, *args, **kwargs)
        with patch.object(Rclone, "run", bulk):
            result = self.cli(job=job)
        self.assertEqual(calls.count("copy"), 1)
        self.assertEqual(calls.count("copyto"), 0)
        self.assertEqual(calls.count("check"), 2)
        self.assertEqual(result["verification"], "SUCCESS")
        for path in self.src.glob("payload-*"):
            self.assertEqual(path.read_bytes(), (self.target / path.name).read_bytes())

    def test_planned_and_final_graph(self):
        job = self.tree("copy")
        (self.src / "excluded.log").symlink_to("/outside")
        job = replace(job, exclude=("*.log", "*.log.rclonelink"))
        self.invoke(job)
        marker = tree.directory(self.copied) / tree.MARKER
        previous = marker.read_bytes()
        (self.src / "changed").touch()
        for folder, target in ((self.src, "/outside"), (self.src, "../escape"),
                               (self.copied, "bad")):
            bad = folder / "bad"
            bad.symlink_to(target)
            self.invoke(job, expected=1)
            self.assertEqual(marker.read_bytes(), previous)
            self.assertFalse((self.copied / "changed").exists())
            bad.unlink()
        original = Rclone.run

        def introduce(remote, action, *args, **kwargs):
            result = original(remote, action, *args, **kwargs)
            if action == "check":
                (self.copied / "late").symlink_to("../escape")
            return result
        with patch.object(Rclone, "run", introduce):
            result = self.invoke(job, expected=1)
        self.assertFalse(marker.exists())
        self.assertTrue((self.copied / "changed").exists())
        self.assertIn("partially modified", str(result["warnings"]))
