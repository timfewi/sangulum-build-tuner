"""Fixed AnTT workload, executed inside one private directory object."""

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

from baseline import command
from engine import integer, invalid_number, require, unique_fields
from workload import digest


SOURCE = Path("/source/antt")
STATE = Path("/work/state")
PACKAGE = Path("crates/antt-text")
LEXER = PACKAGE / "src/lexer.rs"
EXAMPLE = "sangulum_diagnostics"
PROBE = PACKAGE / f"examples/{EXAMPLE}.rs"
OBSERVER = Path(__file__).with_name(PROBE.name)
PROBE_SHA = "6927c4d2f35449df2f676da10d2e51a6de40a39946e367f4a9c6b823dfdc0124"
LEXER_SHA = "cbc1f8b0a70a4a4b2acb3227d24d16be1573783e1bb1af0be53533f58b03eab0"
LOCK_SHA = "c8c347f6a3fadb2ff47ae90d5407c86db8d345a13157a2f02df9d7765ea49447"
SOURCE_SHA = "4e5398c41936629d64a386920c6a124f3191c3e17edb7a5ac92ec0ae88ff33f2"
EDITS = (
    ("Arrow", "arrow", "→", "0:3"), ("Lambda", "lambda", "λ", "4:6"),
    ("Max", "maximum", "⊔", "7:10"), ("MapsTo", "maps to", "↦", "11:14"),
    ("And", "conjunction", "∧", "15:18"), ("Or", "disjunction", "∨", "19:22"),
    ("Top", "top", "⊤", "23:26"), ("Bot", "bottom", "⊥", "27:30"),
)
SUITES = {
    "antt_text": (162, "5ca5a8ea173a524b06acf2b53a236d532612bb90971ba5233ea6bd1b08ee192c"),
    "a_scratch_id_is_issued_once": (28, "ced1c3138f8149ce932d8ed33111b7ff5b542ece9b49e71c232b86cbb0677ee6"),
    "antt_text_doors": (309, "2178643f1cbb5784a457475a95a63577c4d0fb946280ad476aaea53b41ee19aa"),
    "every_list": (1, "4e91e66ed723bba710eb9d586723979372e20be90efeda84fc3168c17a3ea783"),
    "two_kernels": (2, "39d771f410ef4889e650c5a3d08c8c1b1c50ee8581886622e62c24b86255e76a"),
    "docs": (4, "2071e5cd300bc7b356dcd895a35cf2066c7a085a1784233d17be145ecafa101d"),
}
TEST_SHA = "d2c90f70e621cd708aca924cf2fa9260225ff463f5c9631a537c43d872a1f88e"
TARGETS = {
    "library": "src/lib.rs", "antt_text": "src/lib.rs",
    "a_scratch_id_is_issued_once": "tests/a_scratch_id_is_issued_once/main.rs",
    "antt_text_doors": "tests/doors/main.rs", "every_list": "tests/every_list.rs",
    "two_kernels": "tests/two_kernels.rs", EXAMPLE: f"examples/{EXAMPLE}.rs",
}
CARGO = ["cargo", "test", "--frozen", "--package", "antt-text"]
BUILD = CARGO + ["--no-run", "--message-format=json"]
TEST = CARGO + ["--message-format=json"]
CONFIG = ('[source.crates-io]\nreplace-with="frozen-vendor"\n[source.frozen-vendor]\n'
          'directory="/vendor"\n[net]\noffline=true\n')
DIRS = dict(CARGO_HOME="cargo", CARGO_TARGET_DIR="target", CARGO_BUILD_BUILD_DIR="build",
            ANTT_CACHE_DIR="antt", HOME="home", TMPDIR="tmp")


def decode(text):
    return json.loads(text, object_pairs_hook=unique_fields, parse_constant=invalid_number)


def variant(original, index):
    require(hashlib.sha256(original).hexdigest() == LEXER_SHA and index in range(8), "Wrong edit input")
    key, label, glyph, _ = EDITS[index]
    old = f'Tok::{key} => "`{glyph}`".into(),'
    require(original.count(old.encode()) == 1, "Ambiguous edit")
    return original.replace(old.encode(), old.replace('"`', f'"{label} `').encode())


def expected(index):
    return "".join(f"{span}:{label + ' ' if i == index else ''}`{glyph}`\n"
                   for i, (_, label, glyph, span) in enumerate(EDITS))


def regular(path):
    require(path.is_absolute() and path.resolve(strict=True) == path and path.is_file()
            and path.stat().st_nlink == 1, "Expected independent regular file")
    return path


def files(root):
    require(root.is_absolute() and root.resolve(strict=True) == root and root.is_dir(), "Bad tree root")
    todo = [root]
    while todo:
        for path in todo.pop().iterdir():
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                todo.append(path)
            else:
                yield path, info


def fingerprint(root, *, source=False, edit=None):
    """Hash relative names and typed contents. Never follow the source's tracked symlinks."""
    result = hashlib.sha256()
    if edit is not None:
        original = (SOURCE / LEXER).read_bytes()
        require(regular(root / LEXER).read_bytes() == variant(original, edit)
                and digest(regular(root / PROBE)) == PROBE_SHA, "Wrong edited sources")
    for path, info in sorted(files(root)):
        name = path.relative_to(root)
        if edit is not None and name == PROBE:
            continue
        if source and stat.S_ISLNK(info.st_mode):
            body = b"L" + os.readlink(path).encode()
        else:
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Linked or special file")
            body = b"F" + (original if edit is not None and name == LEXER else path.read_bytes())
        result.update(name.as_posix().encode() + b"\0" + hashlib.sha256(body).digest())
    return result.hexdigest()


def sources(root, index=None):
    require(fingerprint(root, source=True, edit=index) == SOURCE_SHA, "Unexpected source tree")
    require(digest(regular(root / "Cargo.lock")) == LOCK_SHA, "Wrong dependency lock")
    if index is None:
        require(not os.path.lexists(root / PROBE) and digest(regular(root / LEXER)) == LEXER_SHA,
                "Expected unmodified source")


def edit(root, index):
    path = regular(root / LEXER)
    path.write_bytes(variant(path.read_bytes(), index))
    probe = root / PROBE
    probe.parent.mkdir()
    require(probe.parent.resolve() == probe.parent and digest(OBSERVER) == PROBE_SHA, "Wrong observer")
    with probe.open("xb") as out:
        out.write(OBSERVER.read_bytes())


def aliases(xdg):
    groups = {}
    for directory in ("build", "target"):
        for path, info in files(xdg / directory):
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and not info.st_mode & 0o7000, "Unsafe Cargo artifact")
            if info.st_nlink > 1:
                groups.setdefault((info.st_dev, info.st_ino), []).append(path)
    for key, paths in groups.items():
        for path in paths:
            info = path.lstat()
            require((info.st_dev, info.st_ino) == key and info.st_nlink == len(paths), "External alias")
    return groups


def metadata(info):
    return info.st_mode, info.st_mtime_ns, info.st_size


def normalize(xdg):
    """Separate fully internal aliases only after all Cargo writers have exited."""
    start = time.monotonic_ns()
    groups = aliases(xdg)
    copied = 0
    for key, paths in groups.items():
        original = metadata(paths[0].lstat())
        checksum = digest(paths[0])

        def matches(path):
            return metadata(regular(path).lstat()) == original and digest(path) == checksum

        for i, path in enumerate(paths[1:]):
            info = path.lstat()
            require((info.st_dev, info.st_ino) == key and info.st_nlink == len(paths) - i
                    and metadata(info) == original, "Alias changed")
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
                tmp = Path(out.name)
            try:
                shutil.copy2(path, tmp, follow_symlinks=False)
                current = path.lstat()
                require((current.st_dev, current.st_ino) == key and current.st_nlink == info.st_nlink
                        and metadata(current) == original and matches(tmp), "Alias copy changed")
                os.replace(tmp, path)
                copied += info.st_size
            finally:
                tmp.unlink(missing_ok=True)
        require(all(matches(p) for p in paths), "Alias separation failed")
    require(not aliases(xdg), "Remaining Cargo aliases")
    return dict(groups=len(groups), copied_bytes=copied, elapsed_ns=time.monotonic_ns() - start)


def environment(xdg):
    return dict(PATH="/opt/rust/bin:/usr/bin:/bin", LC_ALL="C", TZ="UTC", XDG_CACHE_HOME=str(xdg),
                CARGO_NET_OFFLINE="true", CARGO_BUILD_JOBS="4", RUST_TEST_THREADS="4",
                **{key: str(xdg / folder) for key, folder in DIRS.items()})


def test_hash(lines):
    return hashlib.sha256("".join(line + "\n" for line in sorted(lines)).encode()).hexdigest()


def verify_tests(lines):
    tests = []
    for count, checksum in SUITES.values():
        require(lines and lines[0] == f"running {count} test" + ("s" if count != 1 else ""), "Wrong suite")
        group = lines[1:count + 1]
        require(len(group) == count and test_hash(group) == checksum, "Missing or substituted test")
        summary = rf"test result: ok\. {count} passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in \d+\.\d+s"
        require(len(lines) > count + 1 and re.fullmatch(summary, lines[count + 1]), "Incomplete suite")
        tests.extend(group)
        lines = lines[count + 2:]
    require(not lines and len(set(tests)) == 506 and test_hash(tests) == TEST_SHA, "Wrong complete test set")


def step(row, argv, root, xdg):
    require(row["argv"] == argv and row["cwd"] == str(root) and row["env"] == environment(xdg)
            and row["timed_out"] is False and integer(row["exit"]) and row["exit"] == 0
            and integer(row["elapsed_ns"]) and row["elapsed_ns"] > 0, "Invalid command evidence")


def artifacts(row, root, xdg, phase):
    testing, seed = phase == "verify", phase == "seed"
    step(row, TEST if testing else BUILD, root, xdg)
    products = {}
    dependencies = []
    outputs = set()
    lines = [line for line in row["stdout"].split("\n") if line]
    for i, line in enumerate(lines):
        msg = decode(line)
        if msg["reason"] == "build-finished":
            require(msg["success"] is True, "Build failed")
            lines = lines[i + 1:]
            break
        if msg["reason"] != "compiler-artifact":
            require(msg["reason"] in ("build-script-executed", "compiler-message"), "Unexpected Cargo event")
            continue
        target, exe, fresh = msg["target"], msg["executable"], msg["fresh"]
        filenames = msg["filenames"]
        require(type(fresh) is bool and isinstance(filenames, list) and filenames, "Missing Cargo output")
        for filename in filenames:
            path = Path(filename)
            require(filename == str(path) and ".." not in path.parts and path not in outputs
                    and (path.is_relative_to(xdg / "build") or path.is_relative_to(xdg / "target")),
                    "Foreign or repeated Cargo output")
            outputs.add(path)
        if msg["manifest_path"] != str(root / PACKAGE / "Cargo.toml"):
            require(exe is None and target["name"] not in TARGETS and all(
                ".." not in p.parts and (p.is_relative_to(root) or p.is_relative_to("/vendor"))
                for p in map(Path, (msg["manifest_path"], target["src_path"]))),
                    "Foreign executable or package")
            dependencies.append(fresh)
            continue
        name = target["name"] if exe else "library"
        kind = "lib" if name in ("library", "antt_text") else "example" if name == EXAMPLE else "test"
        require(name in TARGETS and name not in products and fresh is testing and target["kind"] == [kind]
                and msg["profile"]["test"] is (name in SUITES) and msg["profile"]["opt_level"] == "1"
                and msg["package_id"] == f"path+file://{root / PACKAGE}#0.0.0"
                and target["src_path"] == str(root / PACKAGE / TARGETS[name]), "Wrong or stale package artifact")
        if name == "library":
            require(exe is None and target["name"] == "antt_text", "Wrong library")
            exe, = [name for name in filenames if name.endswith(".rlib")]
        path = Path(exe)
        if name == EXAMPLE:
            require(path == xdg / "target/debug/examples" / EXAMPLE, "Wrong example path")
        else:
            pattern = r"libantt_text-[0-9a-f]+\.rlib" if name == "library" else rf"{name}-[0-9a-f]+"
            require(path.is_relative_to(xdg / "build") and re.fullmatch(pattern, path.name), "Wrong product name")
        require(exe in filenames
                and (name == "library" or os.access(path, os.X_OK)) and regular(path).stat().st_size,
                "Bad product path")
        products[name] = dict(path=exe, sha256=digest(path))
    else:
        raise ValueError("Missing build completion")
    wanted = set(TARGETS) - ({EXAMPLE} if seed else set())
    require(set(products) == wanted and len({p["sha256"] for p in products.values()}) == len(wanted)
            and len(dependencies) == 12, "Wrong Cargo artifact set")
    if testing:
        verify_tests(lines)
        launched = re.findall(r"^ +Running .+ \((.+)\)$", row["stderr"], re.M)
        require(launched == [products[k]["path"] for k in SUITES if k != "docs"]
                and len(re.findall(r"^\s*Running ", row["stderr"], re.M)) == len(launched)
                and len(re.findall(r"^\s*Doc-tests ", row["stderr"], re.M)) == 1
                and row["stderr"].splitlines()[-1].strip() == "Doc-tests antt_text", "Wrong test binaries")
    else:
        require(not lines and "Running " not in row["stderr"] and "Doc-tests" not in row["stderr"],
                "Unexpected execution during compile-only build")
    return products, sum(dependencies)


def worker(phase):
    root = Path.cwd()
    xdg = Path(os.environ["XDG_CACHE_HOME"])
    require(phase in ("seed", "build", "verify") and root.is_relative_to(STATE)
            and xdg.is_relative_to(STATE) and xdg.resolve(strict=True) == xdg
            and not xdg.is_relative_to(root) and not root.is_relative_to(xdg), "Unexpected writer")
    lexer = digest(regular(root / LEXER))
    require(digest(regular(root / "Cargo.lock")) == LOCK_SHA, "Wrong lock before Cargo")
    if phase == "seed":
        require(lexer == LEXER_SHA and not os.path.lexists(root / PROBE) and not any(xdg.iterdir()),
                "Non-pristine seed")
    else:
        require(lexer != LEXER_SHA and digest(regular(root / PROBE)) == PROBE_SHA, "Missing edit or observer")
    for folder in DIRS.values():
        path = xdg / folder
        path.mkdir(exist_ok=True)
        require(path.resolve() == path, "Linked writer directory")
    config = xdg / "cargo/config.toml"
    if not os.path.lexists(config):
        with config.open("x") as stream:
            stream.write(CONFIG)
    require(not os.path.lexists(config.with_suffix("")) and regular(config).read_bytes() == CONFIG.encode()
            and not any((xdg / "antt").iterdir())
            and not aliases(xdg), "Bad starting cache")
    env = environment(xdg)
    row = command(TEST if phase == "verify" else BUILD, root, env)
    proof = dict(phase=phase, cargo=row, lexer_sha256=lexer)
    try:
        proof["normalization"] = normalize(xdg)
        products, _ = artifacts(row, root, xdg, phase)
        proof["products"] = products
        if phase == "verify":
            proof["probe"] = command([products[EXAMPLE]["path"]], root, env)
    finally:
        print(json.dumps(proof))


if __name__ == "__main__":
    os.umask(0o077)
    worker(sys.argv[1])
