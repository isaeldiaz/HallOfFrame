"""Runs the transcriber (§13.3.4) on one background thread for the review screen.

Owned by the main window, not the screen: arming a race and quitting the app
must both be able to kill whisper-cli."""
from __future__ import annotations

import threading

from PySide6.QtCore import QObject, Signal


class Transcription(QObject):
    """One transcription at a time; the outcome arrives on the GUI thread."""

    finished = Signal(object)   # asr.TranscribeResult, after ``running`` is False
    _done = Signal(object)      # worker thread → GUI thread

    def __init__(self, transcriber, parent=None):
        super().__init__(parent)
        self._transcriber = transcriber
        self._thread: threading.Thread | None = None
        self._done.connect(self._on_done)

    @property
    def running(self) -> bool:
        return self._thread is not None

    def start(self, race_id: int) -> bool:
        """Begin transcribing; False when one is already running."""
        if self.running:
            return False
        # Transcriber.run never raises, so _done always arrives.
        self._thread = threading.Thread(
            target=lambda: self._done.emit(self._transcriber.run(race_id)),
            name="asr", daemon=True)
        self._thread.start()
        return True

    def cancel(self) -> None:
        if self.running:
            self._transcriber.cancel()

    def shutdown(self) -> None:
        """Kill a running transcription and wait briefly for its thread."""
        thread = self._thread
        if thread is not None:
            self._transcriber.cancel()
            thread.join(2.0)

    def _on_done(self, result) -> None:
        self._thread = None
        self.finished.emit(result)
