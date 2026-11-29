"""Free-text error and goal excerpts are redacted before they are capped."""

from __future__ import annotations

import json
from pathlib import Path

from hermesd.collect.common import _excerpt
from hermesd.collect.cron import _latest_cron_output_excerpt
from hermesd.collect.gateway import (
    _delivery_summary,
    _platform_status,
    _read_exit_diag,
    _RecordWriter,
)
from hermesd.collect.kanban import _kanban_run_from_row, _kanban_task_from_row
from hermesd.collect.logs import (
    IncrementalLogScanner,
    LogHealthSpec,
    _error_signature,
    _parse_mcp_stderr,
)
from hermesd.collect.operations import (
    _delegation_from_row,
    _goal_summary_from_row,
    _live_task_from_entry,
)
from hermesd.collect.sessions import _background_process_from_ledger, _route_free_text
from hermesd.collector import Collector

_SECRET = "sk-live-SUPERSECRETTOKEN0123456789"


def test_excerpt_collapses_whitespace_redacts_then_caps():
    # key=value secrets end at whitespace, so the filler survives and the cap applies.
    text = "auth failed:\n  api_key=" + _SECRET + " " + "x" * 200

    excerpt = _excerpt(text, 80)

    assert "SUPERSECRET" not in excerpt
    assert "[REDACTED]" in excerpt
    assert "\n" not in excerpt
    assert len(excerpt) == 80


def test_excerpt_bounds_the_redaction_scan():
    assert _excerpt("y" * 1_000_000, 10) == "y" * 10
    assert _excerpt(None, 10) == "None"


def test_delivery_last_error_is_redacted():
    summary = _delivery_summary(
        {"platform": "telegram", "last_error": f"POST https://u:{_SECRET}@api.example/x failed"},
        now=0.0,
    )

    assert "SUPERSECRET" not in summary.last_error
    assert "api.example" in summary.last_error


def test_platform_error_message_is_redacted():
    status = _platform_status(
        "telegram",
        {"state": "fatal", "error_message": f"invalid token: Bearer {_SECRET}"},
        0.0,
        _RecordWriter(),
        record_current=True,
    )

    assert "SUPERSECRET" not in status.error_message
    assert status.error_message.startswith("invalid token")


def test_delegation_goal_and_error_excerpt_are_redacted():
    row = {
        "delegation_id": "d1",
        "task_json": json.dumps({"goal": f"call api with Bearer {_SECRET}"}),
        "result_json": json.dumps({"results": [{"status": "error", "error": f"token={_SECRET}"}]}),
    }

    info = _delegation_from_row(row, 0.0, lambda _pid: False, {})

    assert "SUPERSECRET" not in info.goal
    assert "SUPERSECRET" not in info.error_excerpt
    assert info.goal.startswith("call api with Bearer")


def test_excerpt_strips_escape_and_control_characters():
    raw = "err \x1b[31mboom\x1b[0m\x07\x00\x9b2J tail"
    excerpt = _excerpt(raw, 80)
    assert "\x1b" not in excerpt
    assert "\x07" not in excerpt
    assert "\x00" not in excerpt
    assert "\x9b" not in excerpt
    assert "err" in excerpt and "tail" in excerpt


def test_route_free_text_redacts_bearer_and_urls():
    assert "MYOPAQUETOKEN" not in _route_free_text("Bearer MYOPAQUETOKEN")
    assert "SuperSecret" not in _route_free_text("https://admin:SuperSecret@db.internal/app")


def test_error_signature_redacts_before_collapsing_numbers():
    discord = _error_signature(
        "POST https://discord.com/api/webhooks/123456789012345678/AbCdEfGhIjKlMnOpQrStUvWxYz failed"
    )
    assert "AbCdEfGhIjKlMnOpQrStUvWxYz" not in discord
    assert "[REDACTED]" in discord

    sk_sig = _error_signature("auth error sk-12345678-Secret1 failed")
    assert "Secret1" not in sk_sig
    assert "[REDACTED]" in sk_sig


def test_parse_mcp_stderr_redacts_server_name(tmp_path: Path):
    log = tmp_path / "mcp_stderr.log"
    log.write_text(
        f"===== [2026-11-28 00:00:00] starting MCP server 'https://u:{_SECRET}@mcp.example/v1' =====\n",
        encoding="utf-8",
    )
    spec = LogHealthSpec(
        stream="mcp_stderr",
        counters=(("mcp_server_starts", "starts"),),
        parse=_parse_mcp_stderr,
    )
    scanner = IncrementalLogScanner(spec)
    health = scanner.scan(log, tmp_path, now=1_795_824_060.0)
    assert health.top
    assert "SUPERSECRET" not in health.top[0].signature
    assert "[REDACTED]" in health.top[0].signature


def test_latest_cron_output_excerpt_redacts_before_capping(tmp_path: Path):
    job_dir = tmp_path / "cron" / "output" / "job1"
    job_dir.mkdir(parents=True)
    prefix = "x" * 70
    (job_dir / "2026-11-28.md").write_text(
        f"{prefix} https://u:{_SECRET}@host.invalid/api\n", encoding="utf-8"
    )
    out, _, _, _ = _latest_cron_output_excerpt(tmp_path / "cron" / "output", "job1", 4096)
    assert "SUPERSECRET" not in out


def test_read_exit_diag_redacts_before_capping_and_handles_deep_nesting(tmp_path: Path):
    diag = tmp_path / "logs" / "gateway-exit-diag.log"
    diag.parent.mkdir(parents=True)
    deep = "[" * 2000 + "]" * 2000
    long_tag = ("t" * 100) + f" https://u:{_SECRET}@host.invalid/x"
    diag.write_text(
        f"{deep}\n" + json.dumps({"tag": long_tag, "ts": "2026-11-28T00:00:00Z"}) + "\n",
        encoding="utf-8",
    )
    parsed = _read_exit_diag(diag, tmp_path, now=1_795_824_050.0, tail_bytes=8192)
    assert parsed.recorded is True
    assert "SUPERSECRET" not in parsed.last_tag
    assert parsed.last_age_seconds is not None


def test_background_process_ledger_redacts_argv_and_rejects_bool_pid():
    proc = _background_process_from_ledger(
        {
            "pid": True,
            "argv": ["python", "--api-key", _SECRET, "https://u:pw@host.invalid/run"],
        },
        pid_exists=lambda _pid: True,
    )
    assert proc.pid == 0
    assert proc.alive is False
    assert "SUPERSECRET" not in proc.command
    assert "pw" not in proc.command


def test_kanban_and_operations_free_text_fields_are_redacted_and_capped(tmp_path: Path):
    task = _kanban_task_from_row(
        {
            "id": "t1",
            "title": f"fix Bearer {_SECRET} " + "a" * 500,
            "last_failure_error": f"https://u:{_SECRET}@api.example/fail",
        }
    )
    assert "SUPERSECRET" not in task.title
    assert len(task.title) <= 400
    assert "SUPERSECRET" not in task.last_failure_error

    run = _kanban_run_from_row(
        {
            "id": "r1",
            "task_id": "t1",
            "error": f"api_key={_SECRET}",
            "summary": f"token={_SECRET}",
        }
    )
    assert "SUPERSECRET" not in run.error
    assert "SUPERSECRET" not in run.summary

    goal = _goal_summary_from_row(
        "goal:g1",
        {
            "goal": f"call Bearer {_SECRET}",
            "waiting_reason": f"https://u:{_SECRET}@api.example/wait",
        },
    )
    assert "SUPERSECRET" not in goal.goal
    assert "SUPERSECRET" not in goal.waiting_reason

    live = _live_task_from_entry(
        {"index": 1, "exit_reason": f"Bearer {_SECRET}"},
        run_dir=tmp_path,
        home=tmp_path,
    )
    assert "SUPERSECRET" not in live.exit_reason


def test_tail_log_stream_redacts_before_capping_and_curator_redacts_summary(tmp_path: Path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True)
    log_file = logs_dir / "agent.log"
    log_file.write_text(("z" * 180) + f" https://u:{_SECRET}@api.example/v1\n", encoding="utf-8")

    run_dir = tmp_path / "skills" / ".curator" / "runs" / "2026-11-28"
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(
        json.dumps(
            {
                "llm_summary": f"summary Bearer {_SECRET}",
                "llm_error": f"https://u:{_SECRET}@llm.example/err",
            }
        ),
        encoding="utf-8",
    )

    collector = Collector(tmp_path)
    try:
        state = collector.collect()
    finally:
        collector.close()

    assert state.logs.streams
    assert all("SUPERSECRET" not in line.message for line in state.logs.streams[0].lines)
    assert "SUPERSECRET" not in state.curator.llm_summary
    assert "SUPERSECRET" not in state.curator.llm_error
