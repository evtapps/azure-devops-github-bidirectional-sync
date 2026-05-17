<!--
Thanks for contributing! Please read CONTRIBUTING.md first if you
haven't already. For non-trivial changes, please open a Discussion
before sending the PR.
-->

## Summary

<!-- One or two sentences on what this PR does and why. -->

## Type of change

- [ ] Bug fix (non-breaking)
- [ ] New feature (non-breaking)
- [ ] Breaking change
- [ ] Documentation only
- [ ] Refactor / tooling / housekeeping

## Test plan

<!-- How did you verify this? Include exact commands when possible.
     For UI / runtime changes, describe the manual verification too. -->

- [ ] `pytest tests/ -v` passes locally
- [ ] `ruff check .` and `ruff format --check .` clean
- [ ] `pre-commit run --all-files` clean

## Documentation updates

<!-- Which docs did you touch, and which did you intentionally leave? -->

- [ ] README.md (if user-visible behavior changed)
- [ ] docs/MAINTAINERS.md (if architecture / invariants changed)
- [ ] docs/0X-*.md matching the touched module (e.g. docs/04 for sync_engine)
- [ ] docs/10-flaws-and-risks.md (if a known limitation was added or resolved)
- [ ] CHANGELOG.md under `## [Unreleased]`

## Related issues / discussions

<!-- Use "Closes #123" / "Refs #123" so GitHub can link them. -->

## Checklist

- [ ] I have read [CONTRIBUTING.md](../CONTRIBUTING.md)
- [ ] My commits are signed off (DCO; `git commit -s`)
- [ ] My changes follow the project code style (`ruff`)
- [ ] I added or updated tests covering my change
- [ ] I updated documentation as listed above
