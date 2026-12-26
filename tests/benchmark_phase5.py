"""Opt-in local measurement. Run one case per interpreter to isolate peak RSS."""
import filecmp
import os
import json
import random
import resource
import shutil
import subprocess
import sys
import time
from collections import Counter
from dataclasses import replace
from unittest.mock import patch

from tests.test_restore import RestoreFixture


def measure(fmt, count, size, encryption):
    case = RestoreFixture()
    case.real_dependencies = True
    stats = {}
    calls = Counter()
    peak = 0
    start_process = subprocess.Popen

    def counted(args, *rest, **kwargs):
        nonlocal peak
        peak = max(peak, len(os.listdir("/proc/self/fd")))
        calls[args[1] if args[0] == "rclone" else args[0]] += 1
        return start_process(args, *rest, **kwargs)

    def timed(label, operation):
        calls.clear()
        start = time.perf_counter()
        operation()
        stats[label] = [round(time.perf_counter() - start, 3), calls.total(), dict(calls)]

    try:
        case.setUp()
        shutil.rmtree(case.src)
        case.src.mkdir()
        rng = random.Random(5)
        for index in range(count):
            with (case.src / str(index)).open("wb") as stream:
                for offset in range(0, size, 65536):
                    stream.write(rng.randbytes(min(size - offset, 65536)))
        job = case.tree() if fmt == "tree" else case.job
        job = replace(job, destinations=(replace(case.disk, crypt=encryption == "crypt"),))
        with case.synthetic_op(), patch.object(subprocess, "Popen", counted):
            timed("backup", lambda: case.invoke(job))
            timed("list", lambda: case.cli(action="list", job=job))
            timed("restore", lambda: case.cli(job=job))
        stats["sampled_fds"] = peak
        stats["verification"] = case.result["destinations"][0]["verification"]
        case.assertEqual(len(list(case.target.iterdir())), count)
        for path in case.src.iterdir():
            if not path.samefile(case.target / path.name):
                case.assertTrue(filecmp.cmp(path, case.target / path.name, shallow=False))
            else:
                raise AssertionError("Unexpected shared file")
        stats["KiB"] = [resource.getrusage(who).ru_maxrss for who in
                        (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]
    finally:
        case.doCleanups()
    print(fmt, count, size, encryption, json.dumps(stats))


if __name__ == "__main__":
    measure(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4])
