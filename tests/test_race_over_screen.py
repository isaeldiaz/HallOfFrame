"""Race-over summary."""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from hallofframe.render import format_elapsed
from hallofframe.ui.misc_screens import RaceOverScreen

pytestmark = pytest.mark.qt


def test_first_and_last_follow_finish_time_not_sequence(qapp):
    screen = RaceOverScreen()
    screen.set_summary([
        {"sequence": seq, "elapsed_s": t, "image_flag": "ok",
         "debounce_suspect": 0}
        for seq, t in ((1, 61.0), (2, 75.5), (3, 58.25), (4, 70.0))])
    assert screen._stats["First"].text() == format_elapsed(58.25)
    assert screen._stats["Last"].text() == format_elapsed(75.5)
