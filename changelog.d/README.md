# Changelog fragments

A change adds its changelog entries as one file here and does not edit `CHANGELOG.md`; the file is named `<number>-<slug>.md` after its issue or pull request number, or `<slug>.md` when it has neither, with a slug of lower-case words joined by `-`.
The file holds exactly the lines the change would have added under Unreleased, one entry per line, `- <Kind>: <text>`, where the Kind is Fixed, Added, Changed, Security, Upgrade, Tests, Docs, Manual, Build, or CI.
An operator step is its own `- Upgrade: ...` line in the same file, written after the entry it belongs to.
`make changelog` prints the Unreleased section as a release would assemble it, newest first (numbered files by number, highest first, then the rest by name), and `tests/unit/test_changelog_fragments.py` checks every fragment in CI.
The release pull request runs `make changelog-release VERSION=X.Y.Z`, which writes the fragments into `CHANGELOG.md` and deletes them (docs/specs/DEVELOPMENT.md, "Branch protection and releases").
