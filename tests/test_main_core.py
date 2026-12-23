"""Headless wiring tests for ``hallofframe.main`` (no window is built)."""
from __future__ import annotations

import json
import threading
from unittest import mock

import pytest

pytest.importorskip("PySide6")

from hallofframe.log import start_logging
from hallofframe.main import build_core, shutdown, start_transport
from hallofframe.transport import TransportError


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


def test_transport_failure_is_shown_and_does_not_block_start():
    transport = mock.Mock()
    transport.check_device.side_effect = TransportError("No iPhone detected.")
    logger, shown = mock.Mock(), []
    start_transport(transport, logger, shown.append)
    assert shown == ["No iPhone detected."]
    logger.warning.assert_called_once()
    transport.start.assert_not_called()


def _parts():
    calls = mock.Mock()
    return calls, dict(controller=calls.controller,
                       listeners=[calls.button, None, calls.keyboard],
                       reader=calls.reader, transport=calls.transport,
                       logger=calls.logger, monitor_stop=threading.Event())


def test_shutdown_stops_every_part_and_the_logger_last():
    calls, parts = _parts()
    shutdown(**parts, extra=[calls.speech_cancel])
    assert parts["monitor_stop"].is_set()
    assert calls.mock_calls == [
        mock.call.speech_cancel(), mock.call.controller.stop(),
        mock.call.button.stop(), mock.call.keyboard.stop(),
        mock.call.reader.stop(), mock.call.transport.stop(),
        mock.call.logger.stop()]


def test_one_failing_shutdown_step_does_not_skip_the_rest():
    calls, parts = _parts()
    calls.speech_cancel.side_effect = RuntimeError("model busy")
    calls.reader.stop.side_effect = OSError("socket")
    shutdown(**parts, extra=[calls.speech_cancel])
    calls.controller.stop.assert_called_once()
    calls.transport.stop.assert_called_once()
    calls.logger.stop.assert_called_once()
    assert calls.logger.warning.call_count == 2


def test_wall_clock_of_a_press_ignores_the_time_spent_queued(monkeypatch):
    from hallofframe import controller as controller_mod
    monkeypatch.setattr(controller_mod.time, "time", lambda: 1000.0)
    monkeypatch.setattr(controller_mod.time, "monotonic", lambda: 50.0)
    assert controller_mod._wall_at(48.5) == 998.5
    assert controller_mod._wall_at(50.1) == 1000.0     # never in the future
    assert controller_mod._wall_at(-5000.0) == 1000.0  # not a press on this clock


def test_late_writer_does_not_move_a_crossings_wall_clock(controller, storage):
    import threading
    import time
    race = controller.start_race(time.monotonic())
    gate = threading.Event()
    controller.enqueue(lambda: gate.wait(5))
    controller.record_crossing(time.monotonic())
    pressed = time.time()
    time.sleep(0.3)
    gate.set()
    controller._queue.join()
    assert abs(storage.captures_for_race(race)[0]["t_press_wall"] - pressed) < 0.15
