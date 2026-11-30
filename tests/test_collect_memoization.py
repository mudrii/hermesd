"""Per-refresh work that is pure in its inputs is memoized without changing results."""

from __future__ import annotations

import os
from pathlib import Path

from hermesd.collect import common, cron


def test_cron_epoch_udf_memo_matches_the_parser():
    for value in ("2026-09-23T10:00:00Z", "2026-09-23 10:00:00.5+02:00", "junk", None, 5):
        assert cron._memo_iso_to_epoch(value) == common._iso_to_epoch(value)


def test_path_confinement_notices_a_retargeted_home_symlink(tmp_path: Path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    for target in (first, second):
        (target / "logs").mkdir(parents=True)
    home = tmp_path / "home"
    home.symlink_to(first)

    assert common._path_resolves_under(first / "logs", home)

    home.unlink()
    os.symlink(second, home)

    assert common._path_resolves_under(second / "logs", home)
    assert not common._path_resolves_under(first / "logs", home)
