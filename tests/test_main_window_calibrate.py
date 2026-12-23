"""Calibrate dialog: evdev presses route to the open dialog (sheet 23, adapted)."""
from __future__ import annotations

from unittest import mock

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QPushButton

from hallofframe.session import Phase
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


def test_only_one_dialog(qapp, win):
    win._calibrate()
    win._calibrate()
    qapp.processEvents()
    assert len(win.findChildren(CalibrationDialog)) == 1
    assert win.press_hook is not None


def test_hidden_dialog_is_not_reshown_over_a_run(qapp, win):
    win._calibrate()
    dlg = win.findChild(CalibrationDialog)
    dlg.hide()   # what a full-screen counter/stimulus run does
    win._calibrate()
    assert not dlg.isVisible()
    assert win.findChildren(CalibrationDialog) == [dlg]


def test_reopened_dialog_keeps_its_hook_when_the_old_one_is_destroyed(qapp, win):
    win._calibrate()
    win.findChild(CalibrationDialog).reject()
    assert win.press_hook is None
    win._calibrate()   # the first one's ``destroyed`` is still pending
    qapp.sendPostedEvents(None, QEvent.DeferredDelete)
    assert len(win.findChildren(CalibrationDialog)) == 1
    assert win.press_hook is not None


@pytest.mark.parametrize("route", ["accept", "reject", "close", "hidden_close",
                                   "delete"])
def test_arm_refused_until_dialog_closes(qapp, win, route):
    win._calibrate()
    qapp.processEvents()
    win._arm_start()
    assert win.session.phase is Phase.IDLE
    assert "calibration window" in win.toast._label.text()

    dlg = win.findChild(CalibrationDialog)
    if route == "hidden_close":
        dlg.hide()
        dlg.close()
    elif route == "delete":
        dlg.deleteLater()
    else:
        getattr(dlg, route)()
    qapp.processEvents()
    qapp.sendPostedEvents(None, QEvent.DeferredDelete)
    assert win.press_hook is None
    win._arm_start()
    assert win.session.phase is Phase.ARMED


def test_resume_refused_while_dialog_open(qapp, win):
    win._calibrate()
    win.controller.resume_race = mock.Mock()
    win._resume_race(1)
    win.controller.resume_race.assert_not_called()
    assert win.session.phase is Phase.IDLE


# --- real key events: these go through Qt's shortcut map, unlike sendEvent ---
def _key(qapp, widget, key):
    widget.activateWindow()
    qapp.processEvents()
    assert qapp.activeWindow() is widget.window()
    QTest.keyClick(widget, key)
    qapp.processEvents()


def test_esc_closes_the_dialog_then_works_in_the_window_again(qapp, win):
    win._calibrate()
    dlg = win.findChild(CalibrationDialog)
    _key(qapp, dlg, Qt.Key_Escape)
    assert win._cal_dialog is None
    win._arm_start()
    _key(qapp, win, Qt.Key_Escape)
    assert win.session.phase is Phase.IDLE


@pytest.mark.parametrize("key", [Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter])
def test_qt_fallback_press_reaches_the_stimulus_window(qapp, win, key):
    win._calibrate()
    win.controller.record_crossing = mock.Mock()
    dlg = win.findChild(CalibrationDialog)
    dlg.reaction.start()
    pressed = []
    dlg.reaction.stimulus.qt_press.connect(pressed.append)
    _key(qapp, dlg.reaction.stimulus, key)
    assert len(pressed) == 1
    win.controller.record_crossing.assert_not_called()
    dlg.reaction.abort()


def test_esc_aborts_the_stimulus_and_brings_the_dialog_back(qapp, win):
    win._calibrate()
    dlg = win.findChild(CalibrationDialog)
    dlg.reaction.start()
    assert not dlg.isVisible()
    _key(qapp, dlg.reaction.stimulus, Qt.Key_Escape)
    assert dlg.reaction.stimulus is None
    assert dlg.isVisible()
    assert win._cal_dialog is dlg


@pytest.mark.parametrize("route", ["accept", "reject", "close", "hidden_close"])
def test_shortcuts_restored_on_every_close_route(qapp, win, route):
    before = {k for k, sc in win._shortcuts.items() if sc.isEnabled()}
    win._calibrate()
    qapp.processEvents()
    during = {k for k, sc in win._shortcuts.items() if sc.isEnabled()}
    assert before - during == {"Esc", "SPACE", "Return", "Enter"}
    dlg = win.findChild(CalibrationDialog)
    if route == "hidden_close":
        dlg.hide()
    getattr(dlg, route.removeprefix("hidden_"))()
    win.activateWindow()
    win.setFocus()
    qapp.processEvents()
    qapp.sendPostedEvents(None, QEvent.DeferredDelete)
    assert {k for k, sc in win._shortcuts.items() if sc.isEnabled()} == before


def test_closing_the_window_ends_a_running_stimulus(qapp, win):
    win._calibrate()
    dlg = win.findChild(CalibrationDialog)
    dlg.reaction.start()
    stimulus = dlg.reaction.stimulus
    win.close()
    assert not stimulus.isVisible()
    assert win._cal_dialog is None


@pytest.mark.filterwarnings("ignore:libpyside")   # buttons with no slot
@pytest.mark.parametrize("key", [Qt.Key_Space, Qt.Key_Return])
def test_trigger_key_cannot_click_a_dialog_button(qapp, win, key):
    # The trigger is a HID keyboard and is not grabbed outside a race, so its
    # SPACE/ENTER also reaches the focused dialog.
    win.evdev_active = True
    win._calibrate()
    dlg = win.findChild(CalibrationDialog)
    clicked = []
    for btn in dlg.findChildren(QPushButton):
        btn.clicked.disconnect()
        btn.clicked.connect(lambda *_: clicked.append(1))
    _key(qapp, dlg, key)
    if qapp.focusWidget() is not None:
        _key(qapp, qapp.focusWidget(), key)
    assert clicked == []
