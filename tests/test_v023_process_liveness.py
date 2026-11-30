from __future__ import annotations

import json
import os
import select
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from hermesd.collector import Collector
from tests.test_collector_api_runs import create_runs_db, insert_reservation


@pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="POSIX process state")
def test_exited_unreaped_process_is_not_a_live_gateway_or_api_owner(hermes_home: Path) -> None:
    start = 1_800_000_000.0
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
    ) as child:
        pid = child.pid
        (hermes_home / "gateway_state.json").write_text(
            json.dumps({"pid": pid, "gateway_state": "running", "start_time": int(start * 100)}),
            encoding="utf-8",
        )
        with closing(sqlite3.connect(hermes_home / "runs_idempotency.db")) as db, db:
            create_runs_db(db)
            insert_reservation(db, "fixture", owner_pid=pid, owner_started=int(start * 100))

        with closing(
            Collector(
                hermes_home,
                clock=lambda: start + 60,
                process_start_times=lambda pids: dict.fromkeys(pids, start),
            )
        ) as collector:
            live = collector.collect()
            assert live.gateway.running
            assert live.operations.api_runs.reservations[0].owner_alive

            assert child.stdin is not None
            if sys.platform == "darwin":
                with closing(select.kqueue()) as queue:
                    event = select.kevent(
                        pid, filter=select.KQ_FILTER_PROC, fflags=select.KQ_NOTE_EXIT
                    )
                    queue.control([event], 0)
                    child.stdin.close()
                    assert queue.control(None, 1, 5), "child did not exit"
            else:
                child.stdin.close()
                deadline = time.monotonic() + 5
                while True:
                    child_exit = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
                    if child_exit is not None and child_exit.si_pid == pid:
                        break
                    assert time.monotonic() < deadline, "child did not exit"
                    time.sleep(0.01)

            exited = collector.collect()
            assert (
                exited.gateway.running,
                exited.operations.api_runs.reservations[0].owner_alive,
            ) == (
                False,
                False,
            )
