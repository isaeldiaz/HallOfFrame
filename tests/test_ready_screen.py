"""Ready screen widget behaviour."""
from __future__ import annotations

from unittest import mock

import pytest

pytest.importorskip("PySide6")

from hallofframe.ui.ready_screen import ReadyScreen

pytestmark = pytest.mark.qt


def test_duplicates_chip_fires_once_after_many_renders(qapp, buffer):
    screen = ReadyScreen(buffer)
    callback = mock.Mock()
    for _ in range(3):
        screen.set_roster("races.csv", 4, "10:00", duplicates=1,
                          dup_callback=callback)
    screen.roster_dup.clicked.emit()
    callback.assert_called_once_with()
