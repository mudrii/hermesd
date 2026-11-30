from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermesd.collector import Collector


@pytest.mark.parametrize(
    ("content", "failures"),
    [(None, 0), ("", 1), ("\ufeff  \n", 1), ("4\n", 4), ("legacy-marker", 1)],
)
def test_memory_provider_failure_stamp_matches_agent_legacy_count(
    hermes_home: Path, content: str | None, failures: int
) -> None:
    (hermes_home / "config.yaml").write_text("memory:\n  provider: honcho\n")
    marker = hermes_home / "cache" / "left-core-honcho.failed"
    if content is not None:
        marker.parent.mkdir()
        marker.write_text(content, encoding="utf-8")

    collector = Collector(hermes_home)
    try:
        assert collector.collect().memory.provider_migration_failures == failures
    finally:
        collector.close()


def test_memory_provider_uses_the_disable_list_when_update_metadata_remains(
    hermes_home: Path,
) -> None:
    path = hermes_home / "config.yaml"
    plugins = {"disabled_by_update": {"honcho": {"enabled": True, "reason": "prior update"}}}
    config = {"memory": {"provider": "honcho"}, "plugins": plugins}
    path.write_text(json.dumps(config))

    collector = Collector(hermes_home)
    try:
        assert not collector.collect().memory.provider_disabled
        config["plugins"] = {**plugins, "disabled": ["memory/honcho"]}
        path.write_text(json.dumps(config))
        assert collector.collect().memory.provider_disabled
    finally:
        collector.close()
