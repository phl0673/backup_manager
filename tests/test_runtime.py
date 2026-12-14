import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from engine.cli import main
from engine.models import Destination, Job
from engine.paths import preflight
from engine.runtime import Busy, Exit, Outcome, Report, exclusive_lock, redact

ROOT = Path(__file__).parents[1]


class Fixtures(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "source"
        self.target = self.root / "target"
        self.source.mkdir()
        self.target.mkdir()

    def check(self, source_mount=None, dest_mount=None):
        d = Destination("disk", "local", self.target / "new", dest_mount, False)
        job = Job("example", True, self.source, source_mount, "mirror", "tree",
                  (d,), True, None, (), {})
        preflight(job, d)
        self.assertFalse(d.path.exists())

    def test_absent_mounts_existing_dirs(self):
        self.check()
        with self.assertRaises(OSError):
            self.check(self.source)
        with self.assertRaises(OSError):
            self.check(None, self.target)
        self.assertFalse((self.target / "new").exists())

    def test_mock_mounts(self):
        with patch("engine.paths.mounts.live", return_value=(1, "disk", "ext4", self.root.stat().st_dev)):
            self.check(self.root)
            with self.assertRaises(FileNotFoundError):
                self.check(self.root, self.root)
            with patch("os.access", return_value=False), self.assertRaises(OSError):
                self.check(self.root)
            with patch("os.access", side_effect=[True, False]), self.assertRaises(OSError):
                self.check()

    def test_destination_outside_available_mount(self):
        with patch.object(Path, "is_mount", return_value=True):
            with self.assertRaisesRegex(OSError, "Outside required mount"):
                self.check(dest_mount=self.source)
        self.assertFalse((self.target / "new").exists())

    def test_remote_preflight_still_requires_local_source(self):
        remote = Destination("cloud", "gdrive", Path("Backups/data"), None, True)
        job = Job("example", True, self.source, None, "copy", "tree",
                  (remote,), True, None, (), {})
        preflight(job, remote)
        self.source.rmdir()
        with self.assertRaises(FileNotFoundError):
            preflight(job, remote)

    def test_missing_source(self):
        self.source = self.root / "missing"
        with self.assertRaises(OSError):
            self.check()

    def test_symlinks(self):
        (self.target / "new").symlink_to(self.source)
        with self.assertRaises(OSError):
            self.check()
        (self.root / "alias").symlink_to(self.source)
        self.source = self.root / "alias"
        with self.assertRaises(OSError):
            self.check(self.source)

    def test_process_lock(self):
        lock = self.root / "test.lock"
        code = """
import sys, time
from engine.runtime import exclusive_lock
with exclusive_lock(sys.argv[1]):
    print('locked', flush=True)
    time.sleep(10)
"""
        with subprocess.Popen([sys.executable, "-c", code, str(lock)], cwd=ROOT,
                              stdout=subprocess.PIPE, text=True) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(), "locked")
                with self.assertLogs(level="WARNING"), self.assertRaises(Busy):
                    with exclusive_lock(lock):
                        self.fail("concurrent lock acquired")
            finally:
                child.kill()
                child.wait(timeout=3)
        with exclusive_lock(lock):
            self.assertEqual(lock.stat().st_mode & 0o777, 0o600)
        with exclusive_lock(lock):
            pass

    def test_invalid_cli_no_effects(self):
        config = self.root / "config.yaml"
        config.write_text(f"""schedule: invalid
jobs:
  - name: bad
    source: {self.source}
    mode: mirror
    format: tree
    destinations: [{{name: disk, dest: local, path: {self.target}/new}}]
    pre_backup: [{{command: [dummy, SENTINEL]}}]
    password: SENTINEL
""")
        before = config.read_bytes()
        with patch("subprocess.Popen") as popen, patch("os.system") as system, \
                patch("fcntl.flock") as flock, patch("os.open") as opened, \
                redirect_stderr(StringIO()) as err:
            self.assertEqual(main(argv=["validate", "--config", str(config)]), Exit.INVALID)
            for mock in (popen, system, flock, opened):
                mock.assert_not_called()
        self.assertIn("cron", err.getvalue())
        self.assertIn("unknown field", err.getvalue())
        self.assertNotIn("SENTINEL", err.getvalue())
        self.assertEqual(config.read_bytes(), before)
        self.assertEqual(set(self.root.rglob("*")), {config, self.source, self.target})

    def test_entry_points(self):
        cases = [
            ("backup", "validate --config config.example.yaml", 0),
            ("backup", "validate --config missing.yaml", 2),
            ("backup", f"install --config {self.root}/absent.yaml", 2), ("backup", "status", 0), ("backup", "history", 0),
            ("backup", "run --config missing.yaml", 2), ("backup", "run docs --dry-run --config missing.yaml", 2),
            ("restore", "list docs", 3),
            ("restore", "run docs --date 2025-01-01 --from a --target b --dry-run", 3),
            ("restore", "run docs --latest", 3),
            ("restore", "run docs --latest --date today", 2),
            ("restore", "run docs --force", 2),
        ]
        for script, args, expected in cases:
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, script + ".py", *args.split()],
                                        cwd=ROOT, capture_output=True, text=True)
                self.assertEqual(result.returncode, expected, result.stderr)
                if expected == 3:
                    self.assertIn("not implemented", result.stderr)
                if expected == 0 and args.startswith("validate"):
                    self.assertIn("WARNING", result.stderr)

    def test_yaml_error_privacy(self):
        config = self.root / "invalid.yaml"
        for contents in (b"password: [SENTINEL", b"\xffSENTINEL", b"key: SENTINEL\x00"):
            config.write_bytes(contents)
            with redirect_stderr(StringIO()) as err:
                self.assertEqual(main(argv=["validate", "--config", str(config)]), Exit.INVALID)
            self.assertNotIn("SENTINEL", err.getvalue())

    def test_report_rejects_disposition_as_status(self):
        with self.assertRaisesRegex(ValueError, "Invalid execution status"):
            Report("backup").finish("rejected")

    def test_report_and_redaction(self):
        report = Report("backup")
        report.jobs.append(Outcome("docs", "FAILED", destinations=[Outcome("disk", "FAILED")]))
        with self.assertLogs(level="WARNING") as logs:
            report.issue("password2=SENTINEL")
            report.issue("failed SENTINEL", error=True, secrets=["SENTINEL"])
        raw = report.finish("FAILED", disposition="rejected")
        self.assertNotIn("SENTINEL", raw + str(logs.output))
        data = json.loads(raw)
        self.assertEqual(data["disposition"], "rejected")
        self.assertEqual(data["jobs"][0]["destinations"][0]["name"], "disk")
        self.assertGreaterEqual(data["duration_seconds"], 0)
        self.assertEqual(len(data["errors"]), 1)
        self.assertEqual(len(data["warnings"]), 1)
        for msg in ("--token SENTINEL", "https://u:SENTINEL@host", "Authorization: Bearer SENTINEL"):
            self.assertNotIn("SENTINEL", redact(msg))
