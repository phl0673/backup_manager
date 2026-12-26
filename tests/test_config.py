import copy
import unittest
from pathlib import Path

import yaml

from engine.config import ConfigError, HOOKS, load, parse
from engine.cron import valid_schedule


class Configuration(unittest.TestCase):
    def setUp(self):
        self.dest = dict(name="disk", dest="local", path="/archive/data")
        self.job = dict(name="data", source="/data", mode="snapshot", format="tgz",
                        destinations=[self.dest])
        self.root = dict(schedule="0 3 * * *", jobs=[self.job])

    def config(self):
        return parse(yaml.safe_dump(self.root))

    def invalid(self, pattern):
        with self.assertRaisesRegex(ConfigError, pattern):
            self.config()

    def test_syntax(self):
        for text in ("", "[", "---\n---", "!!python/object:foo {}", "1: a", "[]",
                     "jobs: &a [*a]", "jobs: !!bool broken", "!!map [a]",
                     '!!int ""', "!!timestamp invalid"):
            with self.subTest(text=text), self.assertRaises(ConfigError):
                parse(text)

    def test_duplicate_keys_aggregate(self):
        with self.assertRaises(ConfigError) as caught:
            parse("schedule: bad\nschedule: bad\njobs: [{name: a, name: b}]")
        self.assertEqual(str(caught.exception).count("Duplicate YAML key"), 2)
        self.assertIn("cron", str(caught.exception))

    def test_unknown_all_levels(self):
        self.root.update(extra=True, defaults={"extra": True})
        self.job.update(extra=True, pre_restore=[dict(command=["test"], extra=True)])
        self.dest.update(extra=True)
        with self.assertRaises(ConfigError) as caught:
            self.config()
        self.assertEqual(str(caught.exception).count("unknown field"), 5)

    def test_required(self):
        for data, keys in [(self.root, "schedule jobs"), (self.job, "name source mode format destinations"),
                           (self.dest, "name path dest")]:
            for key in keys.split():
                with self.subTest(key=key):
                    value = data.pop(key)
                    self.invalid(key + " is required")
                    data[key] = value

    def test_types(self):
        for data, key, value in [(self.root, "defaults", []), (self.root, "jobs", {}),
                                 (self.job, "enabled", 1), (self.job, "verify", "false"),
                                 (self.job, "exclude", [None]), (self.job, "destinations", []),
                                 (self.dest, "crypt", None), (self.dest, "dest", "s3"),
                                 (self.dest, "name", "../bad"), (self.job, "name", "-x")]:
            with self.subTest(key=key):
                original = data.copy()
                data[key] = value
                self.invalid(key)
                data.clear()
                data.update(original)

    def test_builtin_defaults(self):
        config = self.config()
        job = config.jobs[0]
        self.assertTrue(job.enabled and job.verify and job.destinations[0].crypt)
        self.assertEqual((config.log_retention_days, job.retention_days), (30, 30))
        self.assertFalse(config.warnings)

    def test_inheritance(self):
        self.root.update(defaults=dict(crypt=False, verify=False, retention_days=7),
                         log_retention_days=0)
        job = self.config().jobs[0]
        self.assertFalse(job.verify)
        self.assertFalse(job.destinations[0].crypt)
        self.assertEqual(job.retention_days, 7)
        self.job.update(verify=True, retention_days=0)
        self.dest.update(crypt=True)
        job = self.config().jobs[0]
        self.assertTrue(job.verify and job.destinations[0].crypt)
        self.assertEqual(job.retention_days, 0)
        self.assertEqual(self.config().log_retention_days, 0)

    def test_retention_types(self):
        self.root["defaults"] = {}
        for data, key in [(self.root, "log_retention_days"), (self.job, "retention_days"),
                          (self.root["defaults"], "retention_days")]:
            for value in (True, -1, 0.1, "7", None):
                data[key] = value
                self.invalid(key)
                del data[key]

    def test_modes(self):
        self.root["defaults"] = dict(retention_days=9)
        for mode in ("copy", "mirror", "snapshot", "unknown"):
            for fmt in ("tree", "tgz", "zip"):
                self.job.update(mode=mode, format=fmt)
                with self.subTest(mode=mode, fmt=fmt):
                    if (mode, fmt) in (("copy", "tree"), ("mirror", "tree")):
                        self.assertIsNone(self.config().jobs[0].retention_days)
                        self.job["retention_days"] = 0
                        self.invalid("forbidden")
                        del self.job["retention_days"]
                    elif (mode, fmt) == ("snapshot", "tgz"):
                        self.assertEqual(self.config().jobs[0].retention_days, 9)
                    else:
                        self.invalid("mode/format")

    def test_names_and_cross_job_overlap(self):
        other = copy.deepcopy(self.job)
        self.root["jobs"].append(other)
        self.invalid("duplicate")
        other.update(name="other", enabled=False)
        self.config()
        other["destinations"][0]["path"] = "/archive/data/nested"
        self.invalid("overlaps")
        other["destinations"][0]["path"] = "/other"
        self.config()
        other["source"] = "/archive"
        self.invalid("overlaps")
        self.job["destinations"].append(dict(self.dest, path="/new"))
        self.invalid("duplicate")

    def test_local_paths(self):
        for path in ("/", "", ".", "relative", "/a/../b", "/a//b", "/data", "/data/out",
                     "/bad\nname", "remote:foo", "/a/./b"):
            with self.subTest(path=path):
                self.dest.update(path=path)
                self.invalid("unsafe|overlaps")
        self.dest.update(path="/database")
        self.job.update(source="~/docs")
        self.assertEqual(self.config().jobs[0].source, Path.home() / "docs")
        self.job.update(source="../data")
        self.invalid("unsafe")

    def test_missing_mount_declarations(self):
        for base in ("/mnt", "/media", "/run/media"):
            self.dest["path"] = base + "/disk/data"
            self.invalid("required_mount")
        self.dest["path"] = "/archives"
        self.job["source"] = "/mnt/photos"
        self.invalid("required_mount")

    def test_mount_scope(self):
        self.job.update(required_mount="/else")
        self.dest.update(required_mount="/archive2")
        self.invalid("source outside")
        self.invalid("path outside")
        self.dest.update(dest="gdrive", path="folder")
        self.invalid("requires local")

    def test_cloud_paths(self):
        self.dest.update(dest="gdrive")
        for path in ("/root", "~", "../x", "a/..", "drive:folder", "-flag", "."):
            self.dest.update(path=path)
            self.invalid("unsafe")
        self.dest.update(path="folder")
        self.job["destinations"].append(dict(self.dest, name="two", path="folder/x"))
        self.invalid("overlaps")

    def test_hooks(self):
        for key in HOOKS:
            self.job[key] = [dict(command=["a"]), dict(command=["b", "c"], timeout=1)]
            hooks = self.config().jobs[0].hooks[key]
            self.assertEqual([h.timeout for h in hooks], [300, 1])
            for bad in ["a", [[]], [{}]] + [dict(command=item) for item in ("a", [], [1], [""])]:
                self.job[key] = [bad]
                self.invalid(key)
            for value in (False, 0, -1, 1.5, "1"):
                self.job[key] = [dict(command=["a"], timeout=value)]
                self.invalid("timeout")
            del self.job[key]

    def test_unsafe_mounts_are_reported_together(self):
        self.job["required_mount"] = "/"
        self.dest["required_mount"] = "/archive/../archive"
        with self.assertRaises(ConfigError) as caught:
            self.config()
        self.assertEqual(str(caught.exception).count("required_mount is unsafe"), 2)

    def test_cron(self):
        for value in ("0 0 * * *", "*/15 0,12 1-30/2 jan-mar Mon-Fri", "59 23 31 12 7"):
            self.assertTrue(valid_schedule(value), value)
        for value in ("", "@daily", "* * * *", "0 0 * * * cmd", "60 * * * *", "0 24 * * *",
                      "* * 0 * *", "* * * 13 *", "* * * * 8", "*/0 * * * *", "5-2 * * * *",
                      "0, * * * *", "*,15 * * * *", "0 0 * * mon\n", "0 0 * * ?", "* * * * */-2"):
            self.assertFalse(valid_schedule(value), value)

    def test_example(self):
        self.assertTrue(load(Path(__file__).parents[1] / "config.example.yaml").warnings)
