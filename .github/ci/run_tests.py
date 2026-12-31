"""Runs "python -m unittest discover -s tests -v" in the current folder and reports the
result, including every skipped test, as annotations of the run.

run_tests.py                          the whole suite
run_tests.py --repeat 5 NAME ...      only these test files, 5 times
"""

import argparse
import os
import sys
import time
import unittest
from collections import Counter
from pathlib import Path

# These start real programs, send real signals or use real connections. They may not be skipped.
REQUIRED = ("test_owned_process", "test_proxy_shutdown", "test_ffmpeg_paths")


class Result(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.passed = []

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed.append(test.id())


def annotate(kind, title, lines):
    text = "\n".join(lines).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::{kind} title={title}::{text}", flush=True)


def run(names):
    argv = ["python -m unittest"]
    argv += [*names, "-v"] if names else ["discover", "-s", "tests", "-v"]
    runner = type("Runner", (unittest.TextTestRunner,), {"resultclass": Result})
    return unittest.main(module=None, argv=argv, testRunner=runner, exit=False).result


parser = argparse.ArgumentParser()
parser.add_argument("--repeat", type=int, default=1)
parser.add_argument("names", nargs="*")
options = parser.parse_args()
sys.path[0] = os.getcwd()  # as with python -m unittest
if options.names:
    sys.path.insert(0, str(Path("tests").resolve()))

lines, failures, problems = [], Counter(), []
for _ in range(options.repeat):
    began = time.monotonic()
    result = run(options.names)
    sys.stderr.flush()
    counts = Counter(test.split(".")[0] for test in result.passed)
    lines.append(
        f"{result.testsRun} tests in {time.monotonic() - began:.1f} s: {len(result.passed)} passed, "
        f"{len(result.failures)} failures, {len(result.errors)} errors, {len(result.skipped)} skipped"
    )
    for test, trace in result.failures + result.errors:
        failures[test.id()] += 1
        annotate("error", str(test).split(" ")[0], [trace[-3500:]])
    for test, reason in result.skipped:
        lines.append(f"SKIPPED {test.id()}: {reason}")
        if test.id().split(".")[0] in REQUIRED:
            problems.append(f"{test.id()} must not be skipped here: {reason}")
    for name in options.names or REQUIRED:
        if Path("tests", name + ".py").exists() or options.names:
            lines.append(f"  {name}: {counts[name]} passed")
            if not counts[name]:
                problems.append(f"no test of {name} passed")
    if not result.testsRun:
        problems.append("no tests ran")

annotate("notice", "Test results", lines)
for problem in problems:
    annotate("error", "Not executed", [problem])
if failures:
    annotate("error", "Failed tests", [f"{count} of {options.repeat}: {name}" for name, count in failures.items()])
sys.exit(bool(failures or problems))
