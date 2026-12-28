"""Private CLI reports. Keep rollback handles until the single output attempt returns."""

import json
import os
from pathlib import Path
import secrets
import signal
import stat
import sys
import time

from engine import require


DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
OUTPUT_SECONDS = 1
LEDGERS = ("operations.jsonl", "admission.jsonl")


def directory(path):
    """Open every component without following links, including the output parent."""
    path = path.absolute()
    require(".." not in path.parts, "Use a canonical evidence path")
    fd = os.open("/", DIRECTORY)
    try:
        for name in path.parts[1:]:
            child = os.open(name, DIRECTORY, dir_fd=fd)
            parent, fd = fd, child
            os.close(parent)
        return fd
    except BaseException:
        os.close(fd)
        raise


def output_parent(path, checkout, parser):
    path = path.absolute()
    try:
        require(not path.is_relative_to(checkout), "Output inside checkout")
        os.close(directory(path))
    except (OSError, ValueError):
        parser.error("Choose an existing results directory outside the checkout without symlinks or '..'")
    return path


def private(info, mode):
    require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == mode,
            "Evidence ownership or permissions changed")


def write_once(output, text):
    """Keep the CLI verdict out of buffers that Python flushes again on exit."""
    if output is sys.__stdout__ or output is sys.__stderr__:
        data = text.encode(output.encoding, output.errors)
        require(os.write(output.fileno(), data) == len(data), "Short terminal write")
    else:
        require(output.write(text) == len(text), "Short terminal write")
        output.flush()


class Evidence:
    def __init__(self):
        self.path = None
        self.folders = {}
        self.files = {}
        self.contents = {}
        self.interrupted = None
        self.working = True
        self.attempted = False
        self.recovering = False
        self.timed = False

    def interrupt(self, number, frame):
        if number == signal.SIGALRM and self.timed:
            self.timed = False
            raise TimeoutError("Evidence deadline exceeded")
        if self.attempted:
            return
        self.interrupted = number
        if self.working:
            self.working = False
            raise TimeoutError("Experiment interrupted")

    def __enter__(self):
        self.previous = {s: signal.signal(s, self.interrupt)
                         for s in (signal.SIGINT, signal.SIGTERM, signal.SIGALRM)}
        return self

    def __exit__(self, kind, value, trace):
        signal.setitimer(signal.ITIMER_REAL, 0)
        try:
            if kind is not None:
                self.withdraw()
            self.close()
        finally:
            for number, handler in self.previous.items():
                signal.signal(number, handler)

    def close(self):
        for file in self.files.values():
            try:
                file.close()
            except OSError:
                print("Could not release evidence rollback handle.", file=sys.stderr)
        while self.folders:
            try:
                _, fd = self.folders.popitem()
                os.close(fd)
            except OSError:
                print("Could not release evidence directory.", file=sys.stderr)

    def create(self, parent):
        fd = directory(parent)
        try:
            name = "work." + secrets.token_hex(8)
            os.mkdir(name, 0o700, dir_fd=fd)
            self.folders[""] = os.open(name, DIRECTORY, dir_fd=fd)
            self.path = parent.absolute() / name
        finally:
            os.close(fd)
        self.check()
        return self.path

    def attach(self, path):
        self.folders[""] = directory(path)
        self.path = path.absolute()
        self.check()

    def pinned_path(self):
        self.check()
        return Path(f"/proc/self/fd/{self.folders['']}")

    def subdirectory(self, name):
        self.check()
        require(name in ("logs", "public") and "" in self.folders, "Invalid evidence directory")
        os.mkdir(name, 0o700, dir_fd=self.folders[""])
        fd = os.open(name, DIRECTORY, dir_fd=self.folders[""])
        self.folders[name] = fd
        self.check()

    def open_log(self, name, mode):
        require("/" not in name and mode in ("xb", "rb"), "Invalid log request")
        self.check()

        def opener(leaf, flags):
            return os.open(leaf, flags | os.O_NOFOLLOW, 0o600, dir_fd=self.folders["logs"])

        return open(name, mode, opener=opener)

    def operation(self, line, *, name="operations.jsonl"):
        require(name in LEDGERS, "Invalid operation ledger")
        self.check()
        if name not in self.files:
            self._create_file(name)
        file = self.files[name]
        require(file.write(line) == len(line), "Short operation record")

    def check(self):
        require(self.path is not None, "No evidence directory")
        for subdir, fd in self.folders.items():
            current = directory(self.path / subdir)
            try:
                info = os.fstat(fd)
                private(info, 0o700)
                require(os.path.samestat(info, os.fstat(current)), "Evidence directory moved")
            finally:
                os.close(current)
        self.check_files()

    def check_files(self):
        for name, file in self.files.items():
            folder, leaf = os.path.split(name)
            fd = file.fileno()
            info = os.fstat(fd)
            private(info, 0o400 if folder else 0o600)
            require(info.st_nlink == 1 and os.readlink(f"/proc/self/fd/{fd}") == str(self.path / name),
                    "Evidence file moved")
            if folder in self.folders:
                entry = os.stat(leaf, dir_fd=self.folders[folder], follow_symlinks=False)
                require(os.path.samestat(info, entry), "Evidence file replaced")
            if name in LEDGERS:
                require(info.st_size == file.tell(), "Operation ledger changed")
                continue
            data = self.contents[name]
            require(info.st_size == len(data) and os.pread(fd, len(data), 0) == data,
                    "Evidence contents changed")

    def save(self, name, data):
        require(name in ("experiment.json", "result.json", "inputs.json"), "Unknown evidence file")
        self._write(name, (json.dumps(data, indent=2, allow_nan=False) + "\n").encode())

    def page(self, text):
        if "public/index.html" not in self.files and "public" not in self.folders:
            self.subdirectory("public")
        self._write("public/index.html", text.encode())

    def _create_file(self, name):
        folder, leaf = os.path.split(name)
        require(folder in self.folders, "Closed evidence directory")
        flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_RDWR
        fd = os.open(leaf, flags, 0o400 if folder else 0o600, dir_fd=self.folders[folder])
        self.files[name] = os.fdopen(fd, "r+b", buffering=0)
        self.contents[name] = b""

    def _write(self, name, data):
        if not self.recovering or name not in self.files:
            self.check()
        else:
            require(os.fstat(self.files[name].fileno()).st_size == 0, "Evidence was not withdrawn")
        if name not in self.files:
            self._create_file(name)
        fd = os.dup(self.files[name].fileno())
        try:
            os.ftruncate(fd, 0)
            self.contents[name] = data
            require(os.pwrite(fd, data, 0) == len(data), "Short evidence write")
            if not self.working or name == "inputs.json":
                os.fsync(fd)
        finally:
            os.close(fd)
        if not self.recovering:
            self.check()

    def withdraw(self):
        """Invalidate only our open verdicts, including renamed or detached originals."""
        self.recovering = True
        for name, file in self.files.items():
            if name not in ("experiment.json", "result.json", "public/index.html"):
                continue
            try:
                fd = file.fileno()
                size = os.fstat(fd).st_size
                expected = self.contents[name]
                if size > len(expected) or os.pread(fd, size, 0) != expected[:size]:
                    print(f"Preserving changed {name}.", file=sys.stderr)
                    continue
                os.ftruncate(fd, 0)
                self.contents[name] = b""
            except OSError:
                print(f"Could not withdraw {name}.", file=sys.stderr)

    def arm(self, deadline=None):
        if deadline is None:
            deadline = time.monotonic() + OUTPUT_SECONDS
        remaining = deadline - time.monotonic()
        require(remaining > 0, "Evidence deadline exceeded")
        self.timed = True
        signal.setitimer(signal.ITIMER_REAL, remaining)
        return deadline

    def disarm(self, deadline=None):
        if deadline is not None:
            require(self.timed and time.monotonic() < deadline, "Output deadline exceeded")
        self.timed = False
        signal.setitimer(signal.ITIMER_REAL, 0)

    def finish(self, publish, recover, output, ready=lambda: True, deadline=None):
        self.working = False
        self.disarm()
        try:
            require(not self.interrupted, "Experiment interrupted")
            if deadline is not None:
                self.arm(deadline)
            text = publish()
            self.check()
            for name in LEDGERS:
                if name not in self.files:
                    continue
                operations = self.files.pop(name)
                try:
                    os.fsync(operations.fileno())
                finally:
                    operations.close()
            while self.folders:
                _, fd = self.folders.popitem()
                os.close(fd)
            self.check_files()
            require(ready(), "Publication deadline exceeded")
            self.disarm()
            self.attempted = True
            require(not self.interrupted, "Evidence publication interrupted")
        except (OSError, ValueError, KeyboardInterrupt):
            self.disarm()
            self.withdraw()
            text = recover()
            self.attempted = True
        if text is None:
            return
        try:
            deadline = self.arm(deadline)
            write_once(output, text)
            if not self.recovering:
                self.check_files()
            self.disarm(deadline)
        except (OSError, ValueError, KeyboardInterrupt):
            self.disarm()
            if not self.recovering:
                self.withdraw()
                recover()
            print("Terminal output or final evidence check failed; no retry.", file=sys.stderr)
