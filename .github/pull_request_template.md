## Summary

Brief description of the change.

## Changes

- ...

## Testing

- [ ] Full local gate passes:
      `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy hermesd scripts`,
      `uv run python -m compileall hermesd`,
      `uv run pytest tests/ -n auto -q -ra --tb=short -W error::ResourceWarning --cov=hermesd --cov-report=term-missing`,
      `uv run python scripts/pip_audit_gate.py`, workflow lint (`actionlint`, `zizmor`; see `AGENTS.md`),
      `uv lock --check`, `uv build`,
      `uv run python scripts/check_wheel_pins.py`, wheel/sdist smoke install,
      `uv run twine check dist/*`
- [ ] New tests added for new functionality
- [ ] Tested manually with `hermesd` against a live `~/.hermes/`
- [ ] Works in SSH/tmux at 80x24
- [ ] Updated `CHANGELOG.md` and docs for visible behavior, packaging, release, CI, or developer-tooling changes

## Screenshots

If this changes the TUI, include before/after screenshots.

For release PRs, follow the [release eligibility and manual review policy](https://github.com/mudrii/hermesd/blob/main/docs/ci-release-policy.md#release-eligibility-ci-04).
