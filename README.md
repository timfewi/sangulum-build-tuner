# Sangulum Build Tuner

Let a model choose how to rebuild this Blood project on one Linux machine.
The agent measures each choice on a private fork, returns the verified
result to the model, then asks what to try next. Only local checks can
recommend a change. The agent never writes project settings.

```sh
sangulum agent --sprite-model PROVIDER/MODEL
sangulum agent --offline
```

Choose **one** mode after [building](#build-from-clean-clones).
[Model-led runs](#run-the-agent) need an explicitly configured connector
and external Pi SDK. The offline control runs the same self-build without
Node, Pi or network access. Neither mode runs at startup.

Supported engine: [8b62c2d04e2c8c23394c741b7170b4711cfcb4c6](https://github.com/timfewi/sangulum-engine/tree/8b62c2d04e2c8c23394c741b7170b4711cfcb4c6).
The existing worker comparison and its read-only report are also available:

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
git clone https://github.com/timfewi/sangulum-build-tuner.git tuner
git clone --no-checkout https://github.com/timfewi/sangulum-engine.git engine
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
export SANGULUM_ENGINE="$RESULTS/bin/engine" TUNER="$RESULTS/bin/tuner"
"$TUNER" tune --offline --output "$RESULTS"
```

`python3 -B bench/build_linux.py --engine-revision` prints the [shared pin](bench/engine.py).
The [builder](bench/build_linux.py) uses `git archive` at that commit,
ignoring the engine working tree and HEAD. It sets `tar.umask=0002` for
that Git command only, so local mode settings cannot change the tar digest.
It checks the embedded commit ID and pinned SHA-256 before extraction.
Use a clone without local or global attributes that alter the export.
Both release builds run offline with `--frozen`. The builder prints the
archive and binary digests. Record the engine binary digest for benchmarks:
building the same source directly in another shell can change the linked
executable. The tuner uses `DEVENV_ROOT` to locate its Python runner even
outside devenv. Keep the checkout, binaries and exports together. An
independently supplied engine path is checked for stability by hash; the
CLI does not attest its source.

## Run the agent

Use the Linux setup above and a clean clone of this published project.
`"$TUNER"` is the built `sangulum` executable. Keep results and dependencies
outside the checkout. The command accepts only the `incremental` objective.

```sh
"$TUNER" agent --offline --engine "$SANGULUM_ENGINE" --output "$RESULTS" --json
```

For model-led search, provide a trusted Node (22.19+; tested on 24) and
a separately provisioned, locked `node_modules` containing
`@earendil-works/pi-agent-core` and `@earendil-works/pi-ai`, both **0.99.2**.
Verify that installation and its dependencies before use. Keep it private,
read-only and free of links outside the tree. The host checks both SDK
entry points and stages the checked adapter next to a temporary link to
that tree. The Node child has an empty environment and read permissions
only for those inputs. Node permissions do not isolate network access.
Nothing is installed or downloaded by the agent.

Set `MODEL` to the exact connected OpenRouter catalog ID and `PI_MODULES`
to the absolute directory above. Alternatively export `SANGULUM_PI_MODULES`
and omit `--pi-modules`.

```sh
"$TUNER" agent --sprite-model "${MODEL:?choose a model}" --engine "$SANGULUM_ENGINE" \
  --pi-modules "${PI_MODULES:?set the absolute node_modules directory}" \
  --output "$RESULTS" --json
```

Discovery and catalog checks precede measurement. The model must support
native tools, required tool choice and `max_tokens`. Both per-token caps
default to zero. To override them supply both `--max-prompt-usd-per-token`
and `--max-completion-usd-per-token`. Requests use one model, required
parameters and reasoning effort `none`. There are no retries or fallback.

Each turn exposes one required function, `choose_step`, with one required
string argument, `action`. Its enum lists only the current choices. For
example, `{"action":"try_fresh"}` requests one experiment. The model must
wait for measured feedback before choosing again. It receives a fixed
legend, numeric estimates, remaining budgets and verified measurements.

The host rejects multiple calls, reused IDs, duplicate or extra arguments,
stale choices and response text before dispatching a Pi tool. An invalid
reply ends the run as `incomplete`; the attempt and any readable usage
still count. Pi runs a separate local tool for each action. The host
rebuilds the `choose_step` history from the validated action and call ID,
then links the measurements to that ID. Only local code supplies commands
and decides the verdict.

1. Verify the committed inputs against `HEAD`, build and check the original,
   then measure a prepared default control on a new fork.
2. Try **2** or **4** build workers on a prepared fork, or default workers
   on a fork of a separate, unbuilt import with empty private roots. Each
   trial makes the same title edit, runs the frozen release build, all
   uncached native release tests and the exact help probe. A stale binary
   invalidates the run.
3. After seeing the result, the model can stop, request confirmation or
   try one different strategy with a new control. After two candidates
   it must stop or confirm. Offline always tries 2, then 4, then confirms.
4. On confirmation, prefer candidates that cut build time by at least 5%
   without increasing build plus test time against their own control. Among
   those candidates (or all candidates if none qualify), the lowest exact
   candidate/control build-time ratio advances. Ties favor the first tried.
   The host uses nanoseconds, not rounded model feedback. **All three new
   pairs**, alternating order, must meet both targets for a recommendation.

Limits: three model attempts of at most 64 completion tokens each, ten
trials and 75 seconds total (`--seconds 1` through `75`). Setup, inference,
failed attempts, checks, drops and evidence writing share the clock. A
small reserve is held for cleanup and recording. Stopping or missing the
target keeps defaults. Missing dependencies, access, usage, invalid
responses, timeouts or failed checks give `incomplete`, a nonzero exit
and no recommendation.

Human output and `--json` show trials and decisions in order, elapsed time,
remaining budgets and reported cost (`null` if unknown). `verified` covers
the build, tests and probe. A verified candidate can miss `meets_target`
without counting as a failed attempt. `experiment.json` records a local
failure code on incomplete runs, never the model reply.
`machine` estimates CPU slots, RAM in MiB and free disk in MiB. CPU and
RAM estimates account for visible cgroup v2 limits from the mount root
through the current group, including limits above an unlimited child.
Per-trial CPU and peak RSS are summed CPU time and maximum RSS
from the three waited engine CLI commands. Disk counts allocated workspace
and private root blocks before drop; shared extents may count repeatedly.
These observations do not enforce resource limits. Only `result.json`
is redacted. Keep the printed evidence directory private. Without
[project budgets](#agent-project-budgets), the agent retains replay inputs
after drop. Interrupted work can remain there.

For `agent`, `tune` and the replay check, use a real directory outside the
checkout, without symlinks or `..`, on Linux with `/proc/self/fd`. Give
each run exclusive use of its private directory. These commands create
reports, the operation ledger and copied logs through open directories.
They never write or remove `.pending` files. Only the standalone tuner,
M3 and TinyCC benchmarks use the [measurement helper](bench/metrics.py)
that replaces JSON records by path. Give each a fresh private directory.

The CLI checks report identities and bytes before and after the single
terminal verdict attempt. Moving a report or its directory during
publication invalidates the run. Recovery uses the open originals, even
after a move. An interruption before delivery cancels publication. A late
interrupt cannot trigger a second verdict. A short write, failed flush or
output timeout withdraws saved success and exits nonzero. The agent's
total deadline includes delivery. After scanning disk usage, tune and
replay allow one second to print the report paths and retained size, then
one second for the terminal verdict and final checks.

Recovery can leave empty or partial files. Bytes already delivered cannot
be recalled. Wait for the process to exit before reading or sharing results;
accept a recommendation only with a complete result and a zero exit status.
These checks do not provide crash or power-loss recovery.

To reproduce the scripted regression, strategy switch and rejection cases
locally, run the following from the tuner root. The gateway and build
results are synthetic. Set `SANGULUM_TEST_PI_MODULES` to the external
modules directory to include the real Pi transport tests.

```sh
python3 -B -m unittest discover -s bench -p test_agent_cli.py -v
python3 -B -m unittest discover -s bench -p test_admission.py -v
```

### Agent project budgets

For either mode, omit all three options or supply each exactly once.
Use positive ASCII decimal integers without signs or leading zeros. The
maxima are 65,536 CPU units and 1,073,741,824 MiB each for memory and disk.
Use the absolute paths from [setup](#build-from-clean-clones). Choose one:

```sh
"$TUNER" agent --offline --engine "$SANGULUM_ENGINE" --output "$RESULTS" \
  --cpu 2 --memory-mib 1024 --disk-mib 1280 --json

"$TUNER" agent --sprite-model "${MODEL:?choose a model}" \
  --pi-modules "${PI_MODULES:?set the absolute node_modules directory}" \
  --engine "$SANGULUM_ENGINE" --output "$RESULTS" \
  --cpu 2 --memory-mib 1024 --disk-mib 1280 --json
```

Budgeted runs require Engine CLI v1 `limits`, `list` and `gc`, and exclusive
use of the new private home. The prepared control requires at least 1 CPU
unit, 640 MiB memory and 1,280 MiB project disk. One serial slot reserves
1 CPU unit, 384 MiB memory and 256 MiB of writes per command. The disk
forecast adds 192 MiB per planned copy or capture, increasing with measured
root sizes, plus 1 MiB for completion records. The initial five copies and
command therefore need 1,217 MiB free within the budget. Actual usage can
exceed estimates. A slot does not set Blood's worker count or limit child
processes. Use external controls for hard ceilings.

The agent checks CPU affinity, physical RAM, visible cgroup v2 ceilings,
free disk and Engine disk charges. It starts with an empty home and idle,
disabled policy, then sets and reads back the policy before setup. Checks
surround `prepare`, `fork` and `exec` and precede every model request.
Rejection blocks the next request or trial. The model receives capped
project budgets and verified measurements. The same time, call and paired
confirmation rules apply.

In `result.json`, `admission.requested` holds the project budgets, `policy`
the proposed settings, `reservations` the latest sampled Engine counters
and `visible` the latest host estimate. Idle samples cannot establish peak
reservations. `usage` gives waited prepare/fork/exec CLI CPU and maximum
RSS, sampled Engine disk bytes and receipted input count. `decision`,
`last_check` and `blocked_by` describe admission separately from the build
verdict. Missing observations are `null`. Keep `admission.jsonl` private.

**Budgeted trials permanently lose replay after collection.** The agent
checks the exact inventory and idle policy before and after each drop.
It rechecks copied log hashes and matches the three verified build, test
and probe input IDs against the drop, two GC previews and the collection
receipt, then requires an empty preview. GC acts on the entire home.
Previews do not lock it.
Never share or reuse that home. The agent retains bases and copied logs.
Only after final verification and an idle check does it clear its own
policy and verify the disabled state. `tune` and `check-replay` retain
their replay inputs.

An unsupported or busy Engine, changed policy, unexpected input or failed
cleanup ends the run as `incomplete` with no recommendation. Earlier inputs
may already be gone. A branch, reservations or policy may remain. With the
same binary and the printed directory's `engine/` as `SANGULUM_HOME`, check
`limits --json` and wait for idle before [reviewing retained objects](#preview-and-clean-expired-data).
Preserve unknown state.

## Tune the local build

For development with a sibling `sangulum-engine` checkout built at the pin
using `devenv shell -- just build`, the shortcut is:

```sh
devenv shell -- just start tune --engine "$PWD/../sangulum-engine/build/sangulum"
```

`sangulum tune` takes an absolute engine executable via `--engine` or
`SANGULUM_ENGINE`. Both projects normally build `sangulum`. The tuner runs the local
[engine CLI v1](https://github.com/timfewi/sangulum-engine/blob/8b62c2d04e2c8c23394c741b7170b4711cfcb4c6/docs/cli-v1.md)
on trusted inputs. It prepares the unedited tuner once, then compares default
Blood workers against 2 and 4 on fresh writable forks. Each fork receives
the same one-file edit, release build, full release tests and output check.

The edit changes the `--help` title from Tuner to Probe. The binary must
change and print exactly the edited output. All five native release tests
must run uncached. Only the build gets `BLOOD_JOBS`; each trial inherits
the prepared cache in its own private roots. This measures a repeated edit,
not a clean or no-op build, and does not assume copied caches give hits.

For both search commands, a successful measured command must fit inside
its Engine operation, which must fit inside the measured CLI elapsed time.
The three setup steps must fit inside the preparation command. Launch,
change-tracking or evidence errors and mismatched SHA-256 digests of
either copied log invalidate a measurement before it can guide search.
The replay check still compares the requested failures and exact output.

As with the [agent](#run-the-agent), search pairs that cut build time by
at least 5% without increasing build plus test time rank first. The lowest
exact build-time ratio breaks ties within each group, then trial order.
If none qualify, confirmation still tests the best ratio. **Each** of three
new alternating pairs must meet both targets. Otherwise keep the default.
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
For `tune`, offline is the default even when a connector exists. To opt in, grant this
Sprite access to OpenRouter under **Connectors** in the organization
dashboard. Confirm the account there. To check the provider and connection
without printing connector metadata or sending a model request, use the
tuner's discovery check:

```sh
PYTHONPATH="${DEVENV_ROOT:?set the tuner root}/bench" python3 -B - <<'PY'
from advisor import discover

try:
    discover(5)
except (RuntimeError, ValueError):
    raise SystemExit("OpenRouter connection not verified")
print("OpenRouter connected")
PY
```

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

Each attempt counts even on failure. After recording usage, the tuner
rejects a response with a missing or different model ID before accepting
any action. `model_usage` in the JSON result and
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
`stop` keeps defaults; `confirm` uses the [agent's ranking and three-pair
rule](#run-the-agent). Missing access, invalid decisions and request failures
end the run as incomplete. To exercise simulated responses locally:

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

The supported engine includes the [replay contract](https://github.com/timfewi/sangulum-engine/blob/8b62c2d04e2c8c23394c741b7170b4711cfcb4c6/docs/cli-v1.md#checkpoints-and-replay-additive-v1-operations)
introduced in M2. Check it in a **new** private home with the engine from setup:

```sh
python3 -B bench/check_replay.py --engine "$SANGULUM_ENGINE" --output "$RESULTS"
```

The check breaks a Blood build, drops the branch and replays the failed run
by ID. It repairs that private copy, runs the normal tests and output check,
then replays the build and probe. The replay builds use compact Blood output:
replay compares exact log bytes, and normal measurement JSON includes variable
peak memory. Missing replay support or an invalid reply fails the check.
Neither command collects expired data.

### Hand off a failed build

After `check-replay` exits, give the next person the printed evidence
directory and **failed run ID** (`failed_run` in `experiment.json`).
Before collection, use the same toolchain and `SANGULUM_ENGINE` on the same
machine with access to that private home. Substitute those two values below.
The original branch is already gone. Use a fresh branch name each time.

```sh
engine="${SANGULUM_ENGINE:?set the engine from setup}"
export SANGULUM_HOME="/absolute/path/to/evidence/engine"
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

The engine captures the workspace and private roots before each `exec`.
The source manifest commits the capture. Dropping a branch removes its
workspace and logs but retains a small completion key for each committed
input until collection. An older input without proof whose source was
already dropped before this release fails replay with `input_unavailable`.
Treat this as an engine error and stop the check.

Named branches, replays and checkpoints can keep inputs
referenced. The prepared base `original` is retained too. M1 runs, setup
and interrupted runs have no replayable inputs. Replay inherits the current
host environment. Run IDs are in `experiment.json` and `operations.jsonl`.

For an expired, idle experiment, set `run` to its **printed evidence directory**.
With the same engine, preview the scope first:

```sh
engine="${SANGULUM_ENGINE:?set the engine from setup}"
export SANGULUM_HOME="${run:?set run to the evidence directory}/engine"
"$engine" list --json
"$engine" gc --dry-run --json
```

After `runner_lost`, a foreground command may still be writing. If inspection
or GC returns `busy`, wait for the writers to stop. For a listed interrupted
trial, wait for `inspect` to succeed and save any needed logs before
`"$engine" drop BRANCH --json`, substituting its name. Preview again.
`"$engine" gc --collect --json` removes **all** unreferenced inputs in this
home, ending their replay window. Compare `candidates` with `collected`.
To also retire the unused base, preview with
`"$engine" gc --dry-run --expire original --json` and, after review, run
`"$engine" gc --collect --expire original --json`. Active or referenced
objects cannot be retired. The tuner's copied logs, inputs and reports
outside `engine/` survive engine collection.

## Optional Tuner release benchmark

From the [clean-clone setup](#build-from-clean-clones), keep
`SANGULUM_ENGINE` set to `"$RESULTS/bin/engine"`. Set `TESTED_SHA256` to
the digest the builder printed next to that executable, not the archive
or tuner digest. From the tuner root, create the clean input once for
either the unbudgeted or [budgeted](#budgeted-release-waves) runs.
Use trusted inputs and canonical absolute paths. Each invocation creates a
private `tuner.*` directory under `RESULTS`, including a new engine home.
Both disposal modes **permanently retire successful replay inputs**.
Keep the home exclusive to the benchmark.

```sh
set -eu
git clone --local --no-hardlinks --no-tags --single-branch . "$RESULTS/input"
rev=$(git -C "$RESULTS/input" rev-parse HEAD)
```

For an unbudgeted comparison:

```sh
set -eu
for mode in fresh prepared; do
  for disposal in end wave; do
    systemd-run --user --scope --quiet -p RuntimeMaxSec=90s -p TimeoutStopSec=3s -- \
      python3 -B bench/measure_tuner.py \
        --engine "${SANGULUM_ENGINE:?}" --engine-sha256 "${TESTED_SHA256:?}" \
        --source "$RESULTS/input" --rev "$rev" --output "$RESULTS" \
        --case "$mode" --builds 4 --concurrency 2 --disposal "$disposal" --seconds 80
  done
done
```

Without a user systemd instance, run the Python command directly. Scope
counters are optional. `--builds` accepts 1, 2, 4 or 8; `--concurrency` is
1–4 (default 2, capped at the count). `--seconds` is 1–80 (default 80).
`fresh` imports one base per build; `prepared` first builds and checks one
shared original. Both use writable directory forks, distinct title edits,
one Blood worker, release builds, five uncached native tests and exact
`--help` checks. `end` holds verified trials until the last wave; `wave`
retires them before starting the next.

For these unbudgeted runs, compare only `complete` cases (exit 0) with
matching `inputs.json`, build count and concurrency. Check the per-trial
hashes in `result.json`.
`first_checked_ns` includes setup; `elapsed_ns` includes disposal and final
checks. See [timing and storage limits](.tabula/engine.md#tuner-release-benchmark).
Keep the directory private. On `incomplete` (exit 1) or interruption, wait
for locks to clear, then [list the retained objects](#preview-and-clean-expired-data)
and use `"$engine" inspect NAME --json` before any manual cleanup. Earlier
waves may already be gone. Start a new case rather than resuming one.

### Budgeted release waves

The supported engine includes [project admission](https://github.com/timfewi/sangulum-engine/blob/8b62c2d04e2c8c23394c741b7170b4711cfcb4c6/docs/cli-v1.md#project-admission).
Older binaries without `limits` fail the budgeted preflight before any
build. Use the engine from the builder and the same `TESTED_SHA256`,
clean `input` clone, `rev` and `RESULTS` [as above](#optional-tuner-release-benchmark).
This example selects two prepared slots. In Bash:

```sh
systemd-run --user --scope --quiet -p RuntimeMaxSec=90s -p TimeoutStopSec=3s \
  -p CPUQuota=200% -p MemoryMax=1G -p MemorySwapMax=0 -- \
  python3 -B bench/measure_tuner.py \
    --engine "${SANGULUM_ENGINE:?}" --engine-sha256 "${TESTED_SHA256:?}" \
    --source "$RESULTS/input" --rev "$rev" --output "$RESULTS" \
    --case auto --objective batch --builds 4 --concurrency 2 --disposal wave \
    --cpu 2 --memory-mib 1024 --disk-mib 2560 --seconds 80
```

Supply all three budgets together as positive decimal integers without
signs or leading zeros. The maxima are 65,536 CPU units and 1,073,741,824
MiB each for memory and disk. Budgets require `--disposal wave`. `auto`
requires budgets; explicit `fresh` and `prepared` can use them without
switching modes. Without budgets those two modes make no policy requests.
Only `auto` accepts `--objective`.

The driver tries widths one and two, bounded by the edit count, CPU units
and `--concurrency`. It takes the widest fit for each mode:

| Mode     | Width | Minimum RAM (MiB) | Minimum project disk (MiB) |
| -------- | ----: | ----------------: | -------------------------: |
| fresh    |     1 |               512 |                        896 |
| fresh    |     2 |               896 |                       1792 |
| prepared |     1 |               640 |                       1280 |
| prepared |     2 |              1024 |                       2560 |

`first` favors fresh to avoid preparing the original. `batch` (default)
chooses fresh for one edit, two edits in one parallel wave, or when only
fresh fits. At equal widths it otherwise chooses prepared. When two fresh
slots but only one prepared slot fit, it chooses fresh for four edits and
**prepared for eight** (`admission.reason: eight_edit_crossover`). The
eight-edit choice trades a later first result for the chance to recover
setup time across the batch. If nothing fits, the driver records
`incomplete` without starting work.

These are single-host estimates for this fixed workload. Each slot budgets
one CPU and 384 MiB RAM, plus 128 MiB of headroom per fresh case or 256 MiB
per prepared case. The 256 MiB command write estimate is a minimum. The
disk floors include retained inputs, captures, overlapping reservations
and margin. The engine can still refuse work. Use external cgroups and
filesystem quotas for hard ceilings.

In `result.json`, `admission` records the request, both feasible widths,
estimates, blocking caps, decision, policy and verified idle snapshots.
`case` and `concurrency` are the selection. `verified_builds_per_second`
counts edits over the entire successful case. `--seconds` covers preflight,
policy checks, setup, all waves, disposal and verified policy removal.
`scope_cpu_s` and `peak_including_cache_bytes` are null without suitable
scope counters. `max_observed_bytes` is the largest engine disk reading at
policy checks, not a continuous peak.

An error stops new work. There is no automatic retry, fallback or cleanup
after failure. Earlier waves may already be retired. Keep the printed
directory private. With its `engine/` as `SANGULUM_HOME`, query the same
binary with `limits --json` before inspecting retained state. A timeout can
leave live reservations or an enabled policy. Wait for idle before manual
recovery; never share the home or reuse it for another measurement.

#### Compare two fresh slots with one prepared slot

For this fixed release workload, separate single-host comparisons favored
fresh at four edits and prepared at eight for total time. Fresh returned
the first correct result sooner. These observations informed the rule;
other hosts, filesystems and workloads can differ.

Use the same supported engine, digest and clean input above. In Bash, set
`BENCH_CPUS` to an available CPU list for `taskset`. Run one profile at a
time: 1024 MiB RAM and 1792 MiB disk limit prepared width by disk; repeat
separately with 896 MiB RAM and 2560 MiB disk to limit it by RAM.

```sh
set -eu
ram=1024
disk=1792
for edits in 4 8; do
  for mode in fresh prepared prepared fresh fresh prepared; do
    systemd-run --user --scope --quiet -p RuntimeMaxSec=90s -p TimeoutStopSec=3s \
      -p CPUQuota=200% -p "MemoryMax=${ram}M" -p MemorySwapMax=0 -- \
      taskset -c "${BENCH_CPUS:?}" python3 -B bench/measure_tuner.py \
        --engine "${SANGULUM_ENGINE:?}" --engine-sha256 "${TESTED_SHA256:?}" \
        --source "$RESULTS/input" --rev "$rev" --output "$RESULTS" \
        --case "$mode" --builds "$edits" --concurrency 2 --disposal wave \
        --cpu 2 --memory-mib "$ram" --disk-mib "$disk" --seconds 80
  done
done
```

Pair runs 1–2, 3–4 and 5–6 at each edit count. Require matching
`inputs.json`, edit and product hashes, complete status, and widths two for
fresh and one for prepared. Compare `elapsed_ns` and `first_checked_ns` within each pair.
Report all three pairs per count, keeping the profiles separate. To check
the selector, replace `--case "$mode"` in a single invocation with
`--case auto --objective batch` or `--case auto --objective first`.

## Optional external AnTT benchmark

`bench/measure_antt.py` measures a fixed external Cargo edit cycle through
the directory CLI v1. It is independent of `tune` and needs no connector.
Use Linux, Python 3.11+, user systemd with cgroup v2, `taskset` and
unprivileged Bubblewrap. Use canonical absolute paths and trusted inputs.

### Prepare public inputs

Follow [Build from clean clones](#build-from-clean-clones) through the
toolchain setup. In Bash at the tuner root, use a new `RESULTS` directory
outside both clones. The [Linux builder](bench/build_linux.py) checks the
[pinned source archive](bench/engine.py) and prints one digest per binary.
Take the line ending in `/engine`, not the source archive or tuner line:

```sh
set -euo pipefail
umask 077
mkdir -p "$HOME/scratch"
RESULTS=$(mktemp -d "$HOME/scratch/work.XXXXXXXX")
python3 -B bench/build_linux.py --engine-revision
python3 -B bench/build_linux.py ../engine "$RESULTS/bin" | tee "$RESULTS/build.txt"
TESTED_SHA256=$(awk '/  .*\/engine$/ {print $1}' "$RESULTS/build.txt")
BIN_DIR="$RESULTS/engine-only"
mkdir "$BIN_DIR"
install -m 500 "$RESULTS/bin/engine" "$BIN_DIR/engine"
printf '%s  %s\n' "$TESTED_SHA256" "$BIN_DIR/engine" | sha256sum -c -
```

Only the regular executable `BIN_DIR/engine` is copied into the read-only
tool mount. The driver checks the required digest before launch and every
CLI call. The private ledger records `engine_sha256` and the shared source
target `engine_target`. A digest identifies bytes, not their source revision.

For the workload, clone the public Rattle repository with symlinks intact.
Archive **from `antt/` at the commit**, without a prefix or local export
attributes. This preserves the commit metadata and selects 24,030 entries.
Keep upstream Apache-2.0 and dependency license notices.

```sh
RATTLE="$RESULTS/rattle"
VENDOR="$RESULTS/vendor"
rev=3237c1496bb7566637d2bacf51c67d8c984d4e56
git clone --no-checkout https://github.com/anthropics/rattle.git "$RATTLE"
git -C "$RATTLE" checkout --detach "$rev"
test "$(git -C "$RATTLE" rev-parse HEAD:antt)" = 622e065c08bc3f4300aabff45c91902fb0d28b38
git --no-replace-objects -c tar.umask=0002 -C "$RATTLE/antt" archive \
  --format=tar -o "$RESULTS/antt.tar" "$rev"
printf '%s  %s\n' d261d4f06da153609edef7307f5111a3182c8488af5b46e5b59a4953f7531b18 \
  "$RESULTS/antt.tar" | sha256sum -c -
```

While connected, fetch the 21 crates.io archives listed in **`antt/Cargo.lock`**.
Check the lock and each package before unpacking. Use the published files
unchanged, versioned directory names and sorted checksum JSON with Python's
default spacing and no trailing newline. The final typed tree hash includes
those JSON bytes; `cargo vendor` output can differ. Run once into a new path:

```sh
python3 -IB - "$RATTLE/antt/Cargo.lock" "$VENDOR" <<'PY'
import hashlib, io, json, sys, tarfile, tomllib
from pathlib import Path, PurePosixPath
from urllib.request import urlopen

sys.path.insert(0, str(Path("bench").resolve()))
from antt import LOCK_SHA, fingerprint
from antt_case import VENDOR

lock, dest = map(Path, sys.argv[1:])
raw = lock.read_bytes()
if hashlib.sha256(raw).hexdigest() != LOCK_SHA:
    raise SystemExit("Unexpected AnTT lock")
dest.mkdir()
for pkg in tomllib.loads(raw.decode())["package"]:
    if "source" not in pkg:
        continue
    if pkg["source"] != "registry+https://github.com/rust-lang/crates.io-index":
        raise SystemExit("Unexpected registry")
    name = pkg["name"]
    key = f'{name}-{pkg["version"]}'
    with urlopen(f"https://static.crates.io/crates/{name}/{key}.crate", timeout=30) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != pkg["checksum"]:
        raise SystemExit(f"Wrong archive: {key}")
    folder = dest / key
    folder.mkdir()
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            path = PurePosixPath(member.name).relative_to(key)
            if member.isdir():
                continue
            if not member.isfile() or ".." in path.parts:
                raise SystemExit(f"Unsafe member: {member.name}")
            content = archive.extractfile(member).read()
            target = folder / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as out:
                out.write(content)
            files[str(path)] = hashlib.sha256(content).hexdigest()
    with (folder / ".cargo-checksum.json").open("x") as out:
        json.dump({"files": files, "package": pkg["checksum"]}, out, sort_keys=True)
if fingerprint(dest) != VENDOR:
    raise SystemExit("Unexpected vendor tree")
print("Verified vendor tree:", VENDOR)
PY
```

### Run offline

Set `LINUX` to a trusted read-only Linux root with Python 3.11+, Git, GNU
tar, coreutils, findutils, a native linker, libc development files and
the libraries needed by the built Engine. Install the upstream
`nightly-2026-08-15` toolchain from `antt/rust-toolchain.toml` directly
under `/opt/rust` inside that root. Use regular `rustc`, `rustdoc` and
`cargo` binaries, not rustup proxies. The [input checks](bench/antt_case.py)
pin the release and upstream commits and check the recorded tool digests
across stages. Provide empty `/dev`, `/proc`, `/tmp`, `/vendor`, `/source`,
`/engine` and `/work` mount points. Set `BWRAP` to the canonical trusted
Bubblewrap executable. Use a new `CASE_DIR` on executable storage outside
the checkout and inputs, with an existing parent. The driver never downloads.

```sh
CASE_DIR="$RESULTS/prepared-1"
python3 -IB bench/measure_antt.py \
  --linux "$LINUX" --rattle "$RATTLE" --vendor "$VENDOR" \
  --bin-dir "$BIN_DIR" --engine-sha256 "${TESTED_SHA256:?}" \
  --bwrap "$BWRAP" --output "$CASE_DIR" \
  --case prepared --builds 1 --operation-seconds 85 --seconds 360
```

Run one case at a time. `fresh` imports an uncompiled base per edit. `prepared`
pays once to compile the unmodified package without running tests or adding
the example. Each edit forks its own original. Counts 1, 2, 4 and 8 take
prefixes of Arrow, Lambda, Max, MapsTo, And, Or, Top, Bot. Use the same
count, inputs and budgets for a comparison.

The controller starts a separate 90-second scope for setup, optional seed,
each fork/edit, each build, each verification with disposal, and final
checks. Each has CPUs 0–3, 400% quota, 6 GiB RAM, no swap, 300 tasks and
an offline namespace. One engine slot, 12 GiB project admission, 2 GiB
job write estimate. Admission is not a disk quota. Each group gets
1–85 seconds including startup, clipped to the remaining overall budget
(`--seconds` 1–2400). No retries or resumptions.

Both `exec` captures count. With four jobs and four test threads, compile
`cargo test --frozen --package antt-text --no-run --message-format=json`,
then run the same command without `--no-run` and execute the emitted
[example](bench/sangulum_diagnostics.rs) directly. Require rebuilt package
artifacts, unchanged binaries through verification, all six original suites
and exact byte spans and descriptions. The 506 complete `test … ... ok`
lines, including annotations, sorted globally with a final LF per line,
hash to `d2c90f70e621cd708aca924cf2fa9260225ff463f5c9631a537c43d872a1f88e`.
After Cargo exits, only hard links fully accounted for inside that writer's
build and target directories may be separated. Verify each copy's SHA-256,
mode and nanosecond modification time before and after replacement.
Reported dependency freshness does not establish a speedup.

Only stdout and `result.json` are aggregate results. Compare **complete**
cases (exit 0) only. `first_checked_ns` includes setup through the first
verified edit; `elapsed_ns` includes transitions, cleanup and policy
readback, excluding final report writing. Stage times include CLI and
worker times in `totals`; do not add them. CPU covers controller and
returned scopes. Peak RSS is a high-water mark, separate from scope memory
including cache. Disk is the largest sampled engine charge. Counters may
be partial after failure.

Keep `ledger.json`, `diagnostics`, `bin/`, `driver/` and `work/` private. On
`incomplete` or interruption there is no rate. Stop, wait for idle `limits`
and inspect retained objects before [manual cleanup](#preview-and-clean-expired-data)
with the same mounts and `/work/state` as `SANGULUM_HOME`. Successful cases
permanently collect both replay inputs per edit and expire their bases.
Run the [synthetic contract tests](bench/test_antt.py) without Rust:
`python3 -B -m unittest discover -s bench -p test_antt.py`.

## Export the pinned engine for benchmarks

For M3 or TinyCC, start in the tuner root with the `../engine` clone from
[setup](#build-from-clean-clones). In Bash, verify the same unprefixed tar
as the Linux builder before extracting the tools and fixtures:

```sh
set -euo pipefail
results=$(mktemp -d "$HOME/scratch/work.XXXXXXXX")
pin=$(python3 -B bench/build_linux.py --engine-revision)
(
  umask 077
  git --no-replace-objects -c tar.umask=0002 -C ../engine archive --format=tar "$pin" > "$results/engine.tar"
  test "$(git get-tar-commit-id < "$results/engine.tar")" = "$pin"
  printf '%s  %s\n' 875cc32fe35bd30f60eb82b016ab636b4f6921ebb85c7b5e5a507228204d925e \
    "$results/engine.tar" | sha256sum -c -
  mkdir "$results/source"
  tar -xf "$results/engine.tar" -C "$results/source"
)
```

## Optional M3 shared builds

The separate [benchmark](bench/measure_m3.py) uses the
[M3 recipe contract](https://github.com/timfewi/sangulum-engine/blob/8b62c2d04e2c8c23394c741b7170b4711cfcb4c6/docs/cli-v1.md#optional-shared-builds).
Ordinary tuning stays offline by default and never enables build sharing.
If the engine detects cache corruption, it disables reuse across the entire
cache root. A run missing a required hit cannot qualify for comparison.
[Export the pinned engine](#export-the-pinned-engine-for-benchmarks), then
use the **engine's** development shell for its `SANGULUM_BLOOD_V1_PATH`,
Blood and Clang. Continue in the same Bash session on Linux with user systemd:

```sh
tuner_root=$PWD
cd "$results/source"
devenv shell -- just build
install -m 500 build/sangulum "$results/engine"
expected=$(sha256sum < "$results/engine")
for scenario in parallel serial controls; do
  systemd-run --user --scope --quiet -p RuntimeMaxSec=90s -p TimeoutStopSec=3s -- \
    devenv shell -- python3 -B "$tuner_root/bench/measure_m3.py" \
      --engine "$results/engine" --engine-sha256 "${expected%% *}" \
      --case "$scenario" --output "$results"
done
```

The absolute executable and expected SHA-256 are required. The driver
checks the binary before each operation and after cleanup. The digest
guards against replacement; it cannot establish build provenance.
Each case uses the tuner's committed `HEAD` with
`--recipe blood-v1 --package fixtures/tiny --profile release --jobs 1`:

- `parallel`: two overlapping `observe` builds, then two concurrent
  `coalesce` preparations in a fresh home. Require two bases, one job,
  one actual command and one join.
- `serial`: two observed builds versus a cold `artifact` build and warm
  hit. Both observation baselines must record a duplicate.
- `controls`: cold build, hit, forced `verify` matching the original bytes,
  then `--jobs 2` with a different environment fingerprint, new key and
  actual build. This case has no baseline or net estimate.

Every base gets its own writable fork. The driver checks source and
executable bytes, runs the fork's program for exactly `42` plus newline,
then executes the named uncached native release test separately. A hit or
join is never a test result. Cleanup drops the forks, previews collection
and removes expired bases and replay
inputs **only in the new benchmark homes**. Cached payloads can remain.

Keep the printed directory private. `inputs.json` records the revision and
digests; `result.json` includes the engine's `work` metrics, checks, wall
times and engine storage before and after cleanup. Raw responses and logs
stay alongside them. `net_saved_ns` is observed baseline wall time minus
matched treatment wall time, including per-arm setup, imports, hashing,
storage, copies, verification, disk scans and cleanup. Common input capture
and final reporting are outside those arms. Wait and command times overlap;
never sum them or treat `potential_saved_ns` as measured savings. Allocated
blocks can count shared extents more than once. Each comparison is one
local sample, possibly negative.

`--seconds` sets a case-wide budget (1–80, default 80). A timeout, missing
join, failed check or incomplete cleanup exits nonzero with `incomplete`
and no net figure. Partial evidence and interrupted state may remain.
After `worker_lost`, a surviving compiler can keep the build key and GC
busy until it stops.

## Optional TinyCC backend traces

The [local driver](bench/measure_tiny.py) runs the same small static x86-64
build on `directory`, `firecracker` or [experimental direct KVM](#experimental-direct-linux-kvm)
with the [pinned engine](#build-from-clean-clones). Both `tune` and the
Tuner release benchmark use directory forks. Neither needs a VM bundle or KVM.

Use trusted local inputs on Linux x86-64. [Export the pinned engine](#export-the-pinned-engine-for-benchmarks),
then make one clean input clone in the same Bash session:

```sh
git clone --local --no-hardlinks --no-tags --single-branch . "$results/input"
rev=$(git -C "$results/input" rev-parse HEAD)
```

For `directory`, `--vm-dir` needs only the pinned static `tcc` executable.
Set `TCC` to the trusted file (for example, `tcc` from an existing bundle),
`SANGULUM_ENGINE` to the checked engine and `TESTED_SHA256` to its recorded
**engine** digest. Use canonical absolute paths. The driver temporarily
stages a verified `tcc` copy under `--output` for the fixture's `PATH`,
so choose executable storage and a path without `:`. No VM images, KVM
or Nix are required to run this case.

```sh
export SANGULUM_VM_DIR="$results/tools"
mkdir -m 700 "$SANGULUM_VM_DIR"
install -m 500 "${TCC:?set the pinned TinyCC path}" "$SANGULUM_VM_DIR/tcc"
systemd-run --user --scope --quiet -p RuntimeMaxSec=90s -p TimeoutStopSec=3s -- \
  python3 -B bench/measure_tiny.py \
    --engine "${SANGULUM_ENGINE:?}" --engine-sha256 "${TESTED_SHA256:?}" \
    --vm-dir "${SANGULUM_VM_DIR:?}" --fixture "$results/source/fixtures/tiny/build.sh" \
    --source "$results/input" --rev "$rev" --output "$results" \
    --backend directory --case prepared --builds 4 --concurrency 2 --seconds 80 \
    --scope-counters --sample-disk-ms 20
```

The driver checks `tcc` against SHA-256
`9d49c20e1a050937b4d2aa85312f58990c6f658fde623dcb8fc9dcc29677e901`.
An existing private full bundle works too: set `SANGULUM_VM_DIR` to it and
run just the `systemd-run` command. For `--backend firecracker`, follow the
[image setup](https://github.com/timfewi/sangulum-engine/blob/8b62c2d04e2c8c23394c741b7170b4711cfcb4c6/docs/firecracker.md#local-setup)
in `$results/source`. Use the full bundle with `tcc`, `kernel`, `initrd`,
`mkfs`, `setpriv` and `firecracker`, its host tool closures and read/write
KVM access. Required files must be regular files, not symlinks.
For both VM backends, keep state on a local filesystem supporting
`O_TMPFILE` and `linkat` through `/proc/self/fd`. The capability probe
does not check the state filesystem.

For all three backends:

- `fresh` builds each target during a new `prepare`. `prepared` builds a
  common parent first, forks all siblings, then rebuilds on each with `exec`.
  Each target has a different expected exit value. Separate probes rerun
  the binaries after all writes; a late fork must still run the original.
- `--builds` accepts 1, 2, 4 or 8. `--concurrency` limits each wave to 1–8
  clients (default 2, capped at the count). `--seconds` covers the whole
  case, including cleanup (1–80, default 80).
- Exit 0 means `complete`. Only a successful `capabilities` reply with
  `available: false` yields `skipped` (77). Check the reason in `result.json`:
  for example, KVM access may be unavailable. Missing required files,
  a rejected compiler, failed requests or checks, malformed replies, boot
  errors and timeouts are `incomplete` (1). There is no retry or fallback.

Both monitoring flags are optional and off by default:

- `--scope-counters` reads cgroup v2 before preflight and after the case.
  Launch Python directly in a new user scope as above, with no sibling
  processes or child groups. `scope_status` is `disabled`, `unavailable`,
  `partial` or `measured`. Missing readings are `null`, not zero. Subtract
  `scope_before` from `scope_after` for CPU microseconds, reclaimed pages,
  memory limit events, OOM events and kills. Use the **absolute** final
  `peak_including_cache_bytes`; it includes startup, descendants and file cache.
  A skipped case has at most preflight costs.
- `--sample-disk-ms N` waits 1–1000 ms between scans of the entire private
  `SANGULUM_HOME` during builds, probes and disposal. `disk.periodic_max_bytes`
  can catch provisional files and new generations between checkpoints.
  `disk.final_bytes` is a separate scan after input rechecks. `disk.max_bytes`
  takes the largest periodic or checkpoint reading, including that final scan.
  Check `samples`, `races`, `scan_ns` and `thread_cpu_ns` in `disk`. Scans
  are non-atomic, can miss short spikes or count shared extents repeatedly,
  and cost time and CPU within the budget. This is neither a physical peak
  nor unique storage. Omit just this flag to check the effect of disk sampling.

Keep the printed directory private. In `inputs.json`, `rev` and
`archive_sha256` identify the clean workload imported from `--source`;
`driver_sha256` identifies the local benchmark script. The engine and build
fixture have separate hashes. `bundle` records only `tcc` for directory,
six files for Firecracker or three for direct KVM. For KVM,
`expected_guest_tcc_sha256` is the compiler pin, not a host file reading.
Each product probe must report that digest from inside the guest, along
with the expected instance, hostname and sequence. In `result.json`, `first_correct_ns`
includes preflight and any parent preparation up to the first verified target
log. `batch_ns` excludes those initial costs but includes the prepared forks.
Use `elapsed_ns` for the whole run through probes, drops, collection and
input rechecks. `built_bytes`, `checked_bytes` and `retained_bytes` sample
engine storage after building, verification and cleanup respectively. They
do not measure peak disk use. Compare complete cases only, with identical
inputs, case, count, concurrency and monitoring settings. See the
[measurement limits](.tabula/engine.md#tinycc-backend-traces).

### Experimental direct Linux KVM

The [pinned CLI v1](https://github.com/timfewi/sangulum-engine/blob/8b62c2d04e2c8c23394c741b7170b4711cfcb4c6/docs/cli-v1.md#experimental-kvm-backend)
includes an experimental direct monitor. Build with Linux x86-64 KVM
headers. Use the [guest setup](https://github.com/timfewi/sangulum-engine/blob/8b62c2d04e2c8c23394c741b7170b4711cfcb4c6/README.md#local-vm-forks)
in `$results/source`, then run the TinyCC command above with `--backend kvm`
and `--vm-dir` pointing to the bundle. An incompatible CLI fails (1).
Only a compatible, successful capability reply
with `experimental: true`, `format: "kvm-x86_64-linux-full-v1"` and
`available: false` skips (77). Each named KVM snapshot must match this
format and the SHA-256 of the trimmed local Linux boot ID.

### Reproduce the historical comparison

The [single-host results](#single-host-tinycc-comparison) used the earlier
[experimental CLI v1](https://github.com/timfewi/sangulum-engine/blob/46fcbe20dd0658d94a6a01b0d3f19feec482c197/docs/cli-v1.md#experimental-kvm-backend).
Use the **same experimental executable** for both sides. From the
[original driver checkout](https://github.com/timfewi/sangulum-build-tuner/tree/a4de3807e31e4e3eb34ca2196bc4ce1adcee91df)
in the [development shell](#development), use Bash, a full sibling
`../engine` clone, Linux x86-64 KVM headers, read/write `/dev/kvm` access
and a systemd user session with cgroup v2. The older, clean tuner commit
below is only the guest input.
The [original fixture](https://github.com/timfewi/sangulum-engine/blob/46fcbe20dd0658d94a6a01b0d3f19feec482c197/fixtures/tiny/build.sh)
compiles and runs a static C program, not the tuner. The driver requires
the fixture's exact bytes, including the final newline.

```sh
set -euo pipefail
mkdir -p "$HOME/scratch"
results=$(mktemp -d "$HOME/scratch/work.XXXXXXXX")
engine_rev=46fcbe20dd0658d94a6a01b0d3f19feec482c197
rev=b3eeddf6da058fcc32282bfa2958ab8748710efc
git --no-replace-objects -C ../engine archive --prefix=source/ "$engine_rev" | tar -xf - -C "$results"
git clone --local --no-hardlinks --no-checkout . "$results/input"
git -C "$results/input" checkout --detach "$rev"
engine="$results/engine"
(cd "$results/source" && BLOOD_DB="$results/db" blood --frozen build --release -o "$engine")
expected=$(sha256sum < "$engine")
sha256sum "$engine" bench/measure_tiny.py "$results/source/fixtures/tiny/build.sh"
```

Follow the [pinned image setup](https://github.com/timfewi/sangulum-engine/blob/46fcbe20dd0658d94a6a01b0d3f19feec482c197/docs/firecracker.md#local-setup)
in `$results/source` to obtain the kernel, Firecracker 1.19.0 and locked
tools. Set `KERNEL`, `FC`, `BUSYBOX`, `TCC`, `MKFS` and `SETPRIV` to their
absolute paths. Use that revision's [guest packer](https://github.com/timfewi/sangulum-engine/blob/46fcbe20dd0658d94a6a01b0d3f19feec482c197/guest/setup.py)
for both bundles:

```sh
pack="$results/source/guest/setup.py"
guest=(--kernel "$KERNEL" --busybox "$BUSYBOX" --tcc "$TCC" --mkfs "$MKFS")
python3 -B "$pack" --backend kvm --out "$results/kvm" "${guest[@]}"
python3 -B "$pack" --backend firecracker --out "$results/firecracker" "${guest[@]}" \
  --firecracker "$FC" --setpriv "$SETPRIV"
```

Direct KVM hashes only `kernel`, `initrd` and executable `mkfs`, even in
a full bundle. TinyCC is inside the initrd. Keep the host `mkfs.ext4`
dynamic loader and shared libraries available, including its Nix store
closure. Copying the formatter alone can produce “No such file or directory”.
Direct KVM also needs `memfd_create` and access to `/proc` file descriptors.

Run each case in a fresh private scope. The first backend alternates by
pair. The last two pairs keep scope counters but omit the disk sampler.

```sh
backends=(firecracker kvm)
pair() {
  local mode=$1 count=$2 backend
  shift 2
  for backend in "${backends[@]}"; do
    systemd-run --user --scope --quiet -p RuntimeMaxSec=90s -p TimeoutStopSec=3s \
      -p CPUQuota=200% -p MemoryMax=1G -p MemorySwapMax=0 -- \
      python3 -B bench/measure_tiny.py --engine "$engine" --engine-sha256 "${expected%% *}" \
        --backend "$backend" --vm-dir "$results/$backend" --fixture "$results/source/fixtures/tiny/build.sh" \
        --source "$results/input" --rev "$rev" --output "$results" \
        --case "$mode" --builds "$count" --concurrency 2 --seconds 80 --scope-counters "$@"
  done
  backends=("${backends[1]}" "${backends[0]}")
}
for job in fresh:1 prepared:1 prepared:2 fresh:2 fresh:4 prepared:4 prepared:8 fresh:8; do
  pair "${job%:*}" "${job#*:}" --sample-disk-ms 20
done
pair fresh 8
pair prepared 8
```

### Single-host TinyCC comparison

**Direct KVM was slower to the first verified result and to completion
in all eight pairs on this host.** All 60 targets passed (404 CLI calls).
Each cell is **Firecracker / direct KVM**, one run each, at most two
clients, two CPUs of quota, 1 GiB memory and no swap. First includes setup
through the first checked build log; total includes separate product probes
and cleanup. CPU is private scope time. Peak memory includes file cache.
Disk is the largest sampled engine-home allocation (20 ms between scans);
reflinks can count shared extents more than once.

| Case     | Targets |   First (s) |   Total (s) |       CPU (s) |      Peak (MiB) |      Disk (MiB) |
| -------- | ------: | ----------: | ----------: | ------------: | --------------: | --------------: |
| fresh    |       1 | 0.61 / 0.74 | 1.36 / 1.66 |   1.19 / 1.46 |   404.8 / 500.9 |   302.8 / 302.8 |
| fresh    |       2 | 0.62 / 0.75 | 1.44 / 1.74 |   2.17 / 2.70 |   771.1 / 985.0 |   605.6 / 605.7 |
| fresh    |       4 | 0.59 / 0.75 | 2.71 / 3.33 |   4.25 / 5.42 | 1024.0 / 1024.0 | 1009.3 / 1009.5 |
| fresh    |       8 | 0.61 / 0.75 | 6.06 / 7.21 |  9.90 / 12.25 | 1024.0 / 1024.0 | 1816.8 / 1817.1 |
| prepared |       1 | 1.24 / 1.52 | 2.50 / 3.11 |   2.29 / 2.87 |   532.4 / 630.4 |   403.7 / 403.8 |
| prepared |       2 | 1.22 / 1.55 | 2.53 / 3.17 |   3.20 / 4.10 |   661.8 / 857.2 |   504.7 / 504.8 |
| prepared |       4 | 1.43 / 1.86 | 3.67 / 4.77 |   5.19 / 6.80 |  919.6 / 1024.0 |   706.6 / 706.7 |
| prepared |       8 | 2.01 / 2.36 | 6.59 / 8.30 | 10.61 / 13.59 | 1024.0 / 1024.0 | 1110.3 / 1110.5 |

At eight targets both backends reached the memory limit and reclaimed
pages. Without disk sampling, totals were 6.13 / 7.27 s fresh and
6.76 / 8.35 s prepared. Sampled runs used 0.36–0.56 s more CPU but
finished slightly earlier. Single pairs cannot isolate sampler overhead.
All 20 runs completed with no OOM events and zero engine-home bytes
retained after collection.

Every row and control used driver SHA-256
`3c5ffff42f83a388dd9c09a677e99e6af2e84b68080fd7a71e91d10282edb291`
and engine SHA-256
`e91bcf23cd8695eda3b97563a9643eef39175f6a712cdd134b046298a54bba6a`.
Record your own build digest: the development shell's library search
path can change the binary. This workload does not test directory command
supervision or shared-build lifetime after a client exits.

### Inspect an interrupted trace

After the client exits and releases its locks, set `run` to the printed
trace directory. Use the same host, bundle and checked engine. In Bash
with `jq`, inspect just the inventory and run status:

```sh
(
  set -euo pipefail
  export SANGULUM_HOME="${run:?set the trace directory}/state"
  export SANGULUM_VM_DIR="${SANGULUM_VM_DIR:?}"
  test -d "$SANGULUM_HOME"
  printf '%s  %s\n' "${TESTED_SHA256:?}" "${SANGULUM_ENGINE:?}" | sha256sum -c -
  "$SANGULUM_ENGINE" list --json | jq -e '.objects | map({name,backend,kind,run_ids})'
  "$SANGULUM_ENGINE" gc --dry-run --json | jq -e '{dry_run,candidates}'
  if test -n "${TRACE_OBJECT:-}"; then
    "$SANGULUM_ENGINE" inspect "$TRACE_OBJECT" --json |
      jq -e '{name,backend,state,run_ids,sequence:.vm.sequence,generation:.vm.generation,last:(.run | {run_id,result,exit_code})}'
  fi
)
```

Leave `TRACE_OBJECT` unset for the first pass, then set it to a listed name and
repeat. Check its backend, `run_ids`, latest `run` and, for guests, `vm.sequence`
and `vm.generation`.
An interrupted preparation may publish nothing; a lost reply does not prove
rollback. Preserve the logs before retiring branches or bases. Follow
[VM recovery](https://github.com/timfewi/sangulum-engine/blob/8b62c2d04e2c8c23394c741b7170b4711cfcb4c6/docs/firecracker.md#recovery)
and use a new trace for any later measurement.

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
`~/code/.worktrees/sangulum-build-tuner/`. See the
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
just build                 # writes build/sangulum, on PATH in this shell
sangulum --version
sangulum --help
```

`just fmt` formats the project; `just fmt-check` checks without writing.
Blood 0.0.25 has no `blood fmt`, so the project normalizes indentation tabs,
trailing whitespace and line endings in both packages' manifests and sources.

`just check` runs the fast pre-commit checks, including Blood check, lint and
tests. `just verify` includes those checks, a native build and the flake check.
See the [project guide](.tabula/ENTRY.md) for toolchain and source ownership.

## License

Sangulum Build Tuner is licensed under the [Apache License, Version 2.0](LICENSE).
The project tooling adapted from [repo-scaffold](https://github.com/timfewi/repo-scaffold)
retains its [MIT license](LICENSE.repo-scaffold).

The [Blood skill](.agents/skills/blood/SKILL.md), examples, and references are
vendored from [anomalyco/blood at 2b99255](https://github.com/anomalyco/blood/tree/2b99255f1be4559374d97afedc34193628bab921/skills/blood)
under the [upstream MIT license](.agents/skills/BLOOD-LICENSE.txt).
