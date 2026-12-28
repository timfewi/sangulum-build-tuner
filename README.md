# Sanguis Build Tuner

A personal agent that tunes its own Blood build on one Linux machine. It
tries worker counts on fresh directory forks and recommends a change only
when three new comparisons agree. It never writes settings to your project.

Engine source: [902d64a2c3ad5a7c124385efe86c2b3034b7ee2d](https://github.com/timfewi/sanguis-engine/tree/902d64a2c3ad5a7c124385efe86c2b3034b7ee2d).
After [setup](#build-from-clean-clones), run:

```sh
"$TUNER" tune --offline --output "$RESULTS"
```

Open the printed `public/index.html` for a read-only comparison. The
[single-Sprite walkthrough](#run-on-one-sprite) adds optional model guidance.

## Build from clean clones

Use Linux with `/proc`, `pidfd_open`, advisory locks, atomic renames and
several GiB free for replay snapshots. The runner needs Python 3.11+ (standard
library), Bash, Git, GNU tar, coreutils (including `env -C`), findutils, Blood
0.0.25 with its matching `std-store`, and `clang` on PATH with a working
native C linker and libc development files. The locked development shell
provides Clang 21.1.8. Use the same compiler for both binaries and all trials.

From an empty working directory, clone a tuner revision containing
`bench/build_linux.py` and the engine. A clone excludes local changes.

```sh
git clone https://github.com/timfewi/sanguis-build-tuner.git tuner
git clone --no-checkout https://github.com/timfewi/sanguis-engine.git engine
cd tuner
```

Enter `devenv shell` here, or, on **x86-64-v3 Linux with glibc 2.27+**
and Clang 16+ already installed, use the same [Blood archive](devenv.nix)
without Nix. In Bash:

```sh
set -eu
mkdir -p "$HOME/scratch"
tools=$(mktemp -d "$HOME/scratch/work.XXXXXXXX")
curl -fsSL https://github.com/anomalyco/blood/releases/download/v0.0.25/blood-0.0.25-linux-x86_64.tar.gz \
  -o "$tools/blood.tar.gz"
printf '%s  %s\n' 0c5e90877eda2a174500dbe02f37b35b0c5e771a7e60919b3eb42cb517fd7e84 \
  "$tools/blood.tar.gz" | sha256sum -c -
tar -xzf "$tools/blood.tar.gz" -C "$tools"
export PATH="$tools:$PATH"
export BLOOD_CC="$(command -v clang)" BLOOD_STD_STORE="$tools/std-store"
blood --version
clang --version
```

With either toolchain, run from the tuner root:

```sh
mkdir -p "$HOME/scratch"
RESULTS=$(mktemp -d "$HOME/scratch/work.XXXXXXXX")
export DEVENV_ROOT="$PWD" RESULTS
python3 -B bench/build_linux.py ../engine "$RESULTS/bin"
export SANGUIS_ENGINE="$RESULTS/bin/engine" TUNER="$RESULTS/bin/tuner"
"$TUNER" tune --offline --output "$RESULTS"
```

The [builder](bench/build_linux.py) extracts the exact engine commit with
`git archive`, ignoring its checkout and HEAD. It builds both release binaries
offline with `--frozen` and prints their SHA-256 digests. The tuner uses
`DEVENV_ROOT` to locate its Python runner even outside devenv. Keep the
checkout, binaries and exports together. An independently supplied engine
path is checked for stability by hash; the CLI does not attest its source.

## Tune the local build

For development with a sibling `sanguis-engine` checkout built at the pin
using `devenv shell -- just build`, the shortcut is:

```sh
devenv shell -- just start tune --engine "$PWD/../sanguis-engine/build/sanguis"
```

`sanguis tune` takes an absolute engine executable via `--engine` or
`SANGUIS_ENGINE`. Both projects normally build `sanguis`. The tuner runs the local
[engine CLI v1](https://github.com/timfewi/sanguis-engine/blob/902d64a2c3ad5a7c124385efe86c2b3034b7ee2d/docs/cli-v1.md)
on trusted inputs. It prepares the unedited tuner once, then compares default
Blood workers against 2 and 4 on fresh writable forks. Each fork receives
the same one-file edit, release build, full release tests and output check.

The edit changes the `--help` title from Tuner to Probe. The binary must
change and print exactly the edited output. All five native release tests
must run uncached. Only the build gets `BLOOD_JOBS`; each trial inherits
the prepared cache in its own private roots. This measures a repeated edit,
not a clean or no-op build, and does not assume copied caches give hits.

The smallest paired build-time ratio advances. In **each** of three fresh
pairs, alternating order, the finalist must cut build time by at least 5%
without increasing build plus test time. Otherwise keep the default.
Incomplete runs exit nonzero without a recommendation. Limits: ten serial
trials and `--seconds 1` through `--seconds 80` (default 80), including
setup, discovery, model calls, verification and drops. Final report writing
and disk accounting follow the timer. A timeout can leave an interrupted
branch for inspection.

The printed directory under `~/scratch` (or an existing `--output` parent)
contains `inputs.json`, `experiment.json`, `operations.jsonl`, command logs
and the private engine home. Logs are saved before each branch is dropped.
At completion `tune` and `check-replay` print the directory and its total
allocated bytes, including logs and retained engine snapshots. Hard links
count once; reflinks can count shared blocks repeatedly. This is neither
exclusive disk usage nor a prediction of what cleanup will free. Per-branch
growth excludes engine logs and retained snapshots.
Keep this evidence local: it includes source, absolute paths and build state.
Share only `public/index.html` or the `tune --json` result. The page shows
the decision, samples, timings, checks, recipe and offline rerun command.
`--json` prints one redacted object to stdout and sends progress and local
evidence paths to stderr. Check `status` and the exit code: incomplete runs
still produce a result but exit nonzero and omit the recommendation.
Neither output contains model or run identifiers, replies, credentials,
source, logs or machine paths. Source revision and hashes stay in `inputs.json`.

## Run on one Sprite

Use a single [Sprites 2](https://docs.fly.io/sprites/quickstart.md) instance
for both binaries and all trials. Forks are trusted local directories, not
isolated machines. With flyctl 0.5.34+ and an authenticated organization,
substitute your organization and a fresh name:

```sh
fly sprites create -o my-org build-tuner --skip-console
fly sprites console -o my-org -s build-tuner
```

Inside that console, check the Linux prerequisites and follow
[Build from clean clones](#build-from-clean-clones) through the offline run.
Offline is the default even when a connector exists. To opt in, grant this
Sprite access to OpenRouter under **Connectors** in the organization
dashboard. Check the intended account with `sprite-env connectors find openrouter`.
Set `MODEL` to the exact catalog ID of a JSON-capable model.
Both price ceilings default to **zero**. This command permits only a
zero-priced selection:

```sh
"$TUNER" tune --sprite-model "${MODEL:?choose a model}" --output "$RESULTS" --json
```

For a paid model, explicitly supply **both** nonnegative ceilings as
decimal USD **per token**, not per million tokens. Set the values yourself
before running. A cap alone cannot enable the connector.

```sh
"$TUNER" tune --sprite-model "${MODEL:?choose a model}" \
  --max-prompt-usd-per-token "${PROMPT_CAP:?set prompt ceiling}" \
  --max-completion-usd-per-token "${COMPLETION_CAP:?set completion ceiling}" \
  --output "$RESULTS" --json
```

After [connected discovery](https://docs.fly.io/sprites/sprites-2/connectors.md),
the agent uses these paths relative to the returned
[Sprites 2 gateway](https://docs.fly.io/sprites/concepts/connectors.md):

1. `GET /v1/models` once, within the elapsed budget. Require a unique exact
   `data[].id`, `supported_parameters` containing `response_format` and
   `max_tokens`, and nonnegative decimal strings for `pricing.prompt` and
   `pricing.completion`. Missing, ambiguous or over-cap entries stop before
   any completion. Per-request fees are unsupported.
2. `POST /v1/chat/completions` at most three times, each requesting a JSON
   object and at most 64 completion tokens. The gateway supplies credentials.
   The request names one model, requires parameter support, disables provider
   fallback and sends the caps in the router's per-million units. No tools,
   redirects, retries, model substitution or user-supplied prompts. These
   are unit price limits, not a total spend limit.

Each attempt counts even on failure. `model_usage` in the JSON result and
`experiment.json` has one entry per attempted completion, in order:
`prompt_tokens`, `completion_tokens` and provider-reported `cost` in USD.
The page shows the same values. Missing or unusable values are `null`
("Not reported" on the page), distinct from zero. Usage from a decodable
reply survives a malformed action or HTTP rejection. A timeout or unreadable
response leaves unknown values; the agent never estimates cost. A reported
token overrun, a charge against zero caps, or a cost above both reported
token counts times their respective caps stops further work.

After the default trial, the model can return `{"action":"try_2"}`,
`{"action":"try_4"}` or `{"action":"stop"}`. Each alternative can run once.
After a pair, `{"action":"confirm"}` is also allowed. Only that single
field is accepted. A fixed prompt supplies the allowed choices, remaining
budgets and verified worker/build/test measurements after each search pair.
`stop` keeps defaults; `confirm` always uses
the local three-pair rule. Missing access, invalid decisions and request
failures end the run as incomplete. To exercise simulated responses locally:

```sh
python3 -B -m unittest discover -s bench -p test_agent.py -v
```

For a read-only view, set `run` to the printed evidence directory of the
chosen run. Register just its new `public` directory, which contains only
the static page, never the evidence parent or checkout:

```sh
sprite-env service register http --port 8080 --protocol http -- \
  python3 -m http.server 8080 --directory "${run:?set run}/public"
```

From the operator terminal use `fly sprites info -o my-org -s build-tuner`
to find the private URL. To share it publicly on this dedicated Sprite,
`fly sprites config update -o my-org -s build-tuner --url-auth public`
opens the HTTP service. Visitors can read the saved run; only the owner
starts a new experiment from the console.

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
