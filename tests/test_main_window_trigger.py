"""Trigger health on the Ready screen: evdev, Qt-key fallback, device lost."""
from __future__ import annotations

import sqlite3
from unittest import mock

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel

from hallofframe.ui import styles
from hallofframe.ui.state import AppState
from hallofframe.ui.widgets import KeyCap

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


def _start_race(env) -> None:
    env.win.evdev_active = True
    env.win._arm_start()
    env.win.on_evdev_start(1000.0)
    assert env.win._last_state is AppState.RECORDING


def _trigger_banners(env) -> list:
    env.app.processEvents()
    env.app.sendPostedEvents(None, QEvent.DeferredDelete)
    lay = env.win.banner_host.lay
    found = [lay.itemAt(i).widget() for i in range(lay.count())]
    return [b for b in found
            if any("Trigger device lost" in lbl.text()
                   for lbl in b.findChildren(QLabel))]


def test_trigger_lost_fails_check_and_banner_survives_render(env):
    env.win.evdev_active = True
    env.win.on_trigger_lost("No such device")
    assert _shown_check(env)[0] == "✗"
    assert env.win._trigger_check()["accent"] == styles.RED
    env.win.roster_view.render()
    env.win.on_trigger_lost("No such device")   # a repeat does not stack
    assert len(_trigger_banners(env)) == 1


@pytest.mark.parametrize("evdev_active", [True, False])
def test_trigger_lost_does_not_enable_qt_timing(env, evdev_active):
    env.win.evdev_active = evdev_active
    env.win.on_trigger_lost("No such device")
    env.win._arm_start()
    QTest.keyClick(env.win, Qt.Key_Return)
    env.win._armed_start_clicked()
    assert not env.controller.running
    env.win.on_evdev_start(1000.0)
    env.controller.record_crossing = mock.Mock()
    QTest.keyClick(env.win, Qt.Key_Space)
    env.controller.record_crossing.assert_not_called()


@pytest.mark.parametrize("end_device", [True, False])
def test_race_can_be_ended_after_trigger_lost(env, end_device):
    env.win.end_evdev_active = end_device
    _start_race(env)
    env.win.on_trigger_lost("No such device")
    (banner,) = _trigger_banners(env)
    assert banner.isVisible()
    assert env.win._last_state is AppState.RECORDING
    QTest.keyClick(env.win, Qt.Key_F12)
    assert not env.controller.running
    assert env.win._last_state is AppState.RACE_OVER
    assert banner.isVisible()


def test_end_device_lost_returns_f12_to_qt_without_a_timing_alarm(env):
    env.win.end_evdev_active = True
    _start_race(env)
    env.win.on_end_device_lost("No such device")
    assert _trigger_banners(env) == []
    assert env.win.trigger_lost is None
    QTest.keyClick(env.win, Qt.Key_F12)
    assert not env.controller.running


def test_database_error_at_start_disarms_and_is_shown(env):
    env.win.evdev_active = True
    env.win._arm_start()
    env.storage.create_race = mock.Mock(side_effect=sqlite3.OperationalError("disk full"))
    env.win._show_toast = mock.Mock()
    env.win.on_evdev_start(1000.0)
    assert "disk full" in env.win._show_toast.call_args[0][0]
    assert not env.controller.running
    assert env.win._last_state is not AppState.ARMED


def test_end_cap_click_works_with_an_end_listener(env):
    env.win.end_evdev_active = True
    _start_race(env)
    QTest.keyClick(env.win, Qt.Key_F12)   # its evdev twin does this one
    assert env.controller.running
    env.app.processEvents()
    (cap,) = [c for c in env.win.keybar.findChildren(KeyCap)
              if c.isVisible() and "End race" in c.text()]
    QTest.mouseClick(cap, Qt.LeftButton)
    assert not env.controller.running
