"""Headless wiring tests for ``hallofframe.main`` (no window is built)."""
from __future__ import annotations

import json

import pytest

pytest.importorskip("PySide6")

from hallofframe.log import start_logging
from hallofframe.main import build_core


def test_build_core_passes_the_logger_to_the_controller(data_root, config):
    cfg = config(transport={"enabled": False}, timing={"image_mode": "off"})
    logger = start_logging(data_root / "logs", race_id=None)
    core = build_core(cfg, logger)
    controller = core["controller"]
    try:
        controller.record_crossing(1.0)  # no race: a warning
        controller.start_race(1000.0, name="R")
        controller.record_crossing(1001.0)
        controller._queue.join()
    finally:
        controller.stop()
        core["storage"].close()
        logger.stop()
    lines = [json.loads(ln) for ln in logger.log_path.read_text().splitlines()]
    events = [ln["event"] for ln in lines if ln["component"] == "controller"]
    assert "warning" in events
    assert "capture" in events
