"""Calibrate dialog: evdev presses route to the open dialog (sheet 23, adapted)."""
from __future__ import annotations

from unittest import mock

import pytest

pytest.importorskip("PySide6")

from hallofframe.ui.calibration_dialog import CalibrationDialog
from hallofframe.ui.state import AppState

pytestmark = pytest.mark.qt


@pytest.fixture
def win(main_window_env):
    return main_window_env(
        show=True,
        timing={"viewing_mode": "screen", "image_mode": "off"},
        trigger={"device_path": "", "grab_device": False},
        scratchpad={"enabled": False}).win


def test_evdev_press_routed_to_dialog(qapp, win):
    win.evdev_active = True
    win.controller.record_crossing = mock.Mock()
    win._calibrate()
    qapp.processEvents()
    dlg = win.findChild(CalibrationDialog)
    assert dlg is not None
    pressed = []
    dlg.reaction.on_press = pressed.append
    win.on_evdev_crossing(5.0, 57)
    win.on_evdev_start(6.0)
    assert pressed == [5.0, 6.0]
    win.controller.record_crossing.assert_not_called()


def test_hook_cleared_on_close(qapp, win):
    win._calibrate()
    qapp.processEvents()
    assert win.press_hook is not None
    dlg = win.findChild(CalibrationDialog)
    dlg.close()
    qapp.processEvents()
    assert win.press_hook is None
    win.controller.record_crossing = mock.Mock()
    win.on_evdev_crossing(5.0, 57)
    win.controller.record_crossing.assert_called_once()


def test_calibrate_refused_during_race(qapp, win):
    win._last_state = AppState.RECORDING
    win._calibrate()
    qapp.processEvents()
    assert win.findChild(CalibrationDialog) is None
    assert win.press_hook is None


def test_hook_bypassed_while_armed(qapp, win):
    hook = mock.Mock()
    win.press_hook = hook
    win.controller.start_race = mock.Mock()
    win.session.arm()
    win.on_evdev_crossing(5.0, 57)
    hook.assert_not_called()
    win.controller.start_race.assert_called_once()


def test_dialog_evdev_flag(qapp, win):
    win.evdev_active = True
    win._calibrate()
    qapp.processEvents()
    dlg = win.findChild(CalibrationDialog)
    assert dlg is not None
    assert dlg.reaction.evdev is True
