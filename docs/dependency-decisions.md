# Dependency decisions

Recorded compatibility and upgrade decisions for hermesd's dependency
baseline. Each entry states the decision, the evidence gathered on hermesd
itself, and the policy that produced it. Versions always come from
`uv.lock`; the exact-pins policy for published runtime requirements is
documented in [`ci-release-policy.md`](ci-release-policy.md).

## 2026-09: retained development-tool updates

**Decision: upgrade.** The three retained maintenance changes were applied to
the development lock together: pytest 9.0.3 → 9.1.1, Ruff 0.15.11 → 0.16.6,
and types-PyYAML 6.0.12.20260408 → 6.0.12.20260906. They remain development
dependencies and do not change hermesd's published runtime requirements.

The refreshed lock passes `uv lock --check`; the selected Ruff version passes
the repository lint and format gates, and the CI/package policy tests pass
with pytest 9.1.1 and the newer type stubs installed. Complete supported-Python,
artifact, and audit evidence is recorded in
[`../reports/cicd-implementation-review-2026-09-13.md`](../reports/cicd-implementation-review-2026-09-13.md).

**Policy applied:** minor/patch development tooling updates may be reviewed
together, but each selected version must pass hermesd's own gates. A matching
version in another project is supporting context, not acceptance evidence.

## 2026-09: Pydantic 2.12.5 → 2.13.4 (core 2.41.5 → 2.46.4)

**Decision: upgrade.** hermes-agent upgraded to pydantic 2.13.4/core 2.46.4
to fix a crash in its threaded OpenAI Responses path. That failure mode does
not exist in hermesd (no OpenAI Responses usage), so version matching alone
was not a justification — the upgrade was validated against hermesd's own
behavior first, per the dependency policy.

**Validation evidence (pydantic 2.13.4 + pydantic-core 2.46.4):**

| Gate | Python | Result |
|------|--------|--------|
| Full suite (`pytest tests/ -q -W error::ResourceWarning`) | 3.11 | 2487 passed, 1 skipped |
| Full suite | 3.12 | 2487 passed, 1 skipped |
| Full suite | 3.13 | 2487 passed, 1 skipped |
| Full suite | 3.14 | 2487 passed, 1 skipped |
| `mypy hermesd` (strict-family settings) | 3.11 | no issues in 44 files |

Model validation, collector threading, and JSON snapshot behavior are
exercised directly by `tests/test_main.py` (snapshot modes),
`tests/test_collector*.py` (per-source readers, last-good fallback),
`tests/test_app_input.py` (input/collect threading), and
`tests/test_contract.py` (state contract) — all green under the newer pair.

**Scope note:** this validates hermesd's usage surface (model construction,
serialization, threaded collection, snapshot rendering). hermes-agent's
crash was in code hermesd does not import; the upgrade here removes version
divergence and inherits the newer core's fixes, not a repair for a shared
defect.

**Policy applied:** upgrades land only after the complete supported Python
matrix and type gate pass on hermesd itself; alignment with hermes-agent is
a hint, never a substitute for evidence.

## 2026-11: security refresh of dev-toolchain transitives

**Decision: upgrade.** Refreshed four development-only packages in `uv.lock`
and raised the `msgpack` dev floor in `pyproject.toml` (`>=1.2.3`) to resolve
15 `pip-audit` findings (14 distinct advisory identifiers across `certifi`,
`filelock`, `msgpack`, and `urllib3`):

- `certifi`: `2026.2.25` → `2026.11.20` (fixes `PYSEC-2026-4320` / `GHSA-6q48-6c7w-9gw2`)
- `filelock`: `3.28.0` → `4.3.2` (fixes `CVE-2026-112907` et al.)
- `msgpack`: `1.2.1` → `1.2.4` (fixes `CVE-2026-114613`)
- `urllib3`: `2.7.0` → `2.8.0` (fixes `PYSEC-2026-4175`, `PYSEC-2026-4176`, `PYSEC-2026-4177`)

**Scope note:** none of the four packages appear in hermesd's published runtime
dependency closure (`pydantic==2.13.4`, `pyyaml==6.0.3`, `rich==14.3.3`), which
had zero advisories. `uv run python scripts/pip_audit_gate.py` now reports
`no known vulnerabilities`.

**Integration checkpoint on November 29, 2026 (UTC).** All four lockfile
updates reached protected `main` in `0181e7e` through PR #53. The PR dependency
review and all four exact-commit main-push dependency audits passed. GitHub
marked the `certifi`, `filelock`, and `msgpack` alerts fixed and reported zero
open Dependabot alerts. The earlier scheduled audit at `1183277` recorded the
15 findings before integration. [PR #53](https://github.com/mudrii/hermesd/pull/53) · [Main CI](https://github.com/mudrii/hermesd/actions/runs/46283740934) · [Dependabot alerts](https://github.com/mudrii/hermesd/security/dependabot) · [Earlier scheduled audit](https://github.com/mudrii/hermesd/actions/runs/45126319154)

## 2026-11: parallel tests and an exact build backend

**Decision: add `pytest-xdist` to the dev extras and pin the build backend.**

- `pytest-xdist>=3.8.0` (locked `3.8.0`, with its dependency `execnet`
  `2.1.2`) runs the suite in parallel locally and in CI. It is development
  only and does not enter the published runtime closure. Coverage stays
  correct because pytest-cov combines worker data before enforcing the 96%
  floor. Nix uses nixpkgs' `pytest-xdist` 3.8.0, whose setup hook appends
  `--numprocesses=$NIX_BUILD_CORES`.
- `uv build` previously resolved `hatchling>=1.32,<2` fresh at publish time.
  `[tool.uv] build-constraint-dependencies` now pins the exact set `uv build`
  resolved on November 30, 2026: `hatchling==1.33.0`, `packaging==26.4`,
  `pathspec==1.1.1`, `pluggy==1.7.0`, `tomlkit==0.15.3`, and
  `trove-classifiers==2026.9.21.13`. `uv lock --check` fails if the pins and
  `uv.lock` drift apart. Two builds produced the same wheel digest, and the
  sdist still builds with plain `pip wheel` and `python -m build`, which
  ignore `[tool.uv]`. Dependabot does not update these pins; the
  [release policy](ci-release-policy.md#dependency-policy-ci-06070813)
  describes the manual bump.

`scripts/pip_audit_gate.py` reported no known vulnerabilities with both
changes in the lock.

## 2026-11: grouped update after v2026.11.29 (Pydantic 2.14.4, PyYAML 6.0.4)

**Decision: upgrade after the v2026.11.29 release.** These updates were held
out of that release so its runtime closure stayed exactly as validated.
Dependabot's new `uv-minor-and-patch` group then proposed them as one PR,
which supersedes the individual pydantic 2.14.1 update:

- Runtime: `pydantic` 2.13.4 → 2.14.4 (`pydantic-core` 2.46.4 → 2.50.5) and
  `pyyaml` 6.0.3 → 6.0.4.
- Development: `pip` 26.2.1 → 26.3, `pytest` 9.1.1 → 9.2.0, and `ruff`
  0.16.6 → 0.17.6.

Validation on Python 3.11 against `main`: 4,323 passed, 1 opt-in skip, 96.88%
coverage. `ruff` 0.17.6, format, and strict `mypy` were clean, and
`scripts/pip_audit_gate.py` found no known vulnerabilities. `uv lock --check`
passed, and the built wheel's exact pins match `uv.lock` (`pydantic==2.14.4`,
`pyyaml==6.0.4`, `rich==14.3.3`). The full CI matrix (Python 3.11–3.14, macOS,
Docker, Nix, and the non-blocking 3.15 canary) validates it on the pull
request.

