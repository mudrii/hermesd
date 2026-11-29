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

**Integration status on November 29, 2026.** The refreshed lock was verified
on `feat/upstream-sync-v0.23` at code checkpoint `17a61a6`. The feature audit
reported zero known vulnerabilities. The latest scheduled audit on `main` found 15 at
`1183277`. GitHub still displayed open alerts for `certifi`, `filelock`, and
`msgpack`. The exported lock audit also identified the three `urllib3`
advisories listed above. Bring all four updates to `main` through the
protected PR workflow and recheck the lockfile audit and alert status after
integration. [Branch comparison](https://github.com/mudrii/hermesd/compare/main...feat/upstream-sync-v0.23) · [Feature CI](https://github.com/mudrii/hermesd/actions/runs/46269013927) · [Scheduled main audit](https://github.com/mudrii/hermesd/actions/runs/45126319154)
