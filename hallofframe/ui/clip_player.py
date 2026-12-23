"""One clip player at a time (aplay), polled from the GUI thread."""
from __future__ import annotations

from PySide6.QtCore import QObject, QTimer, Signal

from ..audio import play_clip, player_error


class ClipPlayer(QObject):
    """Owns the player process: starting a clip kills the previous one."""

    error = Signal(str)   # one line: the player is missing or exited with an error
    stopped = Signal()    # playback ended, on its own or by stop()

    def __init__(self, poll_ms: int, *, play=None, parent=None):
        super().__init__(parent)
        self._play_fn = play
        self._proc = None
        self._timer = QTimer(self)
        self._timer.setInterval(poll_ms)
        self._timer.timeout.connect(self._poll)

    def play(self, pcm: bytes, device: str) -> bool:
        """Play *pcm* on *device*; False (after ``error``) without a player."""
        self.stop()
        self._proc = (self._play_fn or play_clip)(pcm, device=device)
        if self._proc is None:
            self.error.emit("aplay not available — install alsa-utils")
            return False
        self._timer.start()
        return True

    def stop(self) -> None:
        """Kill the clip still playing, if any."""
        proc = self._release()
        if proc is None:
            return
        if proc.poll() is None:
            proc.kill()
        self._close_pipes(proc)
        self.stopped.emit()

    def _poll(self) -> None:
        """Surface a player that exited with an error (wrong device, card busy)."""
        if self._proc is None or self._proc.poll() is None:
            return
        proc = self._release()
        error = player_error(proc)
        self._close_pipes(proc)
        self.stopped.emit()
        if error:
            self.error.emit(error)

    def _release(self):
        self._timer.stop()
        proc, self._proc = self._proc, None
        return proc

    @staticmethod
    def _close_pipes(proc) -> None:
        for pipe in (proc.stdin, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except (OSError, ValueError):
                    pass
