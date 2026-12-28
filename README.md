# Sanguis Build Tuner

A personal agent for finding faster, reproducible build settings using
[Sanguis Engine](https://github.com/timfewi/sanguis-engine).

## Tune the local build

On Linux, build [Sanguis Engine at `902d64a`](https://github.com/timfewi/sanguis-engine/tree/902d64a2c3ad5a7c124385efe86c2b3034b7ee2d)
with `devenv shell -- just build` in the sibling `sanguis-engine` checkout.
Then run this from the tuner repository:

```sh
devenv shell -- just start tune --engine "$PWD/../sanguis-engine/build/sanguis"
```

`sanguis tune` takes an absolute engine executable via `--engine` or
`SANGUIS_ENGINE`. Both CLIs are named `sanguis`. The tuner runs the local
[engine CLI v1](https://github.com/timfewi/sanguis-engine/blob/902d64a2c3ad5a7c124385efe86c2b3034b7ee2d/docs/cli-v1.md)
on trusted inputs. It prepares the unedited tuner once, then compares default
Blood workers against 2 and 4 on fresh writable forks. Each fork receives
the same one-file edit, release build, full release tests and output check.

The runner confirms the best candidate in three new pairs. An inconclusive
comparison keeps the default. A failed or incomplete comparison exits nonzero
without a recommendation. `--seconds` sets the elapsed budget (default and
maximum 80 seconds). There are no model calls or project setting changes.

The printed directory under `~/scratch` (or an existing `--output` parent)
contains `inputs.json`, `experiment.json`, `operations.jsonl`, command logs
and the private engine home. Logs are saved before each branch is dropped.
At completion `tune` and `check-replay` print the directory and its total
allocated bytes, including logs and retained engine snapshots. Hard links
count once; reflinks can count shared blocks repeatedly. This is neither
exclusive disk usage nor a prediction of what cleanup will free. Per-branch
growth excludes engine logs and retained snapshots.
Keep this evidence local: it includes source, absolute paths and build state.

## Replay and retention

Ordinary tuning works with M1. To test M2 in a **new** private home:

```sh
devenv shell -- just check-replay --engine "$PWD/../sanguis-engine/build/sanguis"
```

The check breaks a Blood build, drops the branch and replays the failed run
by ID. It repairs that private copy, runs the normal tests and output check,
then replays the build and probe. The replay builds use compact Blood output:
M2 compares exact log bytes, and normal measurement JSON includes variable
peak memory. Missing replay support or an invalid reply fails the check.
Neither command collects expired data.

### Hand off a failed build

After `check-replay` exits, give the next person the printed evidence
directory and **failed run ID** (`failed_run` in `experiment.json`).
Before collection, open a fresh `devenv shell` in this checkout on the same
machine with access to that private home. Substitute those two values below.
The original branch is already gone. Use a fresh branch name each time.

```sh
engine="$PWD/../sanguis-engine/build/sanguis"
export SANGUIS_HOME="/absolute/path/to/evidence/engine"
export BLOOD_OFFLINE=1 BLOOD_DAEMON=0 BLOOD_NO_VERDICT_CACHE=1 LC_ALL=C TZ=UTC
failed="failed-run-id"
branch="handoff-$$"
rc=0
reply=$("$engine" replay "$failed" --name "$branch" --json) || rc=$?
printf '%s\n' "$reply" | jq --argjson exit "$rc" '{exit:$exit,replay_of,replay_status,error}'
```

Continue only for exit **1**, the requested `replay_of` and
`reproduced_failure`. Inspect the new editable workspace and compiler log:

```sh
state=$("$engine" inspect "$branch" --json)
work=$(printf '%s\n' "$state" | jq -er '.workspace_path')
printf '%s\n' "$work"
cat "$(printf '%s\n' "$state" | jq -er '.run.stderr_path')"
```

Remove only the injected suffix from the replay, then repeat the exact
two-worker release build. Expect `ok: true` and `run.exit_code: 0`.
`replay_status` still describes the initial failure, even after the fix.

```sh
python3 - "${work:?}/tuner-input/src/main.blood" <<'PY'
import sys
from pathlib import Path
path = Path(sys.argv[1])
data = path.read_bytes()
suffix = b"\ninvalid input\n"
if not data.endswith(suffix):
    raise SystemExit("Unexpected source; stop here")
path.write_bytes(data.removesuffix(suffix))
PY
"$engine" exec "$branch" --json -- "$(command -v env)" -C tuner-input \
  BLOOD_JOBS=2 "$(command -v blood)" --frozen --format=compact build --release -o ./program
```

### Preview and clean expired data

M2 saves the workspace and private roots before each `exec`. Dropping a
branch removes its workspace and logs but leaves those inputs replayable
until collection. Named branches, replays and checkpoints can keep inputs
referenced. The prepared base `original` is retained too. M1 runs, setup
and interrupted runs have no replayable inputs. Replay inherits the current
host environment. Run IDs are in `experiment.json` and `operations.jsonl`.

For an expired, idle experiment, set `run` to its **printed evidence directory**.
In `devenv shell`, preview the scope first:

```sh
engine="$PWD/../sanguis-engine/build/sanguis"
export SANGUIS_HOME="${run:?set run to the evidence directory}/engine"
"$engine" list --json
"$engine" gc --dry-run --json
```

If an interrupted trial is still listed, inspect it and save any needed logs
before `"$engine" drop BRANCH --json`, substituting its name. Preview again.
`"$engine" gc --collect --json` removes **all** unreferenced inputs in this
home, ending their replay window. Compare `candidates` with `collected`.
To also retire the unused base, preview with
`"$engine" gc --dry-run --expire original --json` and, after review, run
`"$engine" gc --collect --expire original --json`. Active or referenced
objects cannot be retired. The tuner's copied logs, inputs and reports
outside `engine/` survive engine collection.

## Local baseline

In the development shell, choose a private results directory outside the
repository and run one trusted workload at a time:

```sh
results=$(mktemp -d "$HOME/scratch/work.XXXXXXXX")
just baseline fixture --output "$results"
just baseline tuner --output "$results"
```

Each command prints a run directory. `input/` contains only the allowlisted
package files from the current checkout, including uncommitted changes.
`inputs.json` records hashes, edit, checks, machine and toolchain. Each case
has a JSON file with raw commands, outcomes, timings, CPU, peak RSS and disk
measurements. Keep these local: they include absolute paths.

Use `--case clean`, `warm`, `noop` or `worktree` for one observation, or
`--snapshot-only` to prepare just the inputs. The Git case temporarily creates
a detached worktree of a private bare clone under
`~/code/.worktrees/sanguis-build-tuner/`. See the
[measurement boundaries](.tabula/ENTRY.md#local-measurements) before comparing
results. The baseline records an optional engine path but runs independently.

## Development

Use [devenv](https://devenv.sh/) 2.4.0 on Linux (x86-64-v3 or ARM64).
`devenv shell` supplies [Blood 0.0.25](https://github.com/anomalyco/blood/releases/tag/v0.0.25),
its precompiled standard library and Clang from the locked nixpkgs.

```sh
devenv shell
just hooks                 # once per clone
just doctor
just start --help          # run directly from source
just test --list
just test
just build                 # writes build/sanguis, on PATH in this shell
sanguis --version
sanguis --help
```

`just fmt` formats the project; `just fmt-check` checks without writing.
Blood 0.0.25 has no `blood fmt`, so the project normalizes indentation tabs,
trailing whitespace and line endings in both packages' manifests and sources.

`just check` runs the fast pre-commit checks, including Blood check, lint and
tests. `just verify` includes those checks, a native build and the flake check.
See the [project guide](.tabula/ENTRY.md) for toolchain and source ownership.

## License

Sanguis Build Tuner is licensed under the [Apache License, Version 2.0](LICENSE).
The project tooling adapted from [repo-scaffold](https://github.com/timfewi/repo-scaffold)
retains its [MIT license](LICENSE.repo-scaffold).

The [Blood skill](.agents/skills/blood/SKILL.md), examples, and references are
vendored from [anomalyco/blood at 2b99255](https://github.com/anomalyco/blood/tree/2b99255f1be4559374d97afedc34193628bab921/skills/blood)
under the [upstream MIT license](.agents/skills/BLOOD-LICENSE.txt).
