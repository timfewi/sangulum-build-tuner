"""Engine setup command: install the exact package snapshot and exercise the original."""

import json
import os
import shutil
import sys
from pathlib import Path

from baseline import command, executable
from engine import ROOTS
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
