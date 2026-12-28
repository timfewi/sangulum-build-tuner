# Sanguis Build Tuner

The [README](../README.md) describes the planned build experiments and
the boundary with the Sanguis Engine CLI. The current checkout contains
development tooling and [Blood guidance](../.agents/skills/blood/SKILL.md).
The vendored examples are not part of a tuner implementation.

## Source entrypoints

- [Agent instructions](../AGENTS.md): working rules.
- [Toolchain](../devenv.nix) declares development packages.
- [Doctor](../.project-doctor.py): setup and prerequisite checks.
- [Pre-commit](../.husky/pre-commit) runs the fast [checks](../.project-checks.json).
- [Formatter](../.project-format.py): excludes vendored Blood files from [Biome](../biome.json).
- [Recipes](../Justfile): `just verify` includes fast checks. Application recipes are placeholders.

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
