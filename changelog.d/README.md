# Changelog fragments

A pull request that changes what DiAGRI does (anything a user, an operator or a device can notice) adds one file here instead of editing [`CHANGELOG.md`](../CHANGELOG.md). Pull requests that are open at the same time then never conflict over the changelog. Changes to the tests only, to CI or to the development team's tooling need no fragment.

## Name

`<branch-slug>.md`: the branch name with `/` replaced by `-`, in lower-case letters, digits, dots and hyphens. For the branch `fix/pump-hold-time` that is `fix-pump-hold-time.md`.

## Format

One or more of the groups `### Added`, `### Changed` and `### Fixed`, each at most once and in that order, each followed by one or more bullets:

```markdown
### Fixed

- A pump hold records how long it actually lasted.
```

- Write for the people who use DiAGRI: what they can now do, or what now works differently, in plain English. Not how the code does it.
- A bullet may go on over more lines indented by two spaces. Nothing else goes in the file.
- No link to the pull request: its number is not known yet. The deploy adds it.
- The repository is public: no addresses, host names, user names, absolute paths or ids from private records.

`tests/docs/test_changelog.py` checks the format of every fragment.

## At a deploy

The deploy writes a new section of `CHANGELOG.md` headed with the deploy date (`## YYYY-MM-DD`). It holds the bullets of **Unreleased** and the fragments that are part of the deployed commit, each under its group and with a link to its pull request. The same pull request removes those bullets from **Unreleased** and deletes the fragments it folded. Fragments merged after the deployed commit stay here for the next deploy.
