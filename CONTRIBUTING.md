# Contributing to hermesd

Thanks for your interest in contributing to hermesd!

CI/CD and release policy (branch protection, release eligibility, dependency
pinning, update cadence) is documented canonically in
[`docs/ci-release-policy.md`](docs/ci-release-policy.md); this guide links to
it rather than restating it.

## Getting Started

```bash
git clone https://github.com/mudrii/hermesd.git
cd hermesd
uv venv .venv --python 3.11
source .venv/bin/activate
uv sync --locked --all-extras --dev
uv run pytest tests/ -n auto -q -ra --tb=short -W error::ResourceWarning --cov=hermesd --cov-report=term-missing
```

## Development Workflow

This project uses **TDD/ATDD** — write the failing test first, then the smallest implementation that makes it pass, then refactor while green. See `.codex/skills/py-rig/SKILL.md` for the full discipline.

1. **Create a branch** from `main`
2. **Write the failing test first** — acceptance-level if user-visible, unit-level otherwise
3. **Implement the minimum change** that makes the test pass
4. **Refactor while green** — improve naming/cohesion without changing behavior
5. **Run the full suite** — `uv run pytest tests/ -n auto -q -ra --tb=short -W error::ResourceWarning --cov=hermesd --cov-report=term-missing`
6. **Run lint + type + audit + workflow lint + lock + build + package smoke**:

   ```bash
   uv run ruff check .
   uv run ruff format --check .
   uv run mypy hermesd scripts
   uv run python -m compileall hermesd
   uv run python scripts/pip_audit_gate.py
   uvx --from actionlint-py==1.7.12.25 --with shellcheck-py==0.11.0.1 actionlint
   uvx zizmor==1.33.1 --offline --config .github/zizmor.yml .
   uv lock --check
   uv build
   uv run python scripts/check_wheel_pins.py
   WHEEL_SMOKE=$(mktemp -d)
   python -m venv "$WHEEL_SMOKE"
   "$WHEEL_SMOKE/bin/python" -m pip install dist/hermesd-*.whl
   "$WHEEL_SMOKE/bin/hermesd" --version
   "$WHEEL_SMOKE/bin/python" -I -m hermesd --version
   "$WHEEL_SMOKE/bin/python" scripts/installed_smoke.py
   rm -rf "$WHEEL_SMOKE"
   SDIST_SMOKE=$(mktemp -d)
   python -m venv "$SDIST_SMOKE"
   "$SDIST_SMOKE/bin/python" -m pip install dist/hermesd-*.tar.gz
   "$SDIST_SMOKE/bin/hermesd" --version
   "$SDIST_SMOKE/bin/python" -I -m hermesd --version
   "$SDIST_SMOKE/bin/python" scripts/installed_smoke.py
   rm -rf "$SDIST_SMOKE"
   uv run twine check dist/*
   ```

7. **Test the TUI manually** — run `hermesd` and verify your changes look correct
   Consider both text and JSON snapshot paths when you change CLI/render surfaces (`--snapshot-format json`).
8. **Update `CHANGELOG.md`** for user-visible, packaging, release, CI, and developer-tooling changes
9. **Open a PR** with a clear description

## Release Checklist

1. Bump the package version in `pyproject.toml` and refresh `uv.lock`. Nix derives its version from `pyproject.toml`.
2. Move the release entries from `[Unreleased]` into the dated section in `CHANGELOG.md` and add matching notes under `docs/releases/`. Make sure the README and affected docs reflect the candidate. Registry install instructions should reflect published availability.
3. Review changed screenshots against the candidate and make sure the README's absolute image URLs resolve before publication. The README also supplies the PyPI description.
4. Run the local gates and merge the release PR after its required CI gate passes.
5. Verify the successful `main` push gate for the exact commit you plan to tag and complete [CI-24 human review](docs/ci-release-policy.md#manual-checks-ci-cannot-replace-ci-24). Record the commit, CI run, and review outcome with the release evidence.
6. Publish the GitHub Release using `vYYYY.M.D` for the verified commit. Monitor the PyPI publication workflow and confirm the published version with `hermesd --version` after a fresh install. See the [release policy](docs/ci-release-policy.md#release-eligibility-ci-04) for the workflow's eligibility and artifact checks.

## Code Guidelines

- **Python 3.11+** — see `.codex/rules/python-idioms.md` for version-safe modern syntax
- **`from __future__ import annotations`** at the top of every module
- **Type annotations** on all public functions; `mypy` enforces this in CI
- **Pydantic models** for data structures; `@dataclass(frozen=True, slots=True)` for value objects
- **Dependency injection** — pass collaborators through constructors / function arguments (see `py-rig` skill for the CLI-entry carve-out)
- **Read-only** — hermesd must never write to `~/.hermes/`
- **No hermes-agent imports** — hermesd reads files directly, zero dependency on hermes-agent code
- **Error resilience** — never crash on missing/corrupt data; show last known good state (cache-preservation pattern)
- **User-facing and release text stays documented** — update `README.md`, `CHANGELOG.md`, and affected tests when CLI help, snapshot output, panel labels, header/footer text, packaging, release, CI, or developer-tooling behavior changes
- **Package version source** — `hermesd.__version__` is derived from installed package metadata; bump `pyproject.toml` for releases rather than hardcoding version text in the UI

## Adding a New Panel

1. Create `hermesd/panels/your_panel.py` with a `render_your_panel(state, theme, detail=False)` function
2. Add your data to `hermesd/models.py` (Pydantic model)
3. Collect the data in the matching `hermesd/collect/*.py` reader, wired in via `hermesd/collector.py`
4. Register in `hermesd/panels/__init__.py`: add a `_render_your_panel(ctx: PanelRenderContext)` wrapper, add it to `_RENDERERS`, and add the label to `PANEL_NAMES`
5. Add tests in `tests/test_your_panel.py`
6. Update the overview layout specs in `hermesd/app.py` (`_WIDE_LAYOUT_SPEC`, `_COMPACT_LAYOUT_SPEC`, `_REDUCED_LAYOUT_SPEC`, `_TALL_NARROW_LAYOUT_SPEC`) if the new panel needs overview placement

## Adding Data to an Existing Panel

1. Add fields to the relevant model in `hermesd/models.py`
2. Populate them in the matching `hermesd/collect/*.py` reader, wired in via `hermesd/collector.py`
3. Render them in the panel's `_render_compact` and/or `_render_detail` functions
4. Add tests

## Testing

```bash
# Full suite
uv run pytest tests/ -n auto -q -ra --tb=short -W error::ResourceWarning --cov=hermesd --cov-report=term-missing

# Single file
uv run pytest tests/test_collector.py -v

# Watch for failures
uv run pytest tests/ -x --tb=short
```

Test categories:
- `test_models.py` — Pydantic model construction
- `test_db_extended.py` / `test_db_null_tolerance.py` / `test_db_recovery.py` / `test_sqlite_snapshot_cache.py` / `test_sqlite_util_wal_probe.py` — SQLite reader, WAL snapshotting, caching, recovery artifacts, and NULL coalescing (including a static guard against `.get(col, default)` on rows)
- `test_file_cache.py` — (mtime, size, inode, mode, ctime)-keyed JSON/YAML cache
- `test_collector.py` / `test_collector_orchestration.py` / `test_collect_memoization.py` — `Collector` construction, `collect()` orchestration, health/fallback, memoization, available tools
- `test_collector_<source>.py` — per-domain collector readers: `sessions`, `cron`, `cron_ledgers`, `kanban`, `skills`, `gateway`, `gateway_sync`, `operations`, `config`, `config_integrations`, `integrations`, `credential_cooldowns`, `curator_activity`, `usage_analytics`, `logs`, `migration`, `hosted_rooms`, `api_runs`, `common`, `excerpts`, plus `profiles` (profile-scoped collection) and `profile_health`
- `test_active_surface_liveness.py` / `test_session_capacity.py` / `test_system.py` — active-surface liveness, session capacity, and host/git/process probing
- `test_estop.py` / `test_disk_usage.py` / `test_log_health.py` / `test_pending_actions.py` / `test_process_identity.py` / `test_state_snapshots.py` / `test_ops_health_edges.py` — ESTOP sentinel, disk and retention, incremental log health, staged writes pending review, worker/helper process identity, state snapshot grouping and manifests, and their edge cases
- `test_desktop_plugins.py` / `test_plugin_*.py` (`activation`, `catalog_cache`, `manifest_formats`, `provenance`) — desktop and agent plugin inventory
- `test_paths.py` / `test_confinement_security.py` / `test_fifo_source_safety.py` / `test_redaction.py` — `HermesPaths` resolution, symlink/path confinement, FIFO safety, and secret redaction
- `test_theme.py` — skin loading and theme inheritance
- `test_formatting.py` — shared panel formatting helpers
- `test_main.py` — CLI argument parsing, snapshot modes, signal exit codes
- `test_app.py` / `test_app_extended.py` / `test_app_input.py` / `test_detail_render_cache.py` — TUI key handling, input thread, layout, detail viewport cache, lifecycle
- `test_panels.py` / `test_panels_extended.py` / `test_phase4_resilience.py` / `test_phase5_panels_tui.py` / `test_audit_remediation_bdd.py` — cross-panel rendering (compact + detail) and BDD/TDD audit remediation suites
- `test_<panel>_panel.py` — one file per panel (`gateway`, `sessions`, `tokens`, `tools`, `config`, `cron`, `skills`, `logs`, `profiles`, `memory`, `kanban`, `operations`, `curator`), plus `test_gateway_panel_sync.py` for the gateway degraded, migration, memory, dead-target and restart-backlog views
- `test_markup_safety.py` / `test_unicode_rendering.py` — Rich markup escaping, secret-redaction safety and CJK/wide-character rendering across every panel
- `test_*_resilience.py` (`collector`, `db`, `gateway`, `curator`, `domain_collector`) — every test injects an error and asserts the next read returns last-good data
- `test_package_metadata.py` / `test_ci_scripts.py` / `test_ci_audit_followups.py` / `test_release_eligibility.py` — packaging, workflow, CI helper scripts, release eligibility, long-description, and wheel-smoke contracts
- `test_import_hygiene.py` / `test_readonly_invariant.py` — standalone-package and read-only safety contracts (including live open-WAL writers and profiled homes)
- `test_tui_integration.py` — real-pty end-to-end TUI test
- `test_contract.py` — fixture-backed contract checks (default suite) plus a live `~/.hermes` check that runs only with `HERMESD_CONTRACT_TEST=1`.

## Reporting Issues

Please include:
- Terminal emulator and size (`echo $TERM`, `tput cols`, `tput lines`)
- Whether you're using SSH/tmux/screen
- Hermes Agent version (`hermes version`)
- hermesd version (`hermesd --version`)
- The error traceback if applicable
- A short log excerpt or `--snapshot` / `--snapshot-format json` output when it helps reproduce the display state

## License

By contributing, you agree that your contributions will be licensed under the MIT License.
