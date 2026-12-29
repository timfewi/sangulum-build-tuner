set shell := ["bash", ".githooks/just-shell"]
set positional-arguments

[private]
default:
    @printf '%s  ·  just <recipe>\n' "${PWD##*/}"
    @just --list --unsorted --list-heading ''

# ── Setup ─────────────────────────────────────────────────────────────────────

# Install Git hooks after reviewing existing configuration.
[group('Setup')]
hooks:
    @python3 .githooks/setup.py

# Inspect setup and check prerequisites without running checks.
[group('Setup')]
doctor:
    @python3 .githooks/checks/doctor.py

# Check the freshness of the project guide.
[group('Setup')]
tabula-check:
    @tabula check .

# Find guide sections for a repository-relative file.
[group('Setup')]
tabula-context path:
    @tabula context . --files "./$1" --max-bytes 4000

# Refresh the local Tabula table and open it in a browser.
[group('Setup')]
tabula-view:
    @tabula view . --open

# ── Development ───────────────────────────────────────────────────────────────

# Run the development CLI with the supplied arguments.
[group('Development')]
start *args:
    @blood --frozen run -- "$@"

# Run Blood tests, or pass --list to inspect discovery.
[group('Development')]
test *args:
    @blood --frozen test "$@"

# Build the native CLI at build/sangulum.
[group('Development')]
build *args:
    @mkdir -p build
    @blood --frozen build -o build/sangulum "$@"

# Measure a local Blood workload (fixture or tuner) in a private scratch directory.
[group('Development')]
baseline workload *args:
    @python3 -B bench/baseline.py "$@"

# ── Checks ────────────────────────────────────────────────────────────────────

# Run fast checks manually when pre-commit will not run. Supports --json.
[group('Checks')]
check *args:
    @checkflow fast "$@"

# Exercise the public M2 replay contract with a local engine.
[group('Checks')]
check-replay *args:
    @python3 -B bench/check_replay.py "$@"

# Run the full project checks.
[group('Checks')]
verify *args:
    @checkflow full "$@"

# ── Formatting ────────────────────────────────────────────────────────────────

# Format supported repository files using pinned tools.
[group('Formatting')]
fmt:
    @python3 .githooks/checks/format.py write default

# Check formatting without changing files.
[group('Formatting')]
fmt-check:
    @python3 .githooks/checks/format.py check default
