# Sanguis Build Tuner

The [README](../README.md) describes the native CLI, local build experiments
and the boundary with the Sanguis Engine CLI. The vendored
[Blood guidance](../.agents/skills/blood/SKILL.md) and its examples are
upstream resources, outside the package and formatter.

## Native CLI

The [manifest](../package.blood) restricts sources to `src` and capabilities
to environment, standard I/O and process execution. Keep its toolchain pin in sync with
[devenv](../devenv.nix) and regenerate the [lock](../package.lock) with
`blood pkg lock` when dependencies change. Recipes use `--frozen`.

[Main](../src/main.blood) uses Blood's `cli` parser. No arguments or `--help`
show usage; `--version` prints the application version. Keep it aligned with
the manifest. `agent` and `tune` run Python via literal argv from
`DEVENV_ROOT` (the tuner checkout, also set explicitly without Nix) and
propagate its exit status. [CLI tests](../src/main_tests.blood)
exercise `main` with in-memory arguments and captured output.

The [Linux builder](../bench/build_linux.py), tuning and optional shared
builds share the [engine pin](../bench/engine.py). See [setup](../README.md#build-from-clean-clones)
and [engine integration](engine.md) for verification, replay and benchmarks.
Only [TinyCC traces](engine.md#tinycc-backend-traces) offer VM backends.

## Self-build agent

The [agent](../bench/agent.py) requires an explicit mode. Both share
[clean HEAD admission and CLI metrics](../bench/self_build.py), the
[experiment and confirmation rule](../bench/tune.py), ten trials and
75 seconds including evidence. Fresh forks an unbuilt import with empty
roots. Offline tries 2 then 4. Model mode uses the [Pi host](../bench/pi_host.py)
and [sequential SDK adapter](../bench/pi_agent.mjs). Verify each projected
turn and terminal exit; only the host measures and decides. Trial verification
and pair outcomes are distinct. Failure codes stay private. See
[setup](../README.md#run-the-agent) and [mock tests](../bench/test_agent_cli.py).

## Engine comparison

The [v1 client](../bench/engine.py) uses the configured absolute executable
and a private engine home. It validates version, operation, status, lineage,
roots, ordered run IDs, argv and log paths. Raw JSON replies and per-command
metrics go to `operations.jsonl`; logs are copied by sequence before drop.
Unresolved or malformed responses abort the comparison. The engine is for
trusted workloads; host tools and undeclared locations may be shared.

The engine imports a committed revision. [Setup](../bench/prepare.py) copies
the allowlisted working snapshot into a new `tuner-input` directory there,
then builds, tests and runs the original before publication. Only the
[standalone release benchmark](engine.md#tuner-release-benchmark) uses
`--in-place` to build directly in a committed import. The tuning runner
checks the captured results and both original and edited source hashes.
The Git revision alone does not identify an uncommitted workload.
Setup and trials share literal argv. Trials enter `tuner-input` with GNU
`env -C` and build and probe `./program`. Only the client uses the reported
workspace path to verify the binary. No branch path rewriting is required.

By default the [runner](../bench/tune.py) pairs default and 2, then default and 4,
selecting the smallest paired build-time ratio. Only the build gets a worker
override. Three fresh pairs alternate order. Each must reduce build duration
by at least 5% without increasing combined build and test duration. Otherwise
keep the default. [Contract and decision tests](../bench/test_engine.py)
cover invalid responses, stale history, incomplete trials and regressions.

`runner_lost` and `worker_lost` are engine errors. An interrupted run
has no exit code or replay record. A supervised exit 137 is a completed
command failure. Wait for leases to clear before inspecting a busy name
or collecting abandoned work.

`tune`: ten serial trials, 80 seconds. Controller alarm and engine deadlines include
recovery inspection (up to 1s) and drop (3s). A timeout may leave a branch.
Setup, fork, build, test, probe and cleanup have separate timings. Engine
reported command times drive the comparison. `fork_allocated_bytes` and
`allocated_bytes` count blocks in just the current workspace and six private
roots before and after the edit cycle. `growth_bytes` is the difference.
Separate engine snapshots and logs are excluded; reflinks can share blocks.
After saving the final report, including on incomplete runs, both commands
print the retained directory and its allocated bytes. One untimed scan
counts the whole tree including snapshots, deduplicating hard-linked inodes
but not shared extents. Later replays change that total.

## Optional guidance and report

Only `--sprite-model` enables the [advisor](../bench/advisor.py).
[Discovery](../README.md#run-on-one-sprite), exact catalog match, price
checks (both caps default zero) and at most three 64-token attempts share
the deadline. No retries, redirects or fallback. Capture usage before
validating decisions. `agent` requires native tools and measured feedback;
the [tune scheduler](../bench/tune.py) accepts only JSON actions after the
first default and each pair. Only local code chooses commands and winners.

The [report](../bench/report.py) limits `--json` and `public/index.html`
to local results and numeric usage. Null means unknown; preserve zero. IDs stay out of public
output. Serve only [that directory](../README.md#run-on-one-sprite).
[Tests](../bench/test_agent.py) simulate discovery, catalog, pricing,
feedback, failure accounting and redaction.

## Local measurements

The [workloads](../bench/workload.py) allowlist package files, test names,
one edit site in `src/main.blood` and exact stdout before and after the edit.
The [tiny program](../fixtures/tiny/src/main.blood) changes `42` to `44`.
Its [manifest](../fixtures/tiny/package.blood) and [lock](../fixtures/tiny/package.lock)
need no external packages. The tuner edit changes only the `--help` title.

The [local runner](../bench/baseline.py) uses a fresh absolute Blood cache
per case, default compiler workers and object caching, a private home, temp
and output, and no daemon or test verdict reuse. Build and native tests use
the release profile with `--frozen`. The output probe runs the actual binary.
[Guard tests](../bench/test_workload.py) cover stale output, test substitution,
the one-file edit and engine path selection. There is no engine invocation.

- `clean`: edited input, empty Blood cache; OS page cache is uncontrolled.
- `warm`: build and verify the original, edit, then rebuild in place.
- `noop`: build and verify the edited input, then repeat without writing it.
- `worktree`: prepare the original, then build the edited snapshot in a detached Git checkout with the same case-local cache, fresh output and a different path.

`worktree.isolate` creates a private bare clone without hard links to avoid
writing primary Git metadata. `worktree.add` measures the checkout itself.
`linked_source_copy_ns` measures the additional allowlisted input copy within
`linked_setup_ns`. These costs and removal are included in `total_ns`.

All trials finish on identical edited bytes. `prepare.*`, `worktree.*` and
`trial.*` steps are separate. Elapsed time is monotonic; CPU and peak RSS are
Linux `wait4` values per command, not combined resident memory. Disk samples
count allocated file blocks under state (including the private Git clone),
cache and linked checkout, not unique physical extents. `total_ns` includes per-case
setup, instrumentation and cleanup, excluding initial snapshot collection.
Each run is one observation per selected case, not a speed estimate.

## Source entrypoints

- [Agent instructions](../AGENTS.md): working rules.
- [Toolchain](../devenv.nix) pins Linux Blood archives by SHA-256, patching only the compiler to preserve `std-store`.
- [devenv.lock](../devenv.lock) pins nixpkgs for `BLOOD_CC` (Clang).
- [Doctor](../.project-doctor.py): setup and prerequisite checks.
- [Pre-commit](../.husky/pre-commit) runs the fast [checks](../.project-checks.json).
- [Formatter](../.project-format.py): Blood whitespace follows [EditorConfig](../.editorconfig); [Biome](../biome.json) handles supported formats.
- [Recipes](../Justfile): `start` runs from source, `test` passes Blood selectors through, `build` writes `build/sanguis`, and `check-replay` exercises replay.
- [Checks](../.project-checks.json): fast includes Blood check, lint and tests; `just verify` also builds and evaluates both [flake](../flake.nix) formatter targets.

## External Cargo benchmark

The [controller](../bench/measure_antt.py) stages only the digest-checked
Engine and owns scopes and a private ledger. [Case stages](../bench/antt_case.py)
recheck the executable, CLI history, captures, seed restoration and disposal.
The [worker](../bench/antt.py) separates only closed Cargo aliases, preserving
mode, mtime_ns and SHA-256, and checks rebuilt artifacts, all six suites and
the [observer](../bench/sanguis_diagnostics.rs). See [setup](../README.md#optional-external-antt-benchmark)
and [synthetic checks](../bench/test_antt.py). Never resume a partial case.

## Local table

Review all cards before the first `tabula update .` in a new clone.
Use `just tabula-check` for freshness and `just tabula-context PATH` for one file.
Run `just tabula-view` with a Tabula version that supports `view` to regenerate
and open `.tabula/index.html` in a browser. The self-contained HTML shows the
current section freshness, review assertions and caller-supplied test evidence.
It is a snapshot: run the command again after source changes. Opening the table
does not acknowledge reviews or certify test success. `tabula update .` records
new source hashes and refreshes the table; do that only when updating the
freshness baseline is intended. Generated HTML and receipts stay outside Git.
