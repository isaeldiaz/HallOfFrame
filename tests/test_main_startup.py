"""``main()`` wires every part together and shuts down cleanly (no hardware)."""
from __future__ import annotations

import json

import pytest

pytest.importorskip("PySide6")

from hallofframe import main as main_mod

pytestmark = pytest.mark.qt


class _Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)


class _App:
    """Stands in for QApplication: the session-wide one already exists."""

    def __init__(self, *_args):
        self.aboutToQuit = _Signal()

    def setStyleSheet(self, _css):  # noqa: N802
        pass

    def exec(self):
        for slot in self.aboutToQuit.slots:
            slot()
        return 0


def test_main_starts_and_shuts_down(tmp_path, qapp, monkeypatch):
    from PySide6 import QtWidgets
    from hallofframe.ui.main_window import MainWindow

    windows = []
    init = MainWindow.__init__

    def _record(self, *args, **kwargs):
        init(self, *args, **kwargs)
        windows.append(self)

    monkeypatch.setattr(MainWindow, "__init__", _record)
    monkeypatch.setattr(QtWidgets, "QApplication", _App)
    root = (tmp_path / "data").as_posix()
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'[paths]\ndata_root = "{root}"\n'
                   '[transport]\nenabled = false\n'
                   '[stream]\nurl = "http://127.0.0.1:9/none"\n'
                   '[voice]\nenabled = false\n', encoding="utf-8")
    try:
        assert main_mod.main([str(cfg)]) == 0
    finally:
        for win in windows:
            win.status_timer.stop()
            win.close()
            win.deleteLater()
    log, = (tmp_path / "data" / "logs").glob("*.jsonl")
    events = [json.loads(line)["event"] for line in log.read_text().splitlines()]
    assert "start" in events
    assert "shutdown_step_failed" not in events
