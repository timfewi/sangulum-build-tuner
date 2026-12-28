# Engine integration

`ENGINE_REVISION` in the [CLI client](../bench/engine.py) owns the supported
engine commit. Keep the [setup links](../README.md#build-from-clean-clones)
and this [CLI reference](https://github.com/timfewi/sanguis-engine/blob/dcb87b62c7b8fb5c00f8464e35c723311cfdb559/docs/cli-v1.md)
aligned with it. [Tuning](../bench/tune.py) records it as `engine_target`;
the [M3 driver](../bench/measure_m3.py) records it as `reference`. These
are targets, not provenance claims about an arbitrary executable.

## Portable build

The [Linux builder](../bench/build_linux.py) prints the pin with
`--engine-revision`. It archives the commit with replacement objects disabled
and checks the tar commit ID before extraction. It reports the archive and
binary SHA-256 digests. Both release builds use the same tools with separate
[private compiler state](../bench/baseline.py). Ordinary tuning uses literal
commands, never a named recipe. Only the M3 benchmark requires the
engine's pinned shell and `SANGUIS_BLOOD_V1_PATH`.

## Replay and retention

The [integration check](../bench/check_replay.py) exercises the replay
contract introduced in M2. It creates a syntax error, drops the branch and
replays the failed run by ID. It checks exit, diagnostics, lineage, argv and
the pre-command package-cache marker, then repairs and tests the new branch.
It checks reported child roots and watches the source branch for writes during
build replay. Probe replay must also work after drop. Use compact Blood
diagnostics: variable `peak_rss_bytes` in measurement JSON would change the
log hash. The engine always receives `--json`. Any changed outcome fails.

The [terminal handoff](../README.md#hand-off-a-failed-build) uses the same
private home, engine and failed run ID. Repair only the workspace returned
by `inspect`. Dropping a branch retains replay inputs. Tuning and replay
never collect automatically. Review `list` and `gc --dry-run` in that home
before `gc --collect`. Named bases require `--expire`; see the
[retention procedure](../README.md#preview-and-clean-expired-data).

## Tuner release benchmark

The [opt-in driver](../bench/measure_tuner.py) uses the directory CLI v1
with an explicit executable and digest. See [clean-clone commands](../README.md#optional-tuner-release-benchmark).
Check the digest before each request. Require a clean source at the full
commit, match the engine archive, and recheck inputs at the end. Use the
[client](../bench/engine.py) to validate independent roots, history and
literal commands. A shared-build record cannot stand in for an execution.

Fresh cases import a base per target up front. Prepared cases run
[setup](../bench/prepare.py) in place once and verify the original. Fork
only the current wave. Change one title per index; check the resulting
bytes, exact [test names and help text](../bench/workload.py), log hashes
and distinct products. Check base workspace and private-root metadata for
writes after each wave. A failed check stops admission and disposal. Keep
the raw replies, copied logs and remaining home for inspection.

Only verified successes are disposable. Drop the checked branches together
at the end or after each wave. Require the exact three execution input IDs
per branch in the GC preview and receipt. Expire checked bases individually;
finish with empty inventory and preview. GC acts on the entire home and a
preview does not lock its candidates. Never share this home.

Both wall clocks start before preflight. `first_checked_ns` ends at the
earliest individually verified product, before the wave barrier. `elapsed_ns`
includes disposal and input rechecks, excluding the final report write.
Edits use monotonic wall time; build, test and probe durations
come from the engine (setup uses child wall time). Parallel build intervals
must overlap; their sum is not wall time. `wait4` CLI CPU includes waited
children; controller CPU excludes separate Git processes. Optional Linux v2
[scope readings](../bench/metrics.py) cover a transient scope with only
the controller at sampling.
Subtract CPU and reclaimed-page counters, not the peak including startup
and file cache. Missing readings are null.

`ready_bytes`, wave `checked_bytes`, `dropped_bytes`, `collected_bytes` and
final `retained_bytes` sample [allocated blocks](../bench/baseline.py) in
the engine home only. Reflinks may count repeatedly and peaks between scans
are unknown. These are individual observations on a shared host. The
[guards](../bench/test_tuner.py) cover evidence, timing, privacy and disposal.

## Optional M3 measurement

The [driver](../bench/measure_m3.py) uses the
[published recipe](https://github.com/timfewi/sanguis-engine/blob/dcb87b62c7b8fb5c00f8464e35c723311cfdb559/docs/cli-v1.md#optional-shared-builds)
on committed [tiny](../fixtures/tiny/src/main.blood). Check the supplied
engine digest throughout. Compare two observed executions with either a
concurrent build and join or a cold build and hit. The parallel baseline
must overlap. Controls verify a warm key by rebuilding and change only
the worker count to force a miss. Every delivery needs a writable fork,
exact output and its own [uncached release test](../bench/workload.py).

Measure each arm in a fresh home from setup through drops, GC preview,
collection and a final disk scan. Cache payloads may remain. Compare wall
times only for complete matching pairs; command and wait times overlap.
The [guards](../bench/test_m3.py) cover shared jobs, invalidation, negative
net results and timeouts. Keep [benchmark evidence](../README.md#optional-m3-shared-builds)
private.

## TinyCC backend traces

The [opt-in driver](../bench/measure_tiny.py) takes the engine executable and
its expected digest explicitly. See [setup](../README.md#optional-tinycc-backend-traces)
and the [Firecracker bundle contract](https://github.com/timfewi/sanguis-engine/blob/dcb87b62c7b8fb5c00f8464e35c723311cfdb559/docs/firecracker.md).
Only `directory` and `firecracker` execute workloads. Direct KVM diagnostics
are experimental. New Firecracker preparations skip the absent keyboard
controller probe; restored snapshots keep their original boot arguments.
Check the executable before every CLI call. Require the clean declared Git
root, commit and archive digest, fixed fixture bytes and reference compiler.
Directory hashes only executable `tcc` in the private bundle and prepends
a temporary directory containing just its verified copy to `PATH`.
Firecracker hashes all six required files. Reject symlinks and recheck
inputs after cleanup. Use only a new private engine home. Only a valid,
successful capabilities response reporting
unavailability skips the case. Its reason can describe hardware or setup.
Failed requests and malformed replies stop as incomplete. Never switch
backends or replay a request after [interruption](../README.md#inspect-an-interrupted-trace).

Pass the same fixture as literal `sh -ec` argv. Fresh targets build during
independent imports. Prepared targets start from one base built for 41;
fork all branches before the first build wave. Check [CLI v1](../bench/engine.py)
envelopes, lineage, history, exit and exact host logs. Reject shared build
records, including hits, in place of a literal run. Guest workspace paths
are opaque. Check stopped snapshots, generation, inherited digests and
sequence. Require distinct build disks and rerun each product after all
writes, on the same branch or a checking fork of a fresh base. Match the
compiler hash and, in guests, hostname, ID and sequence. Inspect the prepared
parent and check 41 again on a late fork. Copy logs before dropping branches;
match GC previews to collection and require empty inventory and candidates.

`batch_first_correct_ns` and `batch_ns` start after preflight and any
parent build. They stop at the first and last checked target logs. Separate
probes and teardown count toward `elapsed_ns`, which excludes final report
writing. Concurrent clients must overlap. Prepared siblings also need at
least two overlapping engine-reported command intervals when running in
parallel. `copy_mode` describes the build operation; `fork_copy_mode` is
the separate fork, before a prepared build or after a fresh one.
VM intervals include serial exchange, mount, sync and unmount;
overlap does not prove simultaneous compiler execution.

The [process helper](../bench/baseline.py) uses Linux `wait4`. Sum CLI
user and system CPU, including waited children, separately from controller
CPU. Peak RSS is the largest individual command value. The controller's
own high-water mark uses `VmHWM`. Neither measures aggregate memory or guest
utilization. Allocated engine-home blocks after builds, after checks and
after cleanup exclude copied traces and may double-count shared extents.
`retained_bytes` is the post-GC checkpoint.

The [optional monitors](../bench/metrics.py) are read-only. Scope endpoints
require the same current `run-*.scope` leaf with no other processes or child
groups. They cannot detect unrelated activity between reads. Subtract
cumulative counters only; `memory.peak` includes startup and file cache.
The release driver keeps its original field set; TinyCC allows partial reads.
The disk observer starts after capabilities, stops and joins on every exit
from the workload and retains only aggregates. Count `st_blocks * 512`
once per device/inode per scan, using directory descriptors without following
symlinks. Count disappearing entries as races. Concurrent renames can mix
generations or hide files. `disk.max_bytes` includes the checkpoints and a
final post-recheck scan. Observer CPU is part of controller and scope CPU;
scan times overlap client work. Keep command replies and logs private;
do not capture the controller environment or machine inventory.
Each run is one observation. The [synthetic guards](../bench/test_tiny.py)
exercise these boundaries without starting a backend.
