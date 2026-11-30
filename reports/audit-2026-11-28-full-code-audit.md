# Full Code Audit Report — `hermesd` (2026-11-28)

- **Repository:** `/Users/mudrii/src/hermes/hermesd`
- **Audited Commit:** `1183277` (`main`, packaged version `2026.9.26`, Python `>=3.11`)
- **Release Branch:** `release/2026.11.28`
- **Audit Scope:** Complete line-by-line review of all 46 production Python modules (`hermesd/`), all 4 CI/release scripts (`scripts/`), GitHub Actions workflows & Dependabot (`.github/`), packaging/container/Nix files (`pyproject.toml`, `uv.lock`, `Dockerfile`, `.dockerignore`, `flake.nix`), project rules & documentation (`.codex/rules/`, `AGENTS.md`, `CONTRIBUTING.md`, `SECURITY.md`, `README.md`, `docs/`), and test suite invariant coverage (`tests/`).
- **Methodology:** Automated static/runtime baseline + 5 parallel subsystem line-by-line reviews + independent empirical verification of every Critical/High finding and subtle edge case against the live Python 3.11 environment (zero false positives).

---

## 1. Automated Baseline Results

| Gate | Command | Result | Notes |
| --- | --- | --- | --- |
| Full test suite | `uv run pytest tests/ -q -ra --tb=short -W error::ResourceWarning --cov=hermesd --cov-report=term-missing` | **PASS** | `3563 passed, 1 skipped` (live `~/.hermes` contract test), **98.80%** statement+branch coverage (gate: 96%) |
| Lint | `uv run ruff check .` | **PASS** | All checks passed |
| Format | `uv run ruff format --check .` | **PASS** | 161 files formatted |
| Type check | `uv run mypy hermesd scripts` | **PASS** | 0 issues across 50 source files |
| Bytecode compile | `uv run python -m compileall -q hermesd` | **PASS** | Clean |
| Lockfile freshness | `uv lock --check` | **PASS** | 68 packages resolved |
| Dependency audit | `uv run python scripts/pip_audit_gate.py` | **FAIL (exit 1)** | **15 reported findings across 4 dev-only packages** (`certifi`, `filelock`, `msgpack`, `urllib3`); **0 runtime CVEs** — see `AUD-013` |

---

## 2. Executive Summary

`hermesd` is a well-tested, carefully engineered read-only TUI with strong foundational discipline (98.8% branch coverage, strict mypy, SHA-pinned GitHub Actions, explicit `source-ownership.md` test enforcement, and full retention of all Sept 2026 audit remediations).

However, this full audit identified **1 Critical**, **14 High**, **23 Medium**, **17 Low**, and **5 Info** verified issues across security, resilience, data correctness, UI rendering, CI/CD, and packaging:

| Severity | Count | Headline Issues |
| --- | ---: | --- |
| **Critical** | 1 | Verified $O(N^2)$ ReDoS in `_SECRET_TEXT_VALUE_RE` on uncapped untrusted inputs (`AUD-001`) |
| **High** | 14 | Split-field Rich markup crash + OSC 8 hyperlink injection (`AUD-002`); 10 verified secret-redaction bypasses (`AUD-003`) & unredacted SQLite/JSON free-text/command leaks (`AUD-004`); symlink confinement & cross-profile escapes (`AUD-005`) + path traversal (`AUD-006`); permanent blocking FIFO hangs on SQLite/header opens (`AUD-007`); pre-sanitization slicing leaking OSC 52 payloads (`AUD-008`); uncaught `OverflowError` on huge JSON ints across 9 sources (`AUD-009`); permanent `_signature_cached` poisoning on transient `PermissionError` (`AUD-010`); `--snapshot-file` symlink overwrite bypassing Linux `fs.protected_symlinks=1` (`AUD-011`); wrapped log lines permanently clipped/unreachable in Logs detail (`AUD-012`); 4 dev packages blocking `pip-audit` (`AUD-013`); `ci.yml` `cancel-in-progress: true` breaking `main` push release eligibility (`AUD-014`); `nixpkgs-26.05-darwin` EOL at end of 2026 (`AUD-015`) |
| **Medium** | 23 | SQL injection in `_read_schema_version` (`AUD-016`); unbounded JSON decode & uncached 1.6 MiB/tick regex redaction (`AUD-017`); uncaught `RecursionError`/`ValueError`/SQLite typing crashes (`AUD-018`); `NaN`/`±inf` panel crashes & collector corruption (`AUD-019`); JSON `bool` coerced to PID `1` / disabling breaker (`AUD-020`); disarmed loop-tick TCP probing (`AUD-021`); cache-preservation & silent-staleness gaps (`AUD-022`); ANSI/control-char gaps (`AUD-023`); TUI CSI input wedge, sticky errors, signal/encoding bugs (`AUD-024`); SQLite WAL/connection races (`AUD-025`); SQL `NULL`/`MIN(0)`/capped-count bugs (`AUD-026`); log-health scanner bugs (`AUD-027`); collector scan/resilience defects (`AUD-028`); collector & 2 Hz panel perf bottlenecks (`AUD-029`); `ps` locale & Docker `git safe.directory` bugs (`AUD-030`); decimal vs binary byte-unit mismatch (`AUD-031`); Tokens vs Sessions cost discrepancies (`AUD-032`); compact/detail UI mismatches (`AUD-033`); release workflow, CI script, Docker/Nix, policy, and test-invariant blind spots (`AUD-034`–`AUD-038`) |
| **Low** | 17 | Secondary unredacted/uncapped strings, Python 3.14 `Path.exists()` regressions, timestamp/window edge cases, unbounded directory scans, `source-ownership.md` drift, minor UI/doc polish, architectural debt (`AUD-039`–`AUD-055`) |
| **Info** | 5 | Dead code, mypy no-op, Python 3.11 clean check, Sept 2026 audit status, explicitly refuted false alarms (`AUD-056`–`AUD-060`) |

### Verified Clean Invariants
- **Read-only invariant on `~/.hermes/`:** No code path in `hermesd/` writes to `~/.hermes/` or imports `hermes-agent`.
- **Python 3.11+ compatibility:** All production modules parse cleanly with `feature_version=(3, 11)` and use no unconditional 3.12+ syntax or stdlib features.
- **GitHub Actions hygiene:** Every third-party `uses:` across all workflows is 40-hex commit-SHA pinned, permissions are minimally scoped, and untrusted `${{ github.* }}` values are passed via `env:` rather than interpolated into `run:` shell commands.
- **Cache immutability:** No collector mutates dicts/lists owned by `LastGoodFileCache` or `HermesDB`.
- **No bare `except:`** anywhere in the codebase.

---

## 3. Critical Findings

### AUD-001 — [Critical] Quadratic $O(N^2)$ ReDoS in `_SECRET_TEXT_VALUE_RE` on uncapped inputs
- **Category:** Security / Availability (DoS)
- **Locations:**
  - `hermesd/collect/redaction.py:293-296` (`_SECRET_TEXT_VALUE_RE`), `:315` (`_redact_text_fields`), `:389` (`_redact_secret_text_uncached`), `:411` (`_safe_exception_text`)
  - Uncapped callers: `hermesd/collector.py:2456, 2461, 2465, 2470, 2476` (`_collect_sessions`), `:3213, 3217` (`_collect_cron`), `hermesd/collect/gateway.py:400` (`PlatformStatus.error_message`), `hermesd/collect/operations.py:665` (`_process_receipt_from_file`)
- **Root Cause:** Branch 3 of `_SECRET_TEXT_VALUE_RE` is `(?:\[REDACTED\]|(?!\s+(?i:[a-z][a-z0-9+.-]{0,31})://)[^,}\]\r\n])+`. On a bare value containing a long run of spaces followed by a non-URL character (`token=a` + `" " * N` + `"x"`), at every space index `i` the negative lookahead `\s+` scans all remaining `N - i` spaces before failing on `x`, then consumes one space and repeats — pure $O(N^2)$ backtracking.
- **Empirical Verification:** Measured on local Python 3.11:
  - `N = 1,000`: `4.1 ms`
  - `N = 2,000`: `14.7 ms` (3.6×)
  - `N = 4,000`: `58.1 ms` (4.0×)
  - `N = 8,000`: `244.0 ms` (4.2×)
  - Extrapolates to ~15–20 s at 64 KiB and >5 minutes at 256 KiB; `cron/jobs.json` allows up to 8 MiB via `LastGoodFileCache`, and SQLite text columns are unbounded. `_safe_exception_text` also calls `_redact_secret_text(str(exc))` *before* slicing `[:200]`.
- **Remediation:** Eliminate the per-character `\s+` negative lookahead (e.g., match non-whitespace tokens separately from whitespace runs `[^\s,}\]\r\n]+|\s+(?!(?i:[a-z][a-z0-9+.-]{0,31})://)` so each whitespace run is tested once in $O(1)$, or pre-scan URL boundaries once in linear time) AND bound input scan length before redacting untrusted columns and exception strings.

---

## 4. High-Severity Findings

### AUD-002 — [High] Split-field Rich markup injection causes TUI crash (`MarkupError`) and active OSC 8 terminal hyperlink injection
- **Category:** Security / Stability (Panels)
- **Locations (8 sites):**
  1. `hermesd/panels/gateway.py:175-185` (`_platforms_table`: `error_code` / `error_message`)
  2. `hermesd/panels/operations.py:674-682` (`_pending_actions_label`: directory names under `pending/`)
  3. `hermesd/panels/operations.py:685-692` (`_blocked_scripts_label`: filenames under `cache/blocked-scripts/`)
  4. `hermesd/panels/operations.py:741-753` (`_retired_wal_label`: `captured_at`, `trigger`, `main_mode`)
  5. `hermesd/panels/operations.py:1055-1060` (`_journal_modes_label`: board dir names & error strings)
  6. `hermesd/panels/operations.py:1109-1121` (`_snapshot_manifest_label`: `failed_dbs`, `oversized_skipped`)
  7. `hermesd/panels/kanban.py:252-258` (`_boards_table`: SQLite `tasks.block_kind` keys)
  8. `hermesd/panels/operations.py:446-452` (`_hosted_event_kind_label`: defense-in-depth on `event_kind_counts`)
- **Root Cause:** `rich.markup.escape()` only escapes balanced `[tag]` pairs; an unmatched `[` (`a[/bold` or `a[link=https://evil.test/?x=`) or unmatched `]` (`bad]` or `bold]CLICK`) passes through unchanged. Each of these 8 sites escapes individual strings and then joins them into a single markup-parsed string passed to `Table.add_row(...)`, recombining the halves into live Rich markup. Existing `tests/test_markup_safety.py` tests a single balanced `INJECT` token per field and misses split-bracket injection completely.
- **Empirical Verification:**
  - `PlatformStatus(error_code="ERR[/bold", error_message="bad]")` raised `rich.errors.MarkupError: closing tag '[/bold / bad]' at position 3 doesn't match any open tag` (exiting the TUI with code 1 via `app.py:324-330`).
  - `blocked_script_names=["a[link=https://evil.test/?x=", "bold]CLICK"]` and `block_kind_counts={"a[link=https://evil.test/?x=": 1, "bold]CLICK": 2}` emitted live OSC 8 terminal hyperlinks: `\x1b]8;id=...;https://evil.test/?x=,\x1b\\\x1b[1;...mCLICK\x1b[0m\x1b]8;;\x1b\\`.
- **Remediation:** Build cells with `rich.text.Text` + `sanitize_terminal_text()` (disabling markup parsing on untrusted data) or join raw segments *before* calling `escape_terminal_text()` once for the entire string. Extend `test_markup_safety.py` with split `[` / `]` payloads across adjacent items.

### AUD-003 — [High] Concrete secret-redaction bypasses across `redaction.py`, `sessions.py`, `logs.py`, `cron.py`, `gateway.py`, and `collector.py`
- **Category:** Security / Data Protection
- **Verified Locations & Reproductions:**
  1. **`[REDACTED]` short-circuit after bare-credential pass** (`hermesd/collect/redaction.py:306-307, 389`): `_redact_bare_credentials` runs before `_redact_text_fields`, which skips any field value starting with `[REDACTED]`. Verified: `_redact_secret_text("auth=sk-abcdef123456:my_real_secret_key")` → `"auth=[REDACTED]:my_real_secret_key"`.
  2. **URL fragment, nested query URL, malformed-URL path, and comma-in-userinfo leaks** (`hermesd/collect/redaction.py:139-199, 384`):
     - `_redact_secret_url` ignores `parts.fragment`: `https://app.example/cb?foo=1#access_token=mysecretvalue` passes verbatim.
     - Nested URL inside non-secret query value: `fetching https://proxy.local/?target=https://admin:hunter2@internal/api` leaks `hunter2` verbatim.
     - `_redact_malformed_url` omits `_redact_secret_url_path`: `https://[::1/bot123456:SECRET_TOKEN/getMe` leaks `SECRET_TOKEN`.
     - URL regex `://[^,\s]+` stops at commas: `err https://user:pass,with,comma@host/api` leaks `pass,with,comma`.
  3. **`_redact_secret_args` / `_redact_command_string` bypasses** (`hermesd/collect/redaction.py:202-235, 418-425`; used by MCP server args at `collector.py:5013, 5021`): Never runs `_redact_secret_text` / `_redact_bare_credentials` on regular args, shell `-c` bodies, attached short flags, or `-u user:pass`. Verified leaks:
     - `bash -c "FOO=1; OPENAI_API_KEY=sk-1234567890abcdef python app.py"` → leaks `sk-1234567890abcdef`
     - `bash -c "echo hi; curl -H 'Authorization: Bearer mysecret12345' https://user:pass@api.example.com"` → leaks both Bearer token and URL credentials
     - `curl -H"Authorization: Bearer mysecret12345" ...` / `mysql -pSuperSecret123` / `curl -u admin:hunter2 ...` / `npx -y srv ghp_1234567890abcdef123456` → all leak verbatim.
  4. **`_route_free_text` skips URL and `Bearer` passes** (`hermesd/collect/sessions.py:750-757`): Verified: `"Bearer my_opaque_secret_token_12345"` and `"https://admin:SuperSecret@db.internal/app"` pass verbatim into `GatewayRouteState.{display_name,resume_reason,auto_reset_reason}`.
  5. **`_error_signature` collapses numbers/hex BEFORE redaction** (`hermesd/collect/logs.py:107-110`): `_SIGNATURE_NUMBER.sub("N", ...)` destroys Discord webhook IDs and shrinks `sk-`/`xoxb-` tokens below the 12-char threshold. Verified: `POST https://discord.com/api/webhooks/123456789012345678/AbCdEfGhIjKlMnOpQrStUvWxYz` → `.../webhooks/N/AbCdEfGhIjKlMnOpQrStUvWxYz`, and `sk-12345678-Secret1` → `sk-N-Secret1`.
  6. **Unredacted MCP server names from stderr** (`hermesd/collect/logs.py:297-305`): `_parse_mcp_stderr` records up to 200 raw chars of `match.group(2)` directly into `LogStreamHealth.top[].signature` with no redaction.
  7. **Pre-truncation before redaction** (`hermesd/collector.py:5428-5445` `_tail_log_stream`, `hermesd/collect/cron.py:156-176` `_latest_cron_output_excerpt`, `hermesd/collect/gateway.py:1138-1173` `_read_exit_diag`): Slicing to 80/120/line-cap *before* redaction cuts off `@host` in credentialed URLs or shrinks bare tokens below 12 chars, leaking raw credential prefixes/passwords.
  8. **Missing common Hermes/LLM/cloud bare token prefixes** (`hermesd/collect/redaction.py:340-348`): Misses Slack Socket Mode `xapp-`, Google/Gemini `AIza`, AWS `AKIA`/`ASIA`, Groq `gsk_`, HuggingFace `hf_`, GitLab `glpat-`, and bare Telegram tokens `\d+:AA...`.
- **Remediation:** Run `_redact_text_fields` before `_redact_bare_credentials` (or don't skip values that have trailing content after `[REDACTED]`), redact URL fragments/query values/malformed paths, route every non-secret arg in `_redact_secret_args` through `_redact_secret_text` (and add `-u`/`--user` + attached flag handling), call `_redact_secret_text` inside `_route_free_text` and `_parse_mcp_stderr`, redact before collapsing numbers in `_error_signature`, and always redact before length-capping.

### AUD-004 — [High] Unredacted and unbounded secret-bearing free text flows into `DashboardState` and `--snapshot-format json`
- **Category:** Security / Data Protection
- **Locations:**
  - `hermesd/collect/sessions.py:420` (`_background_process_from_ledger`: `spawn-ledger.json` `argv` — verified leaking `['python', '--api-key', 'sk-1234567890abcdef']`) & `hermesd/collector.py:2803` (`processes.json` `command`)
  - `hermesd/collect/operations.py:88-110` (`_read_verification_events`: `command`, `canonical_command`, `output_summary` — uncapped, unredacted)
  - `hermesd/collect/kanban.py:266-321` (`_kanban_task_from_row`, `_kanban_run_from_row`: `last_failure_error`, `error`, `summary`, `title` — uncapped, unredacted)
  - `hermesd/collect/operations.py:959-972` (`_goal_summary_from_row`: `goal`, `waiting_reason`) & `:589` (`_live_task_from_entry`: `exit_reason`)
  - `hermesd/collector.py:4287-4288` (`_collect_curator`: `llm_summary`, `llm_error` from `run.json` — uncapped up to 8 MiB, unredacted)
  - `hermesd/collector.py:2001` (`GatewayState.exit_reason`), `:2711-2712` (`TerminalBreadcrumb.{session_id,cwd}`), `:5055, 5063` / `system.py:310` (`CheckpointInfo.{workdir,last_reason}`)
- **Impact:** Shell commands, git commit subjects, LLM API exceptions, worker errors, and tool outputs routinely embed API keys, `Bearer` headers, or credentialed URLs; all of these serialize verbatim into `--snapshot-format json` and render in panels.
- **Remediation:** Apply `_redact_command_string` / `_redact_secret_args` to process/verification commands and `_excerpt` (with control-char stripping) or bounded `_redact_secret_text` to all free-text/error/reason/summary fields at the collector boundary.

### AUD-005 — [High] Symlink confinement bypasses and cross-profile symlink escapes
- **Category:** Security / Read-Only Confinement
- **Locations:**
  1. **Unconfined `skills/` and `plugins/` and `sessions/` base directories:**
     - `hermesd/collector.py:4415-4424, 5079-5089` & `hermesd/collect/skills.py:191-239, 292-306`: Never checks `_safe_child_path(skills_dir, profile_home)` and confines reads against `skills_dir` itself — a symlinked `skills/` escapes `~/.hermes` and reads arbitrary `SKILL.md` files.
     - `hermesd/collector.py:4561-4563, 4815-4885` (`_collect_plugins`): Never checks `_safe_child_path(plugins_dir, root_home)` (unlike `_collect_hooks` directly above at `:4522`), allowing symlinked `plugins/` to read external `plugin.{yaml,yml,json}` files.
     - `hermesd/collector.py:2925-2938` (`_session_file_tool_names`): Never checks `_safe_child_path(sessions_root, profile_home)`, allowing symlinked `sessions/` to escape.
  2. **Cross-profile confinement mismatch (`root_home` instead of `profile_home`):**
     - `hermesd/paths.py:48-52, 88-93` (`HermesPaths`): Checks `profiles_path.is_symlink()`, never `profile_path.is_symlink()` or `profile_home != profiles_home`. Verified: `profiles/coding -> profiles/prod` and `profiles/dot -> profiles/` both pass `__post_init__` and `_validate_profile_home`.
     - `hermesd/collector.py:906` (`HermesDB(..., allowed_root=self._paths.root_home)` instead of `profile_home`) plus 12 profile-scoped readers (`:2228-2231`, `:2242-2246`, `:2256-2260`, `:2271-2277`, `:2527`, `:4303-4315`, `:4489-4515`, `:4605-4611`, `:4639-4643`, `:4672-4674`, `:4688-4690`, `:4712-4714`) confine against `root_home` instead of `profile_home`, letting symlinked profile subdirectories silently read sibling profiles.
  3. **In-home symlink to `.env`/`auth.json` in log tailing:** `hermesd/collector.py:5412` (`_tail_log_stream`) checks `_path_resolves_under(path, home)` but NOT `path.is_symlink()`, so `logs/agent.log -> ../.env` is tailed into `LogState`.
  4. **Unix socket symlink escape:** `hermesd/collect/gateway.py:612-624` (`_default_loop_tick_probe`) checks `node.is_socket()` (follows symlinks) with no `_safe_child_path(node, home)` or `lstat` check, connecting to arbitrary host Unix sockets (e.g., `/var/run/docker.sock`) if `state/gateway.loop-tick.<pid>.sock` is symlinked.
  5. **Root-scoped JSON/YAML readers without confinement & `_open_regular_file` TOCTOU:** `hermesd/collect/common.py:86` omits `os.O_NOFOLLOW` (leaving a race between `is_symlink()` and `open()`), and ~14 root readers in `collector.py` (`config.yaml`, `auth.json`, `spawn-ledger.json`, `processes.json`, `cron/jobs.json`, `skills/.curator_state`, `skills/.usage.json`, etc.) skip symlink checks entirely.
- **Remediation:** Reject `profile_path.is_symlink()` and `profile_home == profiles_home` in `HermesPaths`; pass `profile_home` as confinement root for every `PROFILE`-scoped source and `HermesDB`; enforce `_safe_child_path` on `skills/`, `plugins/`, `sessions/`, log streams, and loop-tick sockets; add `follow_symlinks: bool = False` using `O_NOFOLLOW` to `_open_regular_file` (keeping `follow_symlinks=True` only where dotfiles symlinks like `config.yaml` are explicitly intended).

### AUD-006 — [High] Path traversal & pre-confinement `stat()` in `_kanban_board_present` and cron output readers
- **Category:** Security / Confinement
- **Locations:**
  - `hermesd/collect/kanban.py:324-334` (`_kanban_board_present`)
  - `hermesd/collect/cron.py:114-138` (`_latest_cron_output_file`), `:179-214` (`_tail_latest_cron_output`)
- **Root Cause:**
  1. `_kanban_board_present` passes untrusted `board_slug` from `projects.db` straight into `paths.shared_path("kanban", "boards", board_slug, "kanban.db")` without single-segment validation and evaluates `path.exists()` **before** `not path.is_symlink()` and `_path_resolves_under(..., paths.root_home)`. An absolute path or `../../../../etc/shadow` calls `stat()` outside `~/.hermes` before confinement runs; `board_slug="../.."` resolves to `<root_home>/kanban.db` and passes the `root_home` check, falsely returning `True`.
  2. `_latest_cron_output_file` and `_tail_latest_cron_output` never check `output_root.is_symlink()` or `job_output_dir.is_symlink()`, and `_latest_cron_output_file` does not validate `job_id` as a single path segment. If `cron/output` is symlinked to `~/.hermes`, `job_id="."` resolves to `~/.hermes` (which passes `_path_resolves_under` because `resolved_path == resolved_root`) and reads arbitrary root files (e.g., `.env` or `auth.json`) into `latest_output_excerpt`.
- **Remediation:** Validate `board_slug` and `job_id` with `PurePath(s).name == s and s not in {"", ".", ".."}`; check `_safe_child_path` against `kanban/boards` / `cron/output` *before* calling `exists()` / `is_file()`; reject symlinked `cron/output` and `job_output_dir`.

### AUD-007 — [High] Permanent blocking FIFO hangs on SQLite database opens and `_read_journal_mode`
- **Category:** Availability / Resilience (violates FIFO-safety invariant)
- **Locations:**
  - `hermesd/db.py:114-118, 173-193` (`HermesDB._connect` / `_open_target`)
  - `hermesd/collect/sqlite_util.py:44-89` (`_connect_resolved_sqlite`, `_connect_readonly_sqlite`)
  - `hermesd/collect/operations.py:1249-1271` (`_read_journal_mode`, line 1260 `with path.open("rb")`)
  - Unguarded SQLite callers: `hermesd/collector.py:3770, 3797, 3869, 4088, 4126, 4689`
- **Root Cause:** `_exists_strict(path)` returns `True` for FIFOs (`stat()` succeeds), and neither `HermesDB._open_target()` nor `_connect_readonly_sqlite()` checks `S_ISREG` before passing `db_path` to `sqlite3.connect("file:...?mode=ro&immutable=1")`. Similarly, `_read_journal_mode` uses blocking `path.open("rb")` instead of `_open_regular_file(path)`. *(Note: On a FIFO `-wal` sidecar, `shutil.copy2` raises `shutil.SpecialFileError` rather than hanging, though a TOCTOU swap between `shutil.copyfile`'s `stat` and `open` can still block — copying via `_open_regular_file` closes that race too.)*
- **Empirical Verification:** Confirmed in bounded 2s subprocesses:
  - `HermesDB(fifo_state_db)` → **`TimeoutExpired` (hung forever)**
  - `_connect_readonly_sqlite(fifo_db)` → **`TimeoutExpired` (hung forever)**
  - `_read_journal_mode(fifo_db)` → **`TimeoutExpired` (hung forever)**
- **Remediation:** Validate `S_ISREG(os.lstat(path).st_mode)` before `sqlite3.connect` (or open via `_open_regular_file` for `_read_journal_mode` and for copying in `snapshot_wal_database`), and add SQLite DB FIFO cases to `tests/test_fifo_source_safety.py`.

### AUD-008 — [High] Slicing/truncating untrusted strings BEFORE `sanitize_terminal_text()` leaks escape payloads
- **Category:** Security / Terminal Injection (Panels)
- **Locations (19+ sites):**
  - `hermesd/panels/sessions.py:174-175, 308, 313, 575-583, 683, 686, 742-744, 823, 981, 1011, 1014, 1053, 1102, 1140`
  - `hermesd/panels/operations.py:923, 928-931, 1214, 1224-1228`
  - `hermesd/panels/cron.py:210, 422, 450, 486, 508, 918`
  - `hermesd/panels/kanban.py:304, 401`
  - `hermesd/panels/tokens.py:261-265, 351`
  - `hermesd/panels/curator_panel.py:149-152`
  - `hermesd/panels/gateway.py:603`
- **Root Cause:** Left-slicing (`[-14:]`, `[-8:]`, `[-120:]`) before `sanitize_terminal_text()` / `escape_terminal_text()` severs leading `\x1b]` / `\x1b[` introducers so `_ANSI_STRIP_PATTERN` fails to match and leaks raw OSC/CSI payloads into rendered output. Right-slicing (`[:N]`) counts invisible ANSI bytes against visible display width and can sever terminators, causing `_ANSI_STRIP_PATTERN` branch 2 to erase the rest of the string.
- **Empirical Verification:** `SessionLease(key="key0X\x1b]52;c;QUFB\x07\x1b[2J\rY")` rendered through `render_panel(2, ..., detail=True)` leaked raw OSC 52 payload `";c;QUFB"` directly into the table cell.
- **Remediation:** Always call `sanitize_terminal_text()` *before* slicing/truncating (e.g., introduce `truncate_terminal_text` / `tail_terminal_text` helpers in `panels/formatting.py`).

### AUD-009 — [High] Uncaught `OverflowError` on arbitrary-precision JSON/YAML integers crashes 9 sources
- **Category:** Resilience / Crash
- **Locations (11 sites):**
  - `hermesd/collect/common.py:331` (`_coerce_bool`: `math.isfinite(10**400)` converts `int` to C `double`)
  - `hermesd/collect/system.py:399, 407` (`_fingerprint_start_epoch`: `value / 100.0`, `value / tick`)
  - `hermesd/collect/config.py:697` (`_absolute_timestamp`), `:774` (`_active_model_cooldowns`)
  - `hermesd/collect/curator.py:56` (`_duration_or_none`), `:230` (`_days_remaining`)
  - `hermesd/collect/integrations.py:32` (`_finite_number`)
  - `hermesd/collect/gateway.py:1370` (`_dead_target_marked_at`), `:1440` (`_restart_loop_boots`), `:1500` (`_restart_notice_fields`), `:1549` (`_serve_obligation_row`)
- **Empirical Verification:** Passing `10**400` (valid JSON/YAML) raised `OverflowError: int too large to convert to float` across `_coerce_bool`, `_fingerprint_start_epoch`, `_absolute_timestamp`, `_duration_or_none`, `_finite_number`, and `_dead_target_marked_at`, failing the entire owning source (`skills`, `curator`, `pairing`, `rate_limits`, `dead_targets`, `restart_loop`, `restart_pending`, `serve_restart_pending`, `kanban_worker_identity`, plus any caller of `_coerce_bool`).
- **Remediation:** Handle `isinstance(value, int)` directly in `_coerce_bool` (`return value != 0` before `float`), and route every untrusted float conversion through a single shared finite-float helper that catches `OverflowError` (like `common.py:341-346`).

### AUD-010 — [High] Permanent `_signature_cached` cache poisoning on transient `PermissionError`/`OSError`
- **Category:** Resilience / Cache Preservation
- **Locations:**
  - `hermesd/collect/operations.py:1249-1263` (`_read_journal_mode`, wrapped by `collector.py:4018-4020`)
  - `hermesd/collect/operations.py:1144-1154` (`_pending_record_created_at`, wrapped by `collector.py:3999-4003`)
  - `hermesd/collector.py:4311-4319` (`_with_curator_activity`: uses lenient `self._text_reader` inside `_signature_cached`)
- **Root Cause:** Each reader catches `OSError` and returns a normal fallback value (`("", exc.strerror)` / `None` / `""`), which `_signature_cached` (`collector.py:1832-1848`) memoizes under `(str(path), st_mtime_ns, st_size)`. Because `chmod` does not alter `st_mtime_ns` or `st_size`, restoring permissions never invalidates the cached error/empty value — permanently sticking `"Permission denied"` / `unreadable_count` / `0` until the file is rewritten or `hermesd` restarts.
- **Remediation:** Do not cache failed reads (raise `OSError` inside `_signature_cached` using `_read_text_capped_strict`, or skip storing error results in `_derived_file_cache`), matching the contract already established in `common.py:113-124`.

### AUD-011 — [High] `--snapshot-file` follows symlinks outside `~/.hermes`, bypassing Linux `fs.protected_symlinks=1`
- **Category:** Security (Local File Overwrite)
- **Locations:** `hermesd/__main__.py:241-248` (`main`), `README.md:360, 423`
- **Root Cause:** Line 242 sets `output_path = args.snapshot_file.expanduser().resolve(strict=False)` before passing `output_path` to `_write_snapshot_file(output_path, snapshot_text)`. Although this blocks symlinks targeting `~/.hermes`, it resolves symlinks targeting paths *outside* `~/.hermes` via `readlink()` and performs `os.replace(temp_path, resolved_target)` in the target's directory.
- **Impact:** `README.md:423` recommends `*/5 * * * * hermesd --snapshot-format json --snapshot-file /tmp/hermesd-state.json`. On a multi-user host, another local user can plant `/tmp/hermesd-state.json -> /home/victim/<file>`; because `Path.resolve()` follows the symlink in userspace rather than `open(O_CREAT)`, Linux's `fs.protected_symlinks=1` does not block it and the victim's target file is overwritten.
- **Remediation:** Keep the resolved-path check for `_snapshot_file_inside_hermes_home()`, explicitly reject `args.snapshot_file.expanduser().is_symlink()`, write to the unresolved `args.snapshot_file.expanduser()`, and update `README.md:423` to recommend a user-private directory (e.g. `$XDG_RUNTIME_DIR` or `~/.cache/hermesd/`).

### AUD-012 — [High] Logs detail view silently clips newest wrapped log lines off-screen and makes them unreachable with `G`
- **Category:** Functional Bug / Usability (Panels)
- **Location:** `hermesd/panels/logs.py:67-98, 195-248` (`_visible_line_count`, `max_detail_scroll_offset`, `_render_detail`)
- **Root Cause:** `window = _visible_line_count(...)` assumes 1 `LogLine` == 1 terminal row and assumes `Health:` (`extra = 1`) and `Filter:` (`1`) never wrap. `max_offset = max(0, total - window)` clamps scrolling at `total - window`.
- **Impact:** On typical 80–120 col terminals where real log lines wrap onto 2–4 rows, jumping to bottom (`G`) displays `log_lines[total - window : total]`; the upper wrapped lines fill the terminal and Rich's `Layout` hard-crops the bottom, **permanently hiding the newest log entries** while the indicator falsely reports `[offset+1-total/total]`. On tiny terminals (`detail_height <= 10`), `_MIN_DETAIL_VISIBLE_LOG_LINES = 3` similarly forces overflow.
- **Remediation:** Compute rendered row heights per `LogLine` (or let Logs use the same rendered-line viewport approach as the other 12 detail panels while pinning the tab bar at the top).

### AUD-013 — [High — CI/Release Blocking; 0 Runtime CVEs] Four dev-only dependencies in `uv.lock` fail `pip_audit_gate.py`
- **Category:** Supply Chain / CI Blocker
- **Locations:** `uv.lock:50-57, 401-404, 670-673, 1399-1402`; `pyproject.toml:52`
- **Verified Breakdown:**
  - **Runtime closure (`pydantic==2.13.4`, `pyyaml==6.0.3`, `rich==14.3.3` + 7 transitives):** **0 known vulnerabilities.**
  - **Dev-only closure (pulled by `pip-audit==2.10.1`, `twine==7.0.0`, and `pyproject.toml:52`):**
    1. `certifi==2026.2.25` — 1 advisory (`GHSA-6q48-6c7w-9gw2` / `PYSEC-2026-4320`, reported twice by `pip-audit` because PyPI JSON lists both mutual aliases), fixed in `2026.10.18`.
    2. `filelock==3.28.0` — 9 CVEs (`CVE-2026-112907, 112909, 112910, 112913, 112915, 112935, 112936, 112939, 112940`), all fixed in `4.2.1` (unobstructed by `cachecontrol==0.14.4`).
    3. `msgpack==1.2.1` — 1 CVE (`CVE-2026-114613` / `GHSA-j586-36cw-2gc2`), fixed in `1.2.3` (`pyproject.toml:52` floor pin `msgpack>=1.2.1` should be raised to `>=1.2.3`).
    4. `urllib3==2.7.0` — 3 CVEs (`PYSEC-2026-4175, 4176, 4177` / `CVE-2026-97687..97689`), all fixed in `2.8.0`.
- **Impact:** Currently fails CI `security`, weekly `Security`, and `python-publish.yml`'s `test` job on every run.
- **Remediation:** Raise `msgpack>=1.2.3` in `pyproject.toml:52`, run `uv lock --upgrade-package certifi --upgrade-package filelock --upgrade-package msgpack --upgrade-package urllib3`, re-run `pip_audit_gate.py` + full test matrix, and record the evidence in `docs/dependency-decisions.md`.

### AUD-014 — [High] `ci.yml` `cancel-in-progress: true` cancels `main` push runs and permanently breaks release eligibility
- **Category:** CI/CD Reliability
- **Location:** `.github/workflows/ci.yml:12-14`
- **Root Cause:** `concurrency: { group: ci-${{ github.ref }}, cancel-in-progress: true }` applies to `push` on `refs/heads/main` and `workflow_dispatch` on `main`.
- **Impact:** Because the 4-platform Nix matrix takes up to 30 minutes, merging two PRs within that window cancels the first commit's `main` push run. `gate` (`if: always()`) marks cancelled jobs as failed, turning `main` red and making that commit permanently ineligible under `scripts/release_eligibility.py:147,162` (which requires `event == "push"` to conclude `success`; manual `workflow_dispatch` cannot substitute).
- **Remediation:** Set `cancel-in-progress: ${{ github.event_name == 'pull_request' }}`.

### AUD-015 — [High / Time-Sensitive] `nixpkgs-26.05-darwin` reaches upstream EOL at end of 2026 while required in `CI gate`
- **Category:** Packaging / CI Maintenance
- **Locations:** `flake.nix:6, 21-23`; `docs/ci-release-policy.md:97-100`; `.github/workflows/ci.yml:283-284`
- **Root Cause:** `nixpkgsIntelDarwin` pins a Sept 2026 commit of `nixpkgs-26.05-darwin` with `config.allowDeprecatedx86_64Darwin = true` and remains required in `CI gate` (`macos-15-intel`). `docs/ci-release-policy.md:99-100` mandates reviewing this choice before upstream security support ends at the end of 2026 (~1 month from 2026-11-28).
- **Remediation:** Decide before year-end whether to drop `x86_64-darwin` from the Nix CI matrix / `flake.nix` or migrate to a supported fallback, and update `docs/ci-release-policy.md` accordingly.

---

## 5. Medium-Severity Findings

### AUD-016 — [Medium] SQL injection via unescaped `PRAGMA table_info` column name in `_read_schema_version`
- **Location:** `hermesd/collect/operations.py:351-367`
- **Root Cause:** Line 364 interpolates `column` directly into `f'SELECT MAX(CAST("{column}" AS INTEGER)) FROM schema_version'` without escaping embedded `"` (`column.replace('"', '""')`) or validating against an allowlist.
- **Empirical Verification:** A `schema_version` table with column `"version"" AS INTEGER)) + (SELECT pin FROM secret_tbl) --"` executed arbitrary SQL and returned `424242` from `secret_tbl` directly into `state_db_schema_version` (also enables CPU/memory DoS via recursive CTE/`zeroblob`).
- **Remediation:** Escape `"` as `""` (`escaped = column.replace('"', '""')`) or restrict `column` to an explicit allowlist of known column names (`version`, `schema_version`, `user_version`, etc.).

### AUD-017 — [Medium] Unbounded `json.loads()` on `changed_paths_json` & uncached 1.6 MiB/tick regex redaction
- **Locations:**
  - `hermesd/collect/operations.py:1079-1088` (`_json_list_count`): Calls `json.loads(value)` on SQLite `verification_state.changed_paths_json` with no byte cap (unlike `_json_object_capped`'s 64 KiB cap).
  - `hermesd/collect/operations.py:626-666` (`_read_process_receipts`, `_process_receipt_from_file`): Re-reads up to 8 receipts (up to 200 KiB each = 1.6 MiB) and runs full multi-pass `_redact_secret_text(output)` on every refresh tick with no signature cache — and outputs > 4096 chars bypass `_redact_secret_text_memo`.
- **Remediation:** Cap `changed_paths_json` bytes before `json.loads` and signature-cache parsed/redacted process receipts per `(path, mtime_ns, size)`.

### AUD-018 — [Medium] Uncaught `RecursionError`, `ValueError`, and SQLite dynamic-typing crashes
- **Locations & Verified Triggers:**
  1. `hermesd/collect/gateway.py:1148-1151` (`_read_exit_diag`): `json.loads(line)` catches only `ValueError`, not `RecursionError`. Verified: a single line `"[" * 2000 + "]" * 2000` in `logs/gateway-exit-diag.log` raises `RecursionError`, failing the entire `gateway_exit_diag` source.
  2. `hermesd/collect/sessions.py:365` (`_url_origin`): `urlsplit(value)` is unguarded. Verified: `billing_base_url="http://[invalid"` raises `ValueError: Invalid IPv6 URL`, failing the entire `sessions` source.
  3. `hermesd/collect/sessions.py:459` (`_holder_pid`) & `hermesd/collect/cron.py:891` (`_claim_owner_pid`): Unbounded `int(...)` hits Python 3.11's 4,300-digit limit (`ValueError`), failing `session_leases` / `cron`. Additionally, `_claim_owner_pid` accepts `"0"` as `owner_pid=0`, causing `_cron_job_fire_claim:929-930` to misclassify a live claim as `ABANDONED_RUN`.
  4. `hermesd/collector.py:729-751` (`_model_usage_from_rows`), `:2422-2478` (`_collect_sessions`), `:2767-2784` (`_collect_tool_stats`/`_collect_total_tool_calls`), `hermesd/collect/sqlite_util.py:310, 315` (`_count_rows`, `_count_by`): Missing `str(...)` / `_coerce_int(...)` / `_coerce_float(...)` on dynamically typed SQLite cells cause `AttributeError`/`TypeError`/`ValidationError`/`OverflowError` if any cell holds an unexpected SQLite affinity/TEXT/+Inf.
- **Remediation:** Catch `(ValueError, RecursionError)` in `_read_exit_diag`; catch `ValueError` in `_url_origin`; bound PID digits to `1..10` ASCII digits and reject `pid <= 0`; coerce all SQLite columns through `str()` / `_coerce_int()` / `_coerce_float()`.

### AUD-019 — [Medium] `NaN`/`±inf` runtime crashes in panels and logic corruption in collectors
- **Locations:**
  - **Crashes:** `hermesd/panels/cron.py:142, 273` (`int(c.last_tick_ago_seconds)`) and `hermesd/panels/operations.py:1073` (`int(entry.growth_bytes_per_hour)`) raise `ValueError` on `NaN` and `OverflowError` on `±inf`.
  - **Epoch-0 bug:** `hermesd/panels/operations.py:1354-1357` (`_age_label`) checks `timestamp is None` but not `<= 0`, rendering `0.0` as ~20,785 days (1970).
  - **Collector corruption & invalid JSON:** `hermesd/collect/config.py:761-779` (`_active_model_cooldowns`: `max(float("nan"), 2000.0)` returns `nan`, erasing valid active cooldowns; `inf` emits invalid RFC 8259 JSON `Infinity`); `hermesd/collect/skills.py:74-133` (`_assess_mcp_cache_entry`: `written_at: NaN` with `ttl_ms: 0` reports `VALID` with `age=0.0`, bypassing expiry; `inf` leaks into JSON).
  - **Non-finite display glitches:** `panels/overview.py:297-301` (`-infms`), `panels/sessions.py:949-955` (`expired — ago`), `panels/operations.py:558-564`, `panels/curator_panel.py:267-272` (`nand`/`infd`, `0d` for `<0.5d`).
- **Remediation:** Guard all float-to-int casts and float model fields with `math.isfinite()`, reject non-finite numbers at collection boundaries, and use `fmt_age_seconds` consistently in `panels/cron.py`.

### AUD-020 — [Medium] JSON booleans (`true`/`false`) coerced to PID `1` (`init`/`launchd`) and disabling restart-loop breaker
- **Locations:**
  - `hermesd/collector.py:2541` (`_collect_active_surfaces`), `:2804` (`_collect_background_processes`), `:2843, 2860` (`_with_process_identity`): Use `_coerce_int`, which maps `True` → `1` (`common.py:287-288`), causing `_pid_exists(1)` → `PermissionError` → `True` (falsely reporting `launchd`/`systemd` as live).
  - `hermesd/collect/gateway.py:1423` (`_restart_loop_policy`): Checks `isinstance(value, int)` without `not isinstance(value, bool)`. Verified: `max_restarts: false, window_seconds: true` produces `_RestartLoopPolicy(max_restarts=0, window_seconds=1, ...)`, silently disabling the breaker.
  - `hermesd/collect/sessions.py:431`, `operations.py:289`, `api_runs.py:173`: Check `bool(pid)` instead of `pid > 0`, passing negative PIDs to injected `pid_exists`.
- **Remediation:** Add a `_coerce_pid()` helper rejecting `bool` and `<= 0` / `> _MAX_PID`; add `not isinstance(value, bool)` in `_restart_loop_policy`.

### AUD-021 — [Medium] Loop-tick witness probes untrusted `loop_tick_tcp_port`/sockets even when disarmed
- **Location:** `hermesd/collect/gateway.py:516-590` (`_loop_tick_probe_plan`, `_loop_tick_verdict`), `hermesd/collector.py:2095-2119`
- **Root Cause:** Returns a non-`None` `_LoopTickPlan` with `tcp_port` (`1..65535`, including `<1024`) even when `loop_tick_socket` is `False` or absent, triggering localhost TCP probes on every refresh. A failed probe when `armed=False` then downgrades healthy `TICKING` to `UNKNOWN` (`:578`), and a silent listening localhost service stalls the collector for 1.0s per tick.
- **Remediation:** Only populate `tcp_port` and execute `_loop_tick_probe` when `plan.armed is True`; ignore `probe_result` when `plan.armed is not True`.

### AUD-022 — [Medium] Cache-preservation bugs, multi-writer overwrite, and silent staleness across ~14 cached readers
- **Locations:**
  1. **Multi-writer `loop_health` clobber (`collector.py:444-454, 1111-1128, 2091-2119`):** Both `_HEARTBEAT_FIELDS` and `_LOOP_TICK_FIELDS` own `"loop_health"`. If `gateway.heartbeat` is swapped to a symlink or corrupted, `_with_heartbeat` fails and restores last-good, then `_with_loop_tick` silently succeeds with empty/cached data and overwrites `_last_good_by_source["gateway_loop_tick"]`.
  2. **TOCTOU & directory-mtime cache bugs:** `_with_dead_targets` (`collector.py:2228-2232`) stats `path` *after* reading `data`, risking caching V1 rows under V2's signature; `_with_update_history` (`:2299-2312`) keys solely on directory mtime, missing in-place file edits/recoveries.
  3. **Missing `last_read_was_stale` checks (~14 readers):** `_with_plugin_catalog` (`:4755`), `_collect_active_surfaces` (`:2527`), `_collect_background_processes` (`:2799`), `_with_process_identity` (`:2844`), `_banner_snapshot` (`:2922`), `_session_file_tool_names` (`:2930`), `_collect_channels` (`:3372`), `_collect_operations` (`:3714,3726`), `_collect_curator` (`:4195,4205,4252`), `_collect_model_caches` (`:4362`), `_collect_pr_monitors` (`:4402`), `_collect_skills_memory` (`:4429`), `_collect_memory` (`:4498`), `_collect_version_behind` (`:5524`), `_with_restart_storm` (`:2130`), `_with_restart_loop` (`:2247`), `_with_serve_obligations` (`:2278`), `_collect_gateway` (`:1991`). Note also `file_cache.py:178` reports `last_read_was_stale() == False` for files that exist on disk but are corrupt/unreadable from startup.
  4. **Log tail cache staleness (`collector.py:5231, 5416-5461`):** Swallows `OSError` silently, keys on float `st_mtime` without `st_mtime_ns`/`st_ino`, serves old `_log_cache[key]` forever when a log is truncated to 0 bytes, and retains deleted logs in `streams`.
  5. **Incomplete `had_last_good` / absence guards:** `_with_gateway_ledgers` (`:2211`) ignores deliveries/backends; `_with_update_receipt` (`:2202`) ignores `update_receipt_unfinished`; `_collect_gateway` (`:1921`) and `_with_shared_metrics` (`:4691`) lack `_present_or_confirmed_absent`; `_read_blocked_scripts` (`:760`) returns zeros on symlink swap instead of raising.

### AUD-023 — [Medium] Terminal escape / control-character sanitization gaps
- **Locations:**
  - `hermesd/collect/common.py:402-411` (`_excerpt`): Collapses whitespace via `.split()` but leaves `\x1b`, `\x07`, `\x00`, `\x9b` intact (verified: `_excerpt("err \x1b[31mboom\x1b[0m", 80)` preserves raw ESC), violating the collector-boundary guarantee documented at `common.py:422-423`.
  - `hermesd/panels/formatting.py:18-25` (`_ANSI_STRIP_PATTERN`): Missing `re.MULTILINE` causes a single unterminated `\x1b]` on line 1 of multi-line fields (`soul_excerpt`, `llm_summary`, `output_tail`) to delete all subsequent lines; C1 ST (`\x9c`) is not recognized as a terminator; C1 OSC/DCS/SOS/PM/APC introducers (`\x9d`, `\x90`, etc.) leave payloads visible; preserved `\n` violates single-line header contracts (`estop_banner` in `operations.py:116-123` rendered in `app.py`'s `size=1` header).
  - Unsanitized `Text.append` sites (Rich passes `\x1b` and ST-terminated OSC 52 `\x1b]52;c;...\x1b\\` raw to stdout — empirically verified): `hermesd/app.py:871, 874, 1000, 1003` (`state.runtime.banner`, `state.profile_mode_label`, `footer_error`), `hermesd/panels/config_panel.py:55`, `hermesd/panels/cron.py:842, 845, 855`, `hermesd/panels/logs.py:61, 63`.
- **Remediation:** Strip control characters/escape sequences inside `_excerpt` and `app.py` header/footer + the 3 panel sites; tighten `_ANSI_STRIP_PATTERN` with `[^\x07\x1b\x9c\n]*`, C1 ST/introducer support, and a single-line variant stripping `\n`/`\r`.

### AUD-024 — [Medium] TUI & CLI runtime lifecycle bugs (CSI input wedge, sticky errors, signal/cleanup, snapshot encoding)
- **Locations:**
  1. **Incomplete CSI sequence wedges keyboard input & grows `pending` unboundedly** (`hermesd/app.py:482-488, 1138-1143`): Timeout flush handles only `b"\x1b"` and `b"\x1bO"`, never incomplete CSI `b"\x1b[..."`. Verified: after `b"\x1b[1"`, subsequent digits (`1-9, 0`), Enter (`\r`), Esc (`\x1b`), `/`, `?`, and Backspace are all swallowed into `pending` indefinitely until a byte in `@..~` arrives.
  2. **Sticky `_input_error` never cleared after transient recovery** (`hermesd/app.py:487, 493, 504, 998-1003`): Resets `failures = 0` on recovery but leaves `self._input_error` set forever, permanently hiding `state.runtime.banner` in the footer.
  3. **`DashboardApp.run()` cleanup & signal handling** (`hermesd/app.py:294-334`): Initial `self._set_state(self._collector.collect())` (L303) sits *outside* `try ... finally: self.close()` (L311); `SIGINT`/`SIGTERM` handlers are never restored in `finally:`; a signal during initial `collect()` still spawns daemon threads and briefly enters/exits `Live(screen=True)`, and a second Ctrl+C cannot kill a wedged initial collect (unlike `__main__.py:225`). Also `DashboardApp.close()` (`:432-444`) only interrupts searches when `search_thread` is alive, not when `_collector_thread` is mid-SQLite-query.
  4. **`_write_snapshot_file` crashes on non-UTF-8 locales** (`hermesd/__main__.py:170`): `NamedTemporaryFile(mode="w", ...)` omits `encoding="utf-8"`. Verified under `LC_ALL=C PYTHONUTF8=0 PYTHONCOERCECLOCALE=0`: raises `UnicodeEncodeError: 'ascii' codec can't encode character '\u2695'`. Also `_snapshot_signal_handler` (`:223-225`) does not call `app._collector.interrupt_searches()`, and `OSError` from `_write_snapshot_file` prints a raw traceback instead of a clean stderr error.

### AUD-025 — [Medium] SQLite WAL, `HermesDB`, and shared cache concurrency/lifecycle issues
- **Locations:**
  1. **`HermesDB._connect` signature TOCTOU** (`hermesd/db.py:114-141`): Records `self._connected_signature = self._source_signature()` *after* `_open_target()` copies the WAL snapshot; a write landing between copy and L141 stamps the newer signature on the older snapshot, pinning stale rows until the next write.
  2. **`_CONNECT_BACKOFF_READS` exhausted within one pass** (`hermesd/db.py:150, 226-229`): Backoff of 2 reads is burned through in a single `collect()` cycle across `read_sessions`, `read_session_count`, `read_tool_stats`, `read_model_usage`, and `run_readout`.
  3. **`run_readout` never resets `_consecutive_errors` on success** (`hermesd/db.py:591-594`), and `_aggregate_model_usage` (`:435-469`) hardcodes all `session_model_usage` columns without checking `PRAGMA table_info` (schema drift causes continuous errors/reconnects).
  4. **`snapshot_wal_database` `0444` retry & `BaseException` temp-dir leak** (`hermesd/db.py:767-782`): `shutil.copy2` copies `0444` mode onto `snapshot_db`, so Attempt 2 retry raises `PermissionError`; `except OSError:` leaks `snapshot_dir` on `KeyboardInterrupt`.
  5. **Global `_SNAPSHOTS` interference & `Collector.close()` leak** (`hermesd/collect/sqlite_util.py:100-170`, `hermesd/collector.py:1015, 5542-5547`): `Collector.close()` clears process-global `_SNAPSHOTS` (affecting other `Collector` instances) and skips `self._db.close()` if an earlier temp-dir `cleanup()` raises `OSError`; `Collector.collect()` checks `self._closed` but not `self._closing.is_set()`; `_SnapshotCache.acquire()` leaks cached temp dirs when `-wal` disappears after checkpoint (`:121-122`).
  6. **Unsynchronized `_ROOT_RESOLVE_CACHE`** (`hermesd/collect/common.py:223-241`): Module-global dict mutated/cleared without a lock across collector and message-search threads, and keyed only on leaf `lstat` (misses ancestor symlink swaps).

### AUD-026 — [Medium] SQL `NULL`, `MIN(0)`, capped-status contradictions, and multi-child error masking
- **Locations:**
  1. `hermesd/collect/kanban.py:411-416` (`_read_kanban_notify_fields`): `e.id > s.last_event_id` is SQL `NULL` (falsy) when `last_event_id IS NULL`, reporting 0 backlog instead of counting all events (`COALESCE(s.last_event_id, 0)`).
  2. `hermesd/collect/operations.py:135-138` (`_verification_failed_count`): `WHERE status != 'passed'` drops `status IS NULL` rows (`COALESCE(status, '') != 'passed'`).
  3. `hermesd/collect/api_runs.py:134-136` (`_read_api_runs`): `SELECT MIN(created_at)` without `WHERE created_at > 0` lets a single `0` row erase `oldest_age_seconds` for the entire table.
  4. `hermesd/collect/cron.py:1189-1226, 1330-1344` (`_read_cron_delivery_queue`, `_read_cron_bot_chat`): Computing `pending_count` / `unsettled_count` from an 8-key-capped `counts` map can report `0` while `oldest_*_age_seconds` is non-`None` and `attention` lists active receipts.
  5. `hermesd/collect/operations.py:271, 328-332` (`_first_delegation_result`): Inspects only `results[0]`, hiding failures in child `1..N` of multi-child delegations.

### AUD-027 — [Medium] Log health scanner & log mtime bugs (`collect/logs.py`)
- **Locations:**
  1. `hermesd/collect/logs.py:322-327` (`_parse_gateway_error`): Fast-path check `("Error" in content or "Exception" in content)` drops `SystemExit`, `KeyboardInterrupt`, and `GeneratorExit` despite `_EXCEPTION_LINE` explicitly supporting `(?:Error|Exception|Exit|Interrupt)`.
  2. `hermesd/collect/logs.py:232-254` (`IncrementalLogScanner._consume`, `_prune`): Dropping an oversized incomplete line (`_carry > 64 KiB`) resets `_carry = b""` without setting `_skip_partial = True`, parsing its tail as a fresh log line (false crash matches + lost redaction prefixes); `_prune` pops only from the left, leaving out-of-order `>24h` events unpruned; event/signature deques are unbounded.
  3. `hermesd/collect/logs.py:34-47` (`_latest_log_mtime`): Unbounded `iterdir()`, follows symlinks, and calls `path.is_file()` outside `try/except OSError`, so a symlink to an unreadable path fails the entire `profiles` source.

### AUD-028 — [Medium] Collector scan, kill-list, and error-handling defects (`recovery.py`, `plugins.py`, `operations.py`, `skills.py`)
- **Locations:**
  1. `hermesd/collect/recovery.py:93-132`: Exact files (`state.db.repair-attempts.json`, `.repair.lock`, `.auto-maintenance.lock`) are discovered only inside a 200-entry `profile_home` `iterdir()` cap — on busy homes (>200 entries), `repair_ledger_present` and `repair_budget_exhausted` can silently flip to `False`.
  2. `hermesd/collect/plugins.py:348-354` (`normalize_repo`): Runs `.removesuffix(".git")` *before* `.lower()`. Verified: `"https://github.com/Org/Repo.GIT"` becomes `".../repo.git"`, bypassing `removed_catalog_match` kill-list matching.
  3. `hermesd/collect/operations.py:385-398, 483-497`: Outer `contextlib.suppress(OSError)` wraps the entire `for run_dir` loop, so one `chmod 000` subdir aborts scanning all remaining runs; manifests >256 KiB are skipped before `count += 1`, vanishing from both `delegation_live_manifest_count` and `delegation_live_unparsed_count`.
  4. `hermesd/collect/skills.py:217, 249, 255, 343, 361`: Non-file `SKILL.md` (dir/FIFO) crashes the entire `skills` source; `_word_count`/`_read_soul_excerpt`/`_skill_frontmatter`/`_memory_card_count` call `_exists_strict(path)` (following symlinks) *before* confinement checks, failing on symlinks to unreadable targets.
  5. `hermesd/collect/operations.py:392, 616, 1181`: `islice(dir.glob(...), N)` only caps matching entries, not non-matching entries scanned by `glob()`.

### AUD-029 — [Medium] Performance bottlenecks and unbounded memory caches
- **Locations:**
  1. `hermesd/collect/kanban.py:411-475` (`_read_kanban_notify_fields`): 4 correlated subquery passes ($O(S \times E)$) over `kanban_notify_subs × task_events` per refresh.
  2. `hermesd/collect/plugins.py:357-423` + `collector.py:4755-4771`: Uncached full parse of `cache/plugin-catalog.json` (up to 8 MiB) + $O(P \times 3 \times R)$ linear scans re-running `normalize_repo` every refresh.
  3. `hermesd/collect/sessions.py:616-639` (`_read_routing_rows`): Executes `SELECT id FROM sessions` (full table + dict allocation) even when `gateway_routing` is absent/empty, instead of filtering `WHERE id IN (...)` for the <=50 route targets.
  4. `hermesd/collect/cron.py:217-242` (`_cron_suggestion_count`): Unbounded `iterdir()` calling `is_file()` + `resolve()` per file every refresh.
  5. `hermesd/panels/logs.py:76, 87-98, 195-207`: Excluded from `_detail_lines_cache`; every 0.5s tick runs `_filter_log_lines` twice and constructs two new `rich.console.Console` objects (4×/sec while idle).
  6. `hermesd/panels/sessions.py:106-139`: `_render_compact` runs 4 full $O(N)$ linear scans over all lifetime `state.sessions` every 0.5s (8×/sec).
  7. **Unbounded/unpruned caches:** `TreeSizeCache` (`operations.py:766`), `LastGoodFileCache` entries for rotated/ephemeral files (`file_cache.py`), `Collector._checkpoint_summary_cache`/`_profile_count_cache`/`_log_cache`/`_log_stream_cache`/`_session_tool_names_cache` (`collector.py:933-988, 1023-1044`), plus `_redact_secret_text_memo` (`redaction.py:398-406`) retaining up to ~4 MiB of **unredacted raw secret strings** as LRU keys indefinitely. Also `_read_state_snapshots` (`operations.py:880-939`) has no per-pass walk cap and re-parses up to 200 manifests every tick, and `integrations.py:135-155` / `config.py:152-195` lack row/length caps on `send_state` / `profile_routes`.

### AUD-030 — [Medium] Subprocess locale, oversized-PID, and Docker `git safe.directory` failures
- **Locations:**
  - `hermesd/collect/system.py:106-147` (`_ps_start_times`): Runs `ps -o pid=,lstart=` without `env={**os.environ, "LC_ALL": "C"}`. On non-English locales, `ps` prints localized month/weekday names that fail `time.strptime`, marking fallback-probed processes `UNVERIFIABLE`.
  - `hermesd/collect/system.py:203` (`_observed_process_start_times`): Filters `pid > 0` without `pid <= _MAX_PID`; a single huge PID bypasses `_darwin_start_times` and triggers a `ps` spawn every tick.
  - `hermesd/collect/system.py:274-296` (`_git_checkpoint_summary`) + `Dockerfile:10-11, 24-27`: Omits `encoding="utf-8", errors="replace"` (dropping both timestamp and reason on non-UTF-8 subjects or `LC_ALL=C`) and omits `-c safe.directory=*` / `-c core.fsmonitor=false` / `GIT_CONFIG_NOSYSTEM=1`. In Docker (fixed UID 1000) with host `~/.hermes` mounted read-only (e.g. macOS UID 501), `git` exits 128 (`dubious ownership`), silently zeroing all checkpoint summaries.

### AUD-031 — [Medium] Decimal (1000) vs binary (1024) byte-size mismatch & missing `"B"` unit in `panels/operations.py`
- **Location:** `hermesd/panels/operations.py:463, 474, 1339-1351` (`_size_label` and callers) vs `hermesd/collect/operations.py:1209-1225, 1445` and `hermesd/panels/formatting.py:119-130` (`fmt_bytes`)
- **Root Cause:** `_size_label` uses powers of `1000` and omits `"B"` below 1000, while collector thresholds are binary MiB/GiB (`10 * 1024²`, `50 * 1024²`, `1 << 30`). A 51 MB WAL displays `"51.0M"` without triggering the `> 50 MB` warning; a 510 MB checkpoints dir displays `"510.0M · cap 500 MB"` with no over-cap warning; and `_hosted_rooms_table` (`:463, 474`) titles the column `"Events"` while printing bare `"512"` for `event_bytes`. Both `fmt_bytes` and `_size_label` also have `1024.0 KB` / `1000.0K` rounding rollover near unit boundaries.

### AUD-032 — [Medium] Cost value and authoritative-status discrepancies between `[3] Tokens / Cost` and `[2] Sessions`
- **Locations:** `hermesd/panels/tokens.py:86, 348-358`; `hermesd/panels/sessions.py:321, 519-523`
- **Root Cause:**
  1. `tokens.py:349` ignores `s.actual_cost_usd > 0` (contradicting `collect/sessions.py:309-313`), marking billed sessions with empty `cost_status` as `~$...`.
  2. `tokens.py:357` renders `s.estimated_cost_usd` directly instead of preferring `s.actual_cost_usd > 0` (unlike `sessions.py:519-523`), displaying different dollar values across panels; meanwhile `sessions.py:321` omits `~` on estimated rows.
  3. `tokens.py:86` applies global `tokens_total.cost_is_estimated` to every endpoint/window/provider/source row, tainting 100%-provider-billed rows with `~` whenever any unrelated legacy session is estimated.

### AUD-033 — [Medium] Compact vs. detail panel inconsistencies and broken empty-state gates
- **Locations:**
  1. `hermesd/panels/operations.py:346-377`: `_has_no_artifacts(ops)` omits `delegation_live_unparsed_count`, `logs.health`, `_disk_has_readout(state.disk)`, and `web_ui_built_age_seconds`, causing detail to render those sections while hiding `Process Receipts` and printing `"No operations artifacts found"`.
  2. `hermesd/panels/operations.py:183-191`: Compact coerces `None` ages to `0.0` (`"oldest 0s"` instead of `"oldest —"`).
  3. `hermesd/panels/kanban.py:67-83`: Compact does not deduplicate `tripped_ids` across `active_tasks`/`problem_tasks`/`recent_tasks`, rendering `"Breaker Tripped: T-1, T-1"`.
  4. `hermesd/panels/kanban.py:46-48, 169-215, 289-306`: Compact warns `"Reused worker PIDs: N"`, but detail omits `worker_pid_reused_count` and run-level `worker_pid`/`worker_identity`.
  5. `hermesd/panels/sessions.py:139, 737`: Compact counts `compression_recovery_active` across all sessions while detail checks only `sessions[:10]`.
  6. `hermesd/panels/gateway.py:539, 570, 702-719`: `_updates_section` hides `update_receipt_unfinished` and `update_pending_manual_serve_count` when `last_update_outcome` is empty, and prints `"finished — ago"` for unfinished receipts.
  7. `hermesd/panels/overview.py:139, 197-201, 286-289`: Expired MCP entries print `"{ttl} ttl elapsed {written_age} ago"` (using `written_at` age instead of expiry age); `:139` omits `plugin_scan_truncated`; `:200` omits `(+N more)`.

### AUD-034 — [Medium] Release pipeline artifact trust boundary & weekly `security.yml` marker blind spot
- **Locations:** `.github/workflows/python-publish.yml:107-184`; `.github/workflows/security.yml:46-52`
- **Root Cause:**
  1. `release-build` runs live-PyPI unhashed `pip install dist/*.whl` and `pip install dist/*.tar.gz` (`:136-145`) *before* uploading `dist/*` (`:149`), executing third-party transitive/build-backend code in the same workspace holding write access to release artifacts; `Verify release distributions` (`:112-131`) also runs *before* smoke tests rather than after.
  2. `pypi-publish` (`:168-184`) checks only filename presence and file count == 2, with no SHA-256 digest verification between `release-build` and `pypi-publish`.
  3. `security.yml:50-52` runs `uv export` without `--locked`, and `pip-audit --requirement ...` silently drops non-Linux/non-3.11 marker-gated packages on `ubuntu-24.04`/Python 3.11 (contradicting the workflow comment at `:47-49`).

### AUD-035 — [Medium] CI script edge cases (`check_wheel_pins.py`, `pip_audit_gate.py`, `release_eligibility.py`)
- **Locations:**
  1. `scripts/check_wheel_pins.py:51-72`: `wheel_requires_dist()` scans all lines of `.dist-info/METADATA` (including the embedded `README.md` body after the RFC 822 blank separator); `split_requirement()` discards runtime markers/extras and fails on compound dev markers (`python_version < "3.11" and extra == "dev"`).
  2. `scripts/pip_audit_gate.py:29, 32-38, 86-90, 113`: Invokes `pip-audit` via `PATH` (`shutil.which`) rather than `[sys.executable, "-m", "pip_audit"]`, risking auditing the wrong Python environment if invoked via `.venv/bin/python` without activating the venv; trailing `*args` can override `--format json --output`; `ALLOWED_SKIPPED_DEPENDENCIES` lacks PEP 503 normalization.
  3. `scripts/release_eligibility.py:121-131, 167-199, 253-275`: Zero retries on transient GitHub API 5xx/429/network blips; `_validate_gate_job` does not assert `gate.get("run_attempt") == attempt` or re-check `run_attempt` consistency; no pagination past `per_page=100` (fails closed, safe but brittle).

### AUD-036 — [Medium] Container & Nix packaging defects (`Dockerfile`, `flake.nix`)
- **Locations:**
  1. `Dockerfile:16-22`: `rm -rf /root/.cache /root/.cache/uv` runs in a subsequent `RUN` layer (leaving wheel cache bytes inside layer 16-17 as OCI whiteouts); `pip install pip==26.2.1 uv==0.12.10` lacks `--require-hashes` and remains in the single-stage runtime image; editable install required the `chmod -R a+rX hermesd` workaround.
  2. `flake.nix:4-7, 115-128, 138-154`: No `flake.lock` committed (`narHash` unverified despite `ci.yml:62` watching `flake.lock`); `devShells.default` omits `python.pkgs.packaging` and `pkgs.git` so `pytest tests/` fails immediately with `ModuleNotFoundError`; `hermesd-cli-smoke` checks only `hermesd --version` (not `scripts/installed_smoke.py`).

### AUD-037 — [Medium] Policy & error-handling rule violations (`redaction.py`, `SECURITY.md`)
- **Locations:**
  1. `hermesd/collect/redaction.py:374` (`_redact_secret_text_uncached`): Uses broad `except Exception:` outside the explicit allowlist in `.codex/rules/python-patterns.md:61-68` (should narrow to `(json.JSONDecodeError, ValueError, TypeError, RecursionError)` or document in policy).
  2. `SECURITY.md:22`: Claims `"No network access — hermesd makes no network requests; it only reads local files."`, contradicting `collect/gateway.py:593-631` (bounded local TCP `127.0.0.1` / Unix-socket loop-tick probes) and `collect/system.py:128,274,290` (`git`/`ps` subprocesses).

### AUD-038 — [Medium] Test-suite invariant blind spots
- **Locations:**
  1. `tests/test_readonly_invariant.py:63-128`: `test_response_store_read_paths_do_not_write_to_hermes_home` calls `conn.close()` (`:118`) *before* taking `before = _manifest(hermes_home)` (`:119`), automatically checkpointing and deleting `-wal`, so no read-only invariant test actually exercises a live `-wal` database; 6 other SQLite DBs and `--profile` mode are also untested.
  2. `tests/test_db_null_tolerance.py:28-37`: Static AST guard only inspects functions named `_read_*` or with parameters `conn`/`row`/`rows`, skipping all public `HermesDB` methods and all `Collector._collect_*`/`_with_*` methods.
  3. `tests/test_markup_safety.py:112-858`: Omits 27 Pydantic models with string fields, omits split-field bracket recombination (`AUD-002`), and never tests `DashboardApp._build_header()` / `_build_footer()`.

---

## 6. Low-Severity Findings

- **AUD-039 (`collect/common.py:260`, `collector.py:786`):** `_safe_or_absent_child_path` and `_path_confirmed_gone` call `path.exists()` instead of `_exists_strict(path)`, breaking Python 3.14 `EACCES` semantics; `_safe_or_absent_child_path` also returns `True` for a non-existent file inside a symlinked parent escaping `root` (verified).
- **AUD-040 (`collect/common.py:131-135, 427, 57`):** `_safe_capped_file` returns `True` for missing/unreadable files, directories, and FIFOs (`_file_size` returns `0`); `_printable_capped` scans all of `value` before slicing `[:cap]`; `_today_epoch` has a redundant inline `import datetime`.
- **AUD-041 (`collect/sqlite_util.py:313-315`):** `_count_by` uses a dict comprehension that overwrites rather than sums counts when SQL `GROUP BY` yields distinct `NULL`, `""`, and `"unknown"` rows.
- **AUD-042 (`collect/hosted_rooms.py:125-225`, `collect/operations.py:986`, `collect/gateway.py:903-919`, `collect/migration.py:187`):** SQLite TEXT-in-numeric-column ordering (`'' > 0`, `'false' != 0`) creates count/row mismatches; `_receipt_looks_unfinished` treats `exit_code: false` as success (`0`) and `incomplete: "false"` as truthy; `_migration_state` coerces `version: true` to `1`.
- **AUD-043 (`collect/gateway.py:1157-1160, 1285`, `collect/cron.py:657, 664, 1207, 1426`, `collect/integrations.py:66-77, 106`, `collect/operations.py:268, 317-325`, `collector.py:2704`):** Timestamp edge cases — stale `last_age` in `_read_exit_diag`; future timestamps leaking into 24h counters (`gateway_restarts_24h`, `resolved_24h_count`, `failed_24h`, recovery `newest`) and lexicographical `last_seen_at` sorting in `cron.py:657`; non-positive/zero timestamps producing ~57-year ages or `0s` durations in `integrations.py`, `operations.py`, and `_collect_terminal_sessions`.
- **AUD-044 (`collect/cron.py:758-807`):** Benign TOCTOU race in `_cron_catch_up_occurrences` / `_cron_ticker_last_error` when upstream unlinks `ticker_last_error` between `_cron_marker_present` and `_read_cron_marker_text_strict`.
- **AUD-045 (`collect/gateway.py:354-359, 395, 1524-1538`):** `mirror_urls_truncated` off-by-one when `"default"` is in `served_profiles`; `_serve_obligation_paths` scans non-`.json` files unboundedly and emits symlinks into the 64-entry cap.
- **AUD-046 (`collect/cron.py:989, 1285-1287`, `collect/migration.py:101-126, 182`, `collect/gateway.py:659, 817-821`, `collect/operations.py:1105-1111`, `collect/hosted_rooms.py:143`, `collect/config.py:262`, `collect/skills.py:368-371`, `collect/plugins.py:304-305, 398`):** Secondary free-text fields lacking redaction and/or length caps (`paused_reason`, bot-chat `job_name`/`receipt_id`/`status`, migration `_recorded_home`/`profile`/`service_kind`, `last_exit_reason`, `outcome`/`failed_step`, MoA `labels`/`keys`, room `name`, schemeless URLs in `_doctor_config_findings`, `SKILL.md` `description`, plugin `version`/`description`/`catalog_removed_reason`).
- **AUD-047 (`collector.py:797, 2790-2823, 2932, 3544-3553, 4382-4397, 4526, 5047, 5287`, `collect/system.py:260`, `collect/migration.py:138-146`, `collect/operations.py:1352-1368`, `collect/skills.py:212, 277-339`, `collect/kanban.py:84-98, 260`):** Unbounded directory/table scans (`hooks/`, `checkpoints/`, `kanban/boards/`, `profiles/`, `pr-monitor`, `memories/`, `sessions/`, `background_processes`, `_git_ref_signature`, `_manifest_schema_valid`), duplicate scan in `skills._learning_summary`, `kanban/boards/` missing symlink check in `_read_databases`, wasted walk budget on `cache/terminal` (`operations.py:1419-1428`), and `SELECT *` on `tasks`/`task_runs`/`async_delegations`.
- **AUD-048 (`collect/config.py:473-486`, `collect/operations.py:616-623, 1071-1076, 1129-1137`, `collect/curator.py:85-104`, `collect/desktop_plugins.py:17-32, 59`, `collect/api_runs.py:140-144, 168-173`, `collect/system.py:151-182, 314-319`, `collector.py:1761`):** Minor edge cases — `_config_backup_stamp_epoch` missing `OverflowError`/`OSError`; `_same_path_or_descendant` failing on `"/"` and `..`; `_is_dashboard_process` unbounded LRU + substring false matches; `desktop_plugins` double syscall (`is_symlink` + `stat`) instead of single `lstat`; `_latest_runtime_activity_age` ignoring `state.db-wal` mtime; `_darwin_libc` missing `argtypes`/`restype`; `_last_plugin_catalog` keying by `plugin.name` instead of `manifest_key`; `api_runs._reservation_rows` silent empty list when `run_id` missing and PID-reuse check opportunity; `proc_*.json` directory counted as receipt; `.env` ` #` comment edge case (`config.py:316`).
- **AUD-049 (Unrendered collected fields & minor panel UX bugs):**
  - Unrendered: `KanbanTaskSummary.last_failure_error` (`panels/kanban.py:325-357`), `SkillCurationWindow.patch_pending_reuse` (`panels/curator_panel.py:237-258`), `DelegationLiveTask.goal` & `GoalSummary.subgoal_count` (`panels/operations.py`), `PluginInfo.{activation_reason,declared_capabilities}` (`panels/overview.py`), `ConfigSummary.auxiliary_slots` names (`panels/config_panel.py:137`), `Tools` rendering `WorkerIdentity.UNVERIFIED` identically to `LIVE` (`panels/tools.py:194-204`).
  - Panel UX: `panels/cron.py:500-501` renders `repeat_times == 0` as `∞` and `:239,247,250` double-spaces detail lines; `panels/logs.py:142-147, 230-233` omits `CRITICAL`/`WARN` colors and `↓` scroll indicator (and `app.py:166-174` retains `scroll_offset` across `Tab`/filter changes); `panels/sessions.py:366-421, 456` omits `display_name`/`git_branch`/`profile_name` from search haystack; `panels/profiles.py:52-61, 158` uses live `time.time()` instead of `state.collected_at` and early-returns before `duplicate_platform_credentials`; minor `"— ago"`, `"1 findings"`, `"-$0.00"`, `fmt_iso_timestamp` TZ drop, and double sanitization in `overview.py:447`.
- **AUD-050 (`.codex/rules/source-ownership.md:107, 144, 322, 326`):** Ownership doc drift — `operations` row omits 3 model caches + 5 `pr-monitor` globs; `LogState` mixed-model note says "3 profile-scoped" instead of 6; `GatewayState` mixed-model note omits `restart_pending`, `serve_restart_pending`, `update_receipt_history`; `gateway` row omits `state/gateway.heartbeat` & `state/gateway.lifecycle.json` read by `_config_stale`.
- **AUD-051 (`.github/workflows/{ci,python-publish,security}.yml`, `.github/dependabot.yml`):** Missing `persist-credentials: false` on all 12 `actions/checkout` steps; Dependabot does not track `flake.nix` inputs or pinned `uv`/`pip` tool versions in `Dockerfile:16` / `locked-env/action.yml:21`.
- **AUD-052 (`scripts/check_wheel_pins.py:31-41`, `scripts/installed_smoke.py:59-81, 176-188`):** `locked_versions()` overwrites duplicate marker-forked lock entries and skips PEP 503 normalization; `installed_smoke.py` uses loose substring pin checks and includes no SQLite DB fixture.
- **AUD-053 (`AGENTS.md:23-35`, `CONTRIBUTING.md:39-51, 111-131`, `.github/pull_request_template.md:11-16`, `README.md:531,536`):** Local gate checklists omit `scripts/check_wheel_pins.py` and recommend predictable `/tmp/hermesd-*-smoke` paths instead of `mktemp -d`; `CONTRIBUTING.md` test index omits 16 test files.
- **AUD-054 (`tests/test_import_hygiene.py`, `tests/test_package_metadata.py`, `tests/test_main.py`, `tests/test_release_eligibility.py`, `tests/test_ci_scripts.py`):** Test coverage gaps — `importlib.import_module`/`@` URL deps not checked in import hygiene; `security.yml` missing SHA-pin assertion in `test_package_metadata.py`; no test for `--snapshot-file` symlink outside `~/.hermes`; untested `GitHubApi.get()` / `main()` / pagination errors in `test_release_eligibility.py` and `METADATA` body / missing-binary paths in `test_ci_scripts.py`.
- **AUD-055 (Architectural debt):** `hermesd/collector.py` has grown to 5,547 lines (4,678-line `Collector` god-class with 161 methods and a 693-line `_build_dashboard_state`) and duplicates WAL snapshot caching (`_kanban_snapshots` vs `sqlite_util._SnapshotCache`); `hermesd/models.py` is 3,297 lines (130 classes) in a single module; several formatting helpers (`_age_label`, `_size_label`, `_duration_label`, `_heading`) are duplicated with divergent semantics across panels.

---

## 7. Informational Findings & Refuted Hypotheses

- **AUD-056 (Dead / redundant code):** `hermesd/collect/cron.py:266-280` (`_delivery_target_label` is a complete no-op returning `deliver` unchanged on every path); `hermesd/collect/migration.py:95-98` (`_multiplex_flag_on` unused in production); `hermesd/collect/gateway.py:1065-1066` (dead check in `_read_start_storm`); `hermesd/panels/curator_panel.py:275` (unused `cur` parameter in `_hygiene_notes`).
- **AUD-057 (`pyproject.toml:130-132`):** `[[tool.mypy.overrides]] module = "hermesd.db"` sets `disallow_any_explicit = false`, which is already `False` globally.
- **AUD-058 (Sept 2026 audit status):** All Sept 2026 code & CI remediations (`reports/audit-2026-09-*.md`, `reports/cicd-implementation-review-2026-09-13.md`) remain intact; only time-dependent drift has accumulated (`uv.lock` dev CVEs and `nixpkgs-26.05-darwin` approaching end-of-2026 EOL).
- **AUD-059 (JSON-only model fields):** ~65 model fields are intentionally populated for the `--snapshot-format json` contract without direct TUI panel rendering (verified clean).
- **AUD-060 (Explicitly verified non-issues / refuted hypotheses):**
  - *WAL `-wal` FIFO hang in `snapshot_wal_database`:* `shutil.copy2` -> `shutil.copyfile` checks `stat.S_ISFIFO` and raises `shutil.SpecialFileError` (an `OSError` subclass) rather than blocking immediately; only a narrow TOCTOU swap inside `shutil.copyfile` can block. By contrast, `sqlite3.connect` on a FIFO DB without `-wal` and `_read_journal_mode` **do** hang permanently (`AUD-007`).
  - *`0444` read-only WAL DB first-attempt read:* `snapshot_wal_database` Attempt 1 + `sqlite3.connect(?mode=ro)` succeeds on macOS/Linux; only Attempt 2 retry (`shutil.copy2` overwriting a `0444` temp file) fails with `PermissionError` (`AUD-025`).
  - *`_detail_lines_cache` poisoning by `no_color=True` snapshot console:* Verified that Rich `Console(no_color=True).render_lines(...)` preserves identical `Segment` styles to `Console(no_color=False)`.
  - *Narrow terminal crashes:* All 13 panels (compact + detail) rendered cleanly at terminal widths `1, 2, 3, 5, 10, 20`.

---

## 8. Prioritized Remediation Roadmap

1. **P0 — Immediate Release Blockers & Critical/Exploitable Security Fixes:**
   - Refresh dev dependencies in `uv.lock` + raise `msgpack>=1.2.3` in `pyproject.toml:52` so `pip_audit_gate.py` passes (`AUD-013`).
   - Fix quadratic ReDoS in `_SECRET_TEXT_VALUE_RE` and bound untrusted redaction inputs (`AUD-001`).
   - Fix split-field Rich markup injection across all 8 panel sites (`AUD-002`) and pre-sanitization slicing across 19+ panel sites (`AUD-008`).
   - Fix `--snapshot-file` symlink-following overwrite (`AUD-011`) and `ci.yml` `cancel-in-progress` on `main` (`AUD-014`).
2. **P1 — High-Impact Security, Confinement, and Crash Hardening:**
   - Close all redaction bypasses (`AUD-003`) and redact/cap unredacted model fields (`AUD-004`).
   - Fix symlink confinement escapes (`skills/`, `plugins/`, `sessions/`, log streams, loop-tick socket, `HermesPaths`, 12 profile readers) and path traversals (`_kanban_board_present`, cron output) (`AUD-005`, `AUD-006`).
   - Guard all SQLite opens and `_read_journal_mode` against FIFO hangs (`AUD-007`) and fix `_read_schema_version` SQL injection (`AUD-016`).
   - Fix all `OverflowError` (`AUD-009`), `RecursionError`/`ValueError`/typing (`AUD-018`), `NaN`/`inf` (`AUD-019`), and boolean-to-PID-1 (`AUD-020`) bugs, plus permanent `_signature_cached` poisoning (`AUD-010`) and wrapped-log clipping (`AUD-012`).
   - Decide & execute `nixpkgs-26.05-darwin` EOL migration before end of 2026 (`AUD-015`).
3. **P2 — Medium Reliability, Correctness, Performance, and CI Hardening:**
   - Address `AUD-021` through `AUD-038` (loop-tick disarmed probing, cache-preservation/staleness gaps, ANSI sanitizer & `app.py` lifecycle/CSI/encoding fixes, SQLite WAL races, SQL `NULL`/`MIN(0)` bugs, log scanner & recovery/plugins/skills edge cases, perf hot paths, Docker `git safe.directory` & `ps` locale, unit/cost/UI consistency, release artifact SHA-256 verification, CI scripts, and test-suite invariant blind spots).
4. **P3 — Low Polish & Architectural Maintainability:**
   - Address `AUD-039`–`AUD-057` (Python 3.14 `exists()` fixes, timestamp/secondary-field polish, doc/ownership sync, dead-code removal, and incremental decomposition of `collector.py` and `models.py`).


---

## 9. Remediation Verification Ledger (2026-11-29)

All actionable findings identified in this audit were remediated on branch `release/2026.11.28`, independently re-audited by two read-only review agents across the full `git diff main...HEAD`, hardened with Given/When/Then BDD/TDD tests, and verified against every CI gate.

### Final Verification Summary

| Gate | Result |
| --- | --- |
| `uv run ruff check .` | **PASS** (0 issues) |
| `uv run ruff format --check .` | **PASS** (166 files formatted) |
| `uv run mypy hermesd scripts` | **PASS** (0 issues across 50 source files) |
| `uv run python -m compileall -q hermesd` | **PASS** |
| `uv lock --check` | **PASS** (68 packages resolved) |
| `uv run python scripts/pip_audit_gate.py` | **PASS** (0 vulnerabilities) |
| `uv run pytest tests/ -q -ra --tb=short -W error::ResourceWarning --cov=hermesd --cov-report=term-missing` | **PASS** (`3669 passed, 1 skipped`, **98.73%** total branch+statement coverage; **98.57%** (`1309/1328`) line coverage on `git diff main...HEAD -- hermesd/`) |
| `uv build` + `scripts/check_wheel_pins.py` + `twine check dist/*` | **PASS** (`pydantic==2.13.4, pyyaml==6.0.3, rich==14.3.3`) |
| Isolated wheel & sdist `installed_smoke.py` (`mktemp -d`) | **PASS** (both wheel and sdist clean, read-only verified) |
| Independent 2-agent re-audit (`git diff main...HEAD`) | **PASS** (all re-audit High/Medium/Low catches fixed in `3e7c756` & `17eabc4`) |

### Per-Finding Status (`AUD-001`–`AUD-060`)

| ID | Severity | Status | Commit(s) | Verification |
| --- | --- | --- | --- | --- |
| `AUD-001` | Critical | **FIXED** | `888583b` | `_SECRET_TEXT_VALUE_RE` linearized (`1.05 ms` on 10k-space payload vs `244 ms+`); inputs capped at 4096 chars; `test_redaction.py` |
| `AUD-002` | High | **FIXED** | `08b415a`, `427438e`, `3e7c756` | All 8+ split-field sites use `Text` or single post-join `escape()`; zero `MarkupError`/OSC 8 in `test_markup_safety.py` & `test_phase5_panels_tui.py` |
| `AUD-003` | High | **FIXED** | `888583b`, `3e7c756`, `17eabc4` | All 8 bypass classes closed (nested/encoded URLs with depth cap, fragments, malformed paths, comma userinfo, attached flags with `=`, `-u`, route text, MCP stderr, signature order, bare prefixes); `test_redaction.py`, `test_audit_remediation_bdd.py` |
| `AUD-004` | High | **FIXED** | `888583b`, `3e7c756` | Commands and free-text fields across sessions, operations, kanban, curator, gateway, plugins redacted & bounded; `test_collector_excerpts.py` |
| `AUD-005` | High | **FIXED** | `e466659`, `3e7c756` | `HermesPaths` rejects symlinked profile; `HermesDB` & all profile readers confined to `profile_home`; `skills/`, `plugins/`, `sessions/`, logs, loop-tick sockets confined; `O_NOFOLLOW` default + `lstat` in `LastGoodFileCache`; `test_confinement_security.py` |
| `AUD-006` | High | **FIXED** | `e466659`, `3e7c756` | Single-segment validation & pre-stat confinement on `_kanban_board_present` and cron output readers; `test_confinement_security.py`, `test_audit_remediation_bdd.py` |
| `AUD-007` | High | **FIXED** | `e466659`, `3e7c756` | `S_ISREG` checks before all SQLite connects, `_copy_regular_file` in `snapshot_wal_database`, `_open_regular_file` in `_read_journal_mode`; verified non-blocking <1s on FIFOs |
| `AUD-008` | High | **FIXED** | `08b415a` | All 19+ panel slice sites route through `truncate_terminal_text`/`tail_terminal_text` (sanitize before slice); `test_phase5_panels_tui.py` |
| `AUD-009` | High | **FIXED** | `d95153b`, `3e7c756` | Direct int handling in `_coerce_bool` and shared finite-float helpers catching `OverflowError` on `10**400`; `test_phase4_resilience.py`, `test_audit_remediation_bdd.py` |
| `AUD-010` | High | **FIXED** | `d95153b`, `3e7c756` | Strict I/O error propagation outside `_signature_cached`/receipt cache for pending actions, journal modes, curator activity, process receipts, and snapshot manifests; `test_phase4_resilience.py`, `test_audit_remediation_bdd.py` |
| `AUD-011` | High | **FIXED** | `e466659`, `427438e`, `3e7c756` | `--snapshot-file` rejects symlinks before/after collect and writes to unresolved path; `README.md` updated to user-private `~/.cache/hermesd/`; `test_confinement_security.py`, `test_audit_remediation_bdd.py` |
| `AUD-012` | High | **FIXED** | `08b415a`, `3e7c756` | Logs detail measures exact wrapped header chrome and line heights without clipping newest line on normal or small wrapped-header terminals; `test_phase5_panels_tui.py`, `test_audit_remediation_bdd.py` |
| `AUD-013` | High | **FIXED** | `2abfb5b`, `3e7c756` | `msgpack>=1.2.3`, upgraded `certifi`, `filelock`, `msgpack`, `urllib3` in `uv.lock`, aligned `uv==0.13.10` in CI/Docker; `pip_audit_gate.py` reports 0 vulnerabilities |
| `AUD-014` | High | **FIXED** | `2abfb5b` | `ci.yml` sets `cancel-in-progress: ${{ github.event_name == 'pull_request' }}`; `test_package_metadata.py` |
| `AUD-015` | High | **DOCUMENTED / TRACKED** | `427438e` | Explicit `2026-12-31` migration/drop deadline documented in `docs/ci-release-policy.md` (requires maintainer platform decision before year-end) |
| `AUD-016` | Medium | **FIXED** | `e466659` | `_read_schema_version` validates column identifier regex and escapes `""`; empirically verified immune to SQLi |
| `AUD-017` | Medium | **FIXED** | `d95153b`, `3e7c756` | Byte-capped `changed_paths_json` decode and signature-cached process receipts (`_MAX_PROCESS_RECEIPT_CACHE`); `test_phase4_resilience.py`, `test_audit_remediation_bdd.py` |
| `AUD-018` | Medium | **FIXED** | `d95153b`, `3e7c756` | Caught `RecursionError`/`ValueError` in exit-diag, URL origin, PID parsing, launchd PID, recovery JSON; coerced SQLite columns; `test_phase4_resilience.py` |
| `AUD-019` | Medium | **FIXED** | `d95153b`, `08b415a`, `3e7c756` | Finite guards across collectors and all panels (`cron`, `operations`, `kanban`, `tokens`, `sessions`, `overview`, `curator_panel`, `formatting`); `test_phase5_panels_tui.py`, `test_audit_remediation_bdd.py` |
| `AUD-020` | Medium | **FIXED** | `d95153b`, `3e7c756` | `_coerce_pid` rejects `bool` and out-of-range PIDs across sessions, gateway, lifecycle, operations, api_runs; `_restart_loop_policy` rejects bools; `test_phase4_resilience.py`, `test_audit_remediation_bdd.py` |
| `AUD-021` | Medium | **FIXED** | `d95153b`, `3e7c756` | Loop-tick TCP/socket probing gated strictly on `plan.armed is True`; `test_phase4_resilience.py`, `test_audit_remediation_bdd.py` |
| `AUD-022` | Medium | **FIXED** | `d95153b`, `3e7c756` | Multi-writer isolation, signature-before-read ordering, `last_read_was_stale` checks, per-file update history signatures, `_present_or_confirmed_absent` guards (retaining tested log-rotation `_log_cache` preservation contract) |
| `AUD-023` | Medium | **FIXED** | `888583b`, `08b415a`, `3e7c756` | Control-char stripping in `_excerpt`; hardened `_ANSI_STRIP_PATTERN` (C1 ST/controls, 3+ byte sequences, `\r`, newline boundary); `sanitize_single_line_text` across header/footer/banners/panels |
| `AUD-024` | Medium | **FIXED** | `e466659`, `08b415a`, `3e7c756`, `17eabc4` | Malformed/oversized CSI input recovery, transient `_input_error` clearing, signal restoration & `try/finally` cleanup, UTF-8 snapshot file encoding, clean CLI `OSError` stderr exit, snapshot `interrupt_searches()` |
| `AUD-025` | Medium | **FIXED** | `d95153b`, `3e7c756` | Pre-copy WAL signature, per-pass backoff fix, `run_readout` error reset, `session_model_usage` schema check, `0444` copy fix, `BaseException` cleanup, WAL-gone cache retirement, locked `_ROOT_RESOLVE_CACHE` with ancestor lstat chain |
| `AUD-026` | Medium | **FIXED** | `d95153b` | `COALESCE(last_event_id, 0)`, `COALESCE(status, '') != 'passed'`, `WHERE created_at > 0`, direct pending/unsettled counts, multi-child delegation failure selection |
| `AUD-027` | Medium | **FIXED** | `d95153b`, `3e7c756` | `SystemExit`/`KeyboardInterrupt`/`GeneratorExit` parsed in `_parse_gateway_error`; bounded deques & sorted out-of-order pruning in `IncrementalLogScanner`; bounded/lstat-safe `_latest_log_mtime` |
| `AUD-028` | Medium | **FIXED** | `d95153b` | Direct `stat` on recovery sentinels/locks; `normalize_repo` `.lower()` before `.removesuffix(".git")`; per-entry `OSError` suppression; confinement before `_exists_strict` in `skills.py` (retaining tested 256 KiB manifest cap) |
| `AUD-029` | Medium | **FIXED** | `888583b`, `d95153b`, `08b415a`, `3e7c756` | Kanban CTE JOIN, `RemovedCatalogIndex`, `WHERE id IN (...)` routing lookup, bounded scans/caches, `_DigestRedactionMemo` (blake2b-128), `IdentityMemo` with value-compared `int` keys, reused `_MEASURE_CONSOLE` |
| `AUD-030` | Medium | **FIXED** | `2abfb5b`, `d95153b` | `ps` with `LC_ALL=C`, `_MAX_PID` cap, `git -c safe.directory=* -c core.fsmonitor=false` + `GIT_CONFIG_NOSYSTEM=1` + UTF-8 replace |
| `AUD-031` | Medium | **FIXED** | `08b415a`, `3e7c756` | Unified binary `fmt_bytes` with rollover & cap guards, `"Event Bytes"` column header |
| `AUD-032` | Medium | **FIXED** | `08b415a` | Per-row `cost_is_estimated` on `TokenWindowSummary`/`TokenBreakdown` and aligned `actual_cost_usd > 0` precedence across Tokens and Sessions panels |
| `AUD-033` | Medium | **FIXED** | `08b415a` | Fixed all 7 compact/detail consistency and empty-state gate defects |
| `AUD-034` | Medium | **FIXED** | `2abfb5b`, `427438e`, `3e7c756` | Isolated release smoke copies, SHA-256 verification across `release-build` -> `pypi-publish`, `uv export --locked` + multi-Python `security.yml` |
| `AUD-035` | Medium | **FIXED** | `2abfb5b` | RFC 822 header-only `METADATA` parsing + marker checks in `check_wheel_pins.py`; `[sys.executable, "-m", "pip_audit"]` + flag/normalization guards in `pip_audit_gate.py`; retries + HTTPS + `run_attempt` validation in `release_eligibility.py` |
| `AUD-036` | Medium | **FIXED** | `2abfb5b`, `3e7c756` | Multi-stage `Dockerfile` (single-layer cache cleanup, non-editable install, `uv==0.13.10`); `flake.nix` devShell includes `packaging` + `git` and smoke check runs `scripts/installed_smoke.py` |
| `AUD-037` | Medium | **FIXED** | `888583b`, `427438e` | Narrowed `except` in `redaction.py`; updated `SECURITY.md` to document local subprocesses and armed-only loopback/Unix-socket witness probes |
| `AUD-038` | Medium | **FIXED** | `427438e`, `3e7c756` | Live open-WAL multi-DB & profiled read-only tests (`test_readonly_invariant.py`); expanded `HermesDB` & collector AST guard (`test_db_null_tolerance.py`); full Pydantic model, split-field, and header/footer coverage (`test_markup_safety.py`) |
| `AUD-039` | Low | **FIXED** | `e466659` | Python 3.14 `_exists_strict` and parent confinement in `_safe_or_absent_child_path` / `_path_confirmed_gone` |
| `AUD-040` | Low | **FIXED** | `e466659`, `888583b` | Regular-file checks in `_safe_capped_file`, pre-bounded `_printable_capped`, removed redundant inline `import datetime` |
| `AUD-041` | Low | **FIXED** | `d95153b` | `_count_by` accumulates counts across normalized keys instead of overwriting |
| `AUD-042` | Low | **FIXED** | `d95153b` | SQLite TEXT-in-numeric ordering and strict bool/string handling in `hosted_rooms`, `operations`, `gateway`, `migration` |
| `AUD-043` | Low | **FIXED** | `d95153b` | Timestamp/24h window & epoch-0 edge cases fixed across `gateway`, `cron`, `integrations`, `operations`, `collector` |
| `AUD-044` | Low | **FIXED** | `d95153b`, `3e7c756` | Benign `FileNotFoundError` TOCTOU handled cleanly in cron marker readers |
| `AUD-045` | Low | **FIXED** | `d95153b`, `3e7c756` | Fixed `mirror_urls_truncated` off-by-one and bounded/symlink-filtered `_serve_obligation_paths` |
| `AUD-046` | Low | **FIXED** | `888583b`, `3e7c756` | Redacted & capped secondary free-text fields across cron, migration, gateway, operations, hosted_rooms, config, skills, plugins (incl. YAML `plugin.yaml`) |
| `AUD-047` | Low | **FIXED** | `d95153b`, `3e7c756` | Bounded directory/table scans across `collector.py`, `system.py`, `migration.py`, `operations.py`, `skills.py`, `kanban.py`; explicit column selection on `tasks`/`task_runs`/`async_delegations` |
| `AUD-048` | Low | **FIXED** | `d95153b`, `3e7c756` | Backup stamp `OverflowError`, `_same_path_or_descendant`, bounded `_is_dashboard_process`, single `lstat` in `desktop_plugins`, `state.db-wal` runtime activity, `ctypes` `argtypes`/`restype`, `manifest_key` catalog keying, `.env` `#` comment handling |
| `AUD-049` | Low | **FIXED** | `08b415a`, `3e7c756` | Surfaced `last_failure_error` (as `Text`), `patch_pending_reuse`, `DelegationLiveTask.goal`, `GoalSummary.subgoal_count`, `auxiliary_slots` names, `UNVERIFIED` `?`; fixed cron `repeat 0/0`/spacing, logs `CRITICAL`/`WARN`/`↓`/scroll reset, sessions search haystack, profiles clock/duplicates, `"1 finding"`, `"-$0.00"` |
| `AUD-050` | Low | **FIXED** | `427438e` | Synced `.codex/rules/source-ownership.md` (`gateway`, `operations`, `LogState`, `GatewayState`) verified by `test_source_ownership_doc_matches_resolver_call_sites` |
| `AUD-051` | Low | **FIXED** | `2abfb5b` | Added `persist-credentials: false` across all 13 `actions/checkout` steps |
| `AUD-052` | Low | **FIXED** | `2abfb5b` | PEP 503 normalization & conflict detection in `check_wheel_pins.py`; strict regex pin checks & SQLite WAL fixture in `installed_smoke.py` |
| `AUD-053` | Low | **FIXED** | `427438e`, `3e7c756` | Added `check_wheel_pins.py` & `mktemp -d` across `AGENTS.md`, `CONTRIBUTING.md`, `README.md`, PR template; updated `CONTRIBUTING.md` test index |
| `AUD-054` | Low | **FIXED** | `2abfb5b`, `427438e`, `3e7c756` | Expanded `test_import_hygiene.py`, `test_package_metadata.py`, `test_main.py`, `test_ci_scripts.py`, `test_release_eligibility.py` |
| `AUD-055` | Low | **DEFERRED / TRACKED** | — | Architectural decomposition of `collector.py` and `models.py` tracked as future refactor (out of scope for targeted audit-fix release to avoid churn/regressions) |
| `AUD-056` | Info | **FIXED** | `d95153b`, `08b415a` | Removed dead branch in `_read_start_storm` and unused `cur` param in `_hygiene_notes` (retained `_delivery_target_label` & `_multiplex_flag_on` which carry direct unit-test contracts) |
| `AUD-057` | Info | **FIXED** | `2abfb5b` | Removed no-op `hermesd.db` mypy override from `pyproject.toml` |
| `AUD-058` | Info | **INFO** | — | Sept 2026 audit controls confirmed intact |
| `AUD-059` | Info | **INFO** | — | JSON-only snapshot fields confirmed intentional |
| `AUD-060` | Info | **REFUTED** | — | Explicitly verified non-issues documented for future auditors |
