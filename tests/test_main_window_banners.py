"""Banners shared by the roster, the resume prompt and the trigger-lost notice."""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QLabel

from hallofframe.session import Phase
from hallofframe.ui.state import AppState

pytestmark = pytest.mark.qt


def _headlines(env) -> list[str]:
    env.app.sendPostedEvents(None, QEvent.DeferredDelete)
    lay = env.win.banner_host.lay
    return [lay.itemAt(i).widget().findChildren(QLabel)[0].text()
            for i in range(lay.count())]


@pytest.fixture
def env(main_window_env, data_root):
    # A missing roster always renders exactly one banner of the roster's own.
    return main_window_env(show=True, alive=True,
                           races={"csv_path": str(data_root / "missing.csv")},
                           trigger={"device_path": ""})


def test_resume_banner_survives_roster_render(env):
    env.win.offer_resume(7)
    env.win.roster_view.render()
    env.win.roster_view.render()
    heads = _headlines(env)
    assert len(heads) == 2
    assert sum("Race 7 was not ended" in h for h in heads) == 1

    # Starting a race clears the offer; it used to raise on a deleted widget.
    env.win._arm_start()
    env.win.on_evdev_start(1000.0)
    assert env.win.session.phase is Phase.RECORDING
    assert env.win._last_state is AppState.RECORDING
    assert not any("was not ended" in h for h in _headlines(env))
