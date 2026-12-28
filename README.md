# Sanguis Build Tuner

A personal agent for finding faster, reproducible build settings using
[Sanguis Engine](https://github.com/timfewi/sanguis-engine).

**Status:** Initial repository setup. The tuner is in design.

## First experiment

How much faster can the tuner's own [Blood](https://github.com/anomalyco/blood)
project rebuild after a one-file edit?

1. Measure the default build and test cycle.
2. Try compiler worker counts and cache strategies in private workspaces
   forked from the same prepared state.
3. Keep the edit, build profile, and correctness checks fixed. Compare
   incremental builds separately from clean builds.
4. Repeat the best candidate against the baseline. Recommend a command only
   when the measurements support a change.

The tuner will consume the engine's public CLI and JSON results. Experiment
selection, model integrations, and reporting belong here.

## Development

Enter `devenv shell` with [devenv](https://devenv.sh/), run `just hooks`
once per clone, and use `just doctor` to check the setup. The pre-commit
hook runs the fast checks; use `just check` when not committing. See the
[project guide](.tabula/ENTRY.md) for tooling and verification.

The development shell does not install the Blood compiler.

The [Blood skill](.agents/skills/blood/SKILL.md), examples, and references are
vendored from [anomalyco/blood at 2b99255](https://github.com/anomalyco/blood/tree/2b99255f1be4559374d97afedc34193628bab921/skills/blood)
under the [upstream MIT license](.agents/skills/BLOOD-LICENSE.txt).
