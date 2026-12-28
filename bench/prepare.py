"""Engine setup command: install the exact package snapshot and exercise the original."""

import json
import os
import shutil
import sys
from pathlib import Path

from baseline import command, executable
from engine import ROOTS, integer, invalid_number, require, unique_fields
from workload import BUILD, TEST, WORKLOADS


PACKAGE_DIR = "tuner-input"
PROGRAM = "./program"


def commands():
    blood = executable("blood")
    return {
        "build": [blood, *BUILD, PROGRAM],
        "test": [blood, *TEST],
        "probe": [PROGRAM, *WORKLOADS["tuner"].arguments],
    }


def decode(text):
    return json.loads(text, object_pairs_hook=unique_fields, parse_constant=invalid_number)


def verify(phase, stdout, stderr, edited=None):
    tuner = WORKLOADS["tuner"]
    if phase == "build":
        require(decode(stdout)["ok"] is True, "Release build failed")
    elif phase == "test":
        data = decode(stdout)
        tuner.verify_tests(stdout)
        require(data["requested_engine"] == "release" and all(integer(data[k]) for k in (
            "exit_code", "picked", "executed", "passed", "failed", "skipped", "refused", "cached", "omitted"
        )) and all(
            c["cached"] is False and c["engine"] == c["observation"]["engine"] == "release"
            and c["observation"]["stop"] == "Complete" and integer(c["observation"]["ran"])
            and c["observation"]["ran"] == 1
            for c in data["choices"]), "Expected uncached native executions")
    else:
        require(phase == "probe", "Unexpected verification phase")
        (edited or tuner).verify_output(stdout, stderr, edited=edited is not None)


def preparation_times(base, stdout, stderr):
    require(not stderr, "Unexpected setup diagnostic")
    timings = {}
    for (phase, argv), line in zip(commands().items(), stdout.splitlines(), strict=True):
        step = decode(line)
        require(step["phase"] == phase and step["argv"] == argv and integer(step["exit"]) and step["exit"] == 0
                and step["timed_out"] is False and integer(step["elapsed_ns"]) and step["elapsed_ns"] > 0
                and all(step["env"][k] == base["env"][k] for k in ROOTS), "Invalid seed execution")
        verify(phase, step["stdout"], step["stderr"])
        timings[phase + "_ns"] = step["elapsed_ns"]
    require(sum(timings.values()) <= base["run"]["duration_ns"], "Invalid seed timing")
    return timings


def main():
    in_place = sys.argv[1:] == ["--in-place"]
    source = Path.cwd() if in_place else shutil.copytree(Path(sys.argv[1]), Path.cwd() / PACKAGE_DIR)
    env = {key: os.environ[key] for key in (*ROOTS, "PATH", "HOME", "TZ", "LC_ALL", "BLOOD_CC",
           "BLOOD_STD_STORE", "BLOOD_OFFLINE", "BLOOD_DAEMON", "BLOOD_NO_VERDICT_CACHE")}
    if in_place:
        env["BLOOD_JOBS"] = "1"
    for phase, argv in commands().items():
        record = command(argv, source, env)
        if in_place:
            record.pop("cwd")
            record["env"] = {key: env[key] for key in ROOTS}
        print(json.dumps({"phase": phase, **record}), flush=True)
        if record["exit"]:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
