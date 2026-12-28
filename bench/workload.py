"""Local Blood workloads. The edit and the output oracle are independent."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MAIN = "src/main.blood"
BUILD = ("--frozen", "--json", "build", "--release", "-o")
TEST = ("--frozen", "--json", "test", "--release", "--engine", "native")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@dataclass(frozen=True)
class Workload:
    directory: str
    files: tuple[str, ...]
    before: str
    after: str
    arguments: tuple[str, ...]
    original: str
    edited: str
    tests: tuple[str, ...]

    def snapshot(self, destination: Path) -> dict[str, str]:
        destination.mkdir()
        for name in self.files:
            path = ROOT / self.directory / name
            if path.resolve() != path or not path.is_file():
                raise ValueError(f"Expected a regular source file: {path}")
            target = destination / name
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(path.read_bytes())
        return self.hashes(destination)

    def hashes(self, source: Path) -> dict[str, str]:
        return {name: digest(source / name) for name in self.files}

    def edit(self, source: Path) -> None:
        path = source / MAIN
        data = path.read_bytes()
        if data.count(self.before.encode()) != 1 or self.after.encode() in data:
            raise ValueError(f"Expected exactly one edit site in {path}")
        path.write_bytes(data.replace(self.before.encode(), self.after.encode()))

    def verify_output(self, stdout: str, stderr: str, edited: bool) -> None:
        expected = self.edited if edited else self.original
        if stderr or stdout != expected:
            raise ValueError(
                f"Stale or incorrect output: expected {expected!r}, got {stdout!r}, {stderr!r}"
            )

    def verify_tests(self, stdout: str) -> None:
        result = json.loads(stdout)
        count = len(self.tests)
        if not (
            result["ok"] is True and result["release"] is True and result["exit_code"] == 0
            and result["picked"] == result["executed"] == result["passed"] == count
            and all(result[key] == 0 for key in ("failed", "skipped", "refused", "cached", "omitted"))
            and sorted(item["name"] for item in result["choices"]) == sorted(self.tests)
        ):
            raise ValueError("Expected the complete, uncached release test suite")


PACKAGE = ("package.blood", "package.lock", MAIN)
USAGE = (
    "\n\nUsage: sangulum [OPTIONS]\n\nOptions:\n"
    "  -h, --help     Print help\n"
    "  -V, --version  Print version\n"
    "\nSelf-build experiments:\n"
    "  sangulum agent --sprite-model PROVIDER/MODEL   Choose trials with Pi\n"
    "  sangulum agent --offline                       Run the deterministic control\n"
    "  sangulum tune --help                           Compare worker counts\n"
)
WORKLOADS = {
    "fixture": Workload(
        directory="fixtures/tiny",
        files=PACKAGE,
        before="twice(21)",
        after="twice(22)",
        arguments=(),
        original="42\n",
        edited="44\n",
        tests=("tiny.doubles zero and a positive input",),
    ),
    "tuner": Workload(
        directory=".",
        files=(*PACKAGE, "src/main_tests.blood"),
        before="Sangulum Build Tuner",
        after="Sangulum Build Probe",
        arguments=("--help",),
        original="Sangulum Build Tuner" + USAGE,
        edited="Sangulum Build Probe" + USAGE,
        tests=(
            "sangulum.agent and tune require the project shell",
            "sangulum.help describes the available flags",
            "sangulum.no arguments shows help",
            "sangulum.unknown flags report a usage error on stderr",
            "sangulum.version prints one line to stdout",
        ),
    ),
}
