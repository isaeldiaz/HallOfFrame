"""Export HTML (D): refused around a race, write errors toasted."""
from __future__ import annotations

from unittest import mock

import pytest

pytest.importorskip("PySide6")

pytestmark = pytest.mark.qt

EXPORT = "hallofframe.ui.main_window.export_all_html"


@pytest.fixture
def win(main_window_env):
    return main_window_env(alive=True, trigger={"device_path": ""}).win


def test_export_refused_while_armed_and_recording(win):
    with mock.patch(EXPORT) as export:
        win._arm_start()
        win._export_html()
        win.on_evdev_start(1000.0)
        win.toast.dismiss()
        win._export_html()
        assert "Can't export" in win.toast._label.text()
        export.assert_not_called()
        win._end_race()
        win._export_html()
        export.assert_called_once()


def test_export_write_error_is_toasted(win):
    with mock.patch(EXPORT, side_effect=OSError("No space left on device")):
        win._export_html()
    assert "No space left on device" in win.toast._label.text()


def test_export_writes_the_file(win):
    win._export_html()
    assert len(list(win.config.data_root.glob("export_*.html"))) == 1
