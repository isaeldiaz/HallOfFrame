"""Trigger health on the Ready screen: evdev, Qt-key fallback, device lost."""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QLabel

from hallofframe.ui import styles

pytestmark = pytest.mark.qt

DEVICE = "/dev/input/event-test"


def _shown_check(env) -> tuple[str, str]:
    """(mark, detail) of the trigger row as rendered, not as computed."""
    env.app.sendPostedEvents(None, QEvent.DeferredDelete)
    for row in env.win.ready._checks_host.children():
        texts = [lbl.text() for lbl in row.findChildren(QLabel)]
        if "Trigger device" in texts:
            return texts[0], texts[2]
    raise AssertionError("no trigger row on the Ready screen")


@pytest.fixture
def env(main_window_env):
    return main_window_env(
        show=True, alive=True,
        timing={"viewing_mode": "screen", "image_mode": "off"},
        trigger={"device_path": DEVICE, "end_keycodes": [88]})


def test_check_reports_qt_fallback_when_device_did_not_open(env):
    # device_path is configured, but main.py built no listener.
    mark, detail = _shown_check(env)
    assert mark == "!"
    assert detail == "device not opened · Qt keys, degraded timing"
    assert env.win._trigger_check()["accent"] == styles.AMBER


def test_check_reports_qt_fallback_without_device_path(main_window_env):
    env = main_window_env(alive=True, trigger={"device_path": ""})
    mark, detail = _shown_check(env)
    assert mark == "!"
    assert detail == "no device set · Qt keys, degraded timing"


def test_check_turns_green_when_main_assigns_evdev_active(env):
    env.win.evdev_active = True   # after construction, as main.py does
    assert _shown_check(env) == ("✓", DEVICE)
    assert env.win._trigger_check()["accent"] == styles.GREEN
