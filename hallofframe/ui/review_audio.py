"""Review audio (spec §13.3.4): the race waveform and per-crossing playback.

``ReviewAudio`` owns the :class:`AudioView`; the review screen places the view,
hands over the race and its captures, and forwards the selection and Play. All
positions are WAV seconds unless named ``span`` (seconds into the waveform).
"""
from __future__ import annotations

import wave

from PySide6.QtCore import QObject, Signal

from ..audio import RATE, clip_bounds, process_clip, read_clip, wav_duration_s
from .audio_view import AudioView
from .clip_player import ClipPlayer

# What reading a truncated, corrupt or vanished WAV raises.
_READ_ERRORS = (OSError, EOFError, wave.Error)
_UNREADABLE = "Audio recording unreadable"


def press_elapsed(race, cap) -> float | None:
    """The crossing's raw press elapsed, boot-independent.

    After a reconstructed resume the race's monotonic origin is on a new boot's
    clock, so the wall-clock pair is used instead (N4). Both rows must come from
    the same load: ``set_start_time`` shifts their wall clocks together."""
    if race is None:
        return None
    if race["t0_reconstructed"] and race["t0_wall"] is not None:
        return cap["t_press_wall"] - race["t0_wall"]
    if race["t0_monotonic"] is None:
        return None
    return cap["t_press"] - race["t0_monotonic"]


class ReviewAudio(QObject):
    """The loaded race's recording: fixed waveform, marks, clips, playback."""

    notify = Signal(str)  # one-line operator message

    def __init__(self, config, data_root, parent=None, logger=None):
        super().__init__(parent)
        self._logger = logger
        self._config = config
        self._data_root = data_root
        self._race = None
        self._path = None
        self._offset = None
        self._captures: list[dict] = []
        self._cap: dict | None = None
        # The processed clip used for playback, so playback can start at a point
        # inside it without re-reading the WAV. Dropped when the selection
        # changes (a clip of another crossing must never be replayed).
        self._clip: dict | None = None
        # The fixed waveform: the WAV seconds spanning the first to the last
        # crossing. Built once per race; the selection only moves the red mark.
        self._span_start: float | None = None
        self._span_dur = 0.0
        self._wave_key: tuple | None = None
        self.view = AudioView()
        self.view.seek_requested.connect(self._seek)
        self._player = ClipPlayer(200, parent=self)
        self._player.error.connect(self.notify)
        self._player.stopped.connect(self.view.stop_playhead)

    @property
    def _voice(self) -> dict:
        return self._config.section("voice")

    @property
    def has_audio(self) -> bool:
        """True when the loaded race has a recording on disk."""
        return self._path is not None

    def load(self, race, captures: list[dict]) -> None:
        """Show *race* (a DB row, or None); nothing is selected afterwards."""
        self._race = race
        self._captures = captures
        self._offset = race["audio_t0_offset_s"] if race else None
        self._path = None
        if race is not None and race["audio_path"]:
            candidate = self._data_root / race["audio_path"]
            if candidate.exists():
                self._path = candidate
        self.select(None)
        self._load_waveform()

    def select(self, cap: dict | None) -> None:
        """Make *cap* the crossing that Play plays; stops any playback."""
        self._clip = None
        self.stop()
        self._cap = cap
        if self._span_start is not None:
            self.view.set_press(self._selected_press())

    def _unreadable(self, exc: Exception) -> None:
        self.notify.emit(_UNREADABLE)
        if self._logger is not None:
            self._logger.warning("audio", "unreadable", path=str(self._path),
                                 reason=f"{type(exc).__name__}: {exc}")

    # --- waveform ---------------------------------------------------------
    def _press_wav(self, cap: dict) -> float | None:
        """The crossing's press in WAV seconds (None when it has no usable audio)."""
        if cap.get("t0_reconstructed"):
            return None
        elapsed = press_elapsed(self._race, cap)
        if elapsed is None or self._offset is None:
            return None
        return elapsed - self._offset

    def _compute_span(self) -> tuple[float, float] | None:
        """(start, dur) in WAV seconds from the first to the last crossing press.

        Padded by the play window so every crossing's clip is inside the span,
        then clamped to the recording. Deleted crossings are included so
        deleting a row never shifts the waveform."""
        if self._path is None:
            return None
        presses = [p for p in (self._press_wav(c) for c in self._captures)
                   if p is not None]
        if not presses:
            return None
        try:
            total_s = wav_duration_s(self._path)
        except _READ_ERRORS as exc:
            self._unreadable(exc)
            return None
        lo = max(0.0, min(presses) - float(self._voice["play_before_s"]))
        hi = min(total_s, max(presses) + float(self._voice["play_after_s"]))
        if hi <= lo:
            return None
        return (lo, hi - lo)

    def _load_waveform(self) -> None:
        """Build the fixed first→last-crossing envelope for the loaded race.

        The audio is read only when the span changes, so cloning or reloading
        leaves the waveform untouched and only rebuilds the tick marks."""
        span = self._compute_span() if bool(self._voice["enabled"]) else None
        if span is None:
            self._clear_waveform()
            return
        start_s, dur_s = span
        key = (self._race["id"], round(start_s, 3), round(dur_s, 3))
        if key != self._wave_key:
            try:
                pcm = read_clip(self._path, start_s, dur_s)
            except _READ_ERRORS as exc:
                self._unreadable(exc)
                self._clear_waveform()
                return
            self._span_start = start_s
            self._span_dur = dur_s
            self._wave_key = key
            self.view.set_waveform(pcm, dur_s)
        # Every crossing (live or deleted) with audio gets an amber tick, so the
        # tick set never changes; select() moves only the red mark on top.
        ticks = [p for p in (self._press_in_span(c) for c in self._captures)
                 if p is not None and 0.0 <= p <= self._span_dur]
        self.view.set_marks(self._selected_press(), ticks)

    def _clear_waveform(self) -> None:
        self._span_start = None
        self._span_dur = 0.0
        self._wave_key = None
        self.view.clear()

    def _press_in_span(self, cap: dict) -> float | None:
        """The crossing's press in span seconds, or None when it has no audio."""
        p = self._press_wav(cap)
        if p is None or self._span_start is None:
            return None
        return p - self._span_start

    def _selected_press(self) -> float | None:
        """The selected crossing's press in span seconds, clamped to the span.

        A crossing whose recording started late can sit before the span; the
        red mark is pinned to the edge rather than drawn off-canvas."""
        p = self._press_in_span(self._cap) if self._cap is not None else None
        if p is None:
            return None
        return min(max(p, 0.0), self._span_dur)

    # --- playback ---------------------------------------------------------
    def play(self) -> None:
        """Play [press − play_before_s, press + play_after_s] of the selection."""
        if not bool(self._voice["enabled"]):
            return
        if self._build_clip() is None:
            self.stop()
            return
        self._play_from(0.0)

    def stop(self) -> None:
        """Stop any clip still playing."""
        self._player.stop()

    def _build_clip(self) -> dict | None:
        """Read and filter the selected crossing's clip; cache it for playback.

        Returns the clip, or None after emitting a toast."""
        cap = self._cap
        if cap is None:
            return None
        if self._path is None or self._offset is None:  # `is None`: 0.0 is valid
            self.notify.emit("No audio recording for this race")
            return None
        if cap.get("t0_reconstructed"):
            self.notify.emit("No audio for crossings recorded after a restart")
            return None
        elapsed = press_elapsed(self._race, cap)
        if elapsed is None:
            self.notify.emit("No audio recording for this race")
            return None
        try:
            total_s = wav_duration_s(self._path)
        except _READ_ERRORS as exc:
            self._unreadable(exc)
            return None
        bounds = clip_bounds(elapsed, 0.0, self._offset,
                             float(self._voice["play_before_s"]),
                             float(self._voice["play_after_s"]),
                             total_s)
        if bounds is None:
            self.notify.emit("Crossing is outside the recording")
            return None
        try:
            return self._read_clip(*bounds, elapsed - self._offset)
        except _READ_ERRORS as exc:
            self._unreadable(exc)
            return None

    def _build_free_clip(self, start_wav: float) -> dict | None:
        """Read and filter a clip starting at an arbitrary WAV time (a click).

        A crossing press inside the window is muted like a clip's own press, so
        clicking the red mark never replays the button click."""
        if self._path is None:
            return None
        try:
            total_s = wav_duration_s(self._path)
        except _READ_ERRORS as exc:
            self._unreadable(exc)
            return None
        start_s = max(0.0, min(start_wav, total_s))
        dur_s = float(self._voice["play_before_s"]) + float(self._voice["play_after_s"])
        end_s = min(total_s, start_s + dur_s)
        if end_s <= start_s:
            return None
        inside = [p for p in (self._press_wav(c) for c in self._captures)
                  if p is not None and start_s <= p <= end_s]
        press = min(inside, key=lambda p: abs(p - start_s)) if inside else None
        try:
            return self._read_clip(start_s, end_s - start_s, press)
        except _READ_ERRORS as exc:
            self._unreadable(exc)
            return None

    def _read_clip(self, start_s: float, dur_s: float,
                   press: float | None) -> dict:
        """Read, mute around *press*, filter and cache one clip.

        The clip is ``pcm`` bytes, ``dur_s`` and ``start_wav``."""
        pcm = read_clip(self._path, start_s, dur_s)
        mute = None
        mute_ms = float(self._voice["press_mute_ms"])
        if mute_ms > 0 and press is not None:
            half = mute_ms / 2000.0
            mute = (press - start_s - half, press - start_s + half)
        pcm = process_clip(pcm, gain_db=float(self._voice["gain_db"]),
                           highpass_hz=float(self._voice["highpass_hz"]), mute=mute)
        self._clip = {"pcm": pcm, "dur_s": dur_s, "start_wav": start_s}
        return self._clip

    def _play_from(self, offset_s: float) -> None:
        """Play the cached clip from ``offset_s`` seconds into it."""
        clip = self._clip
        if clip is None:
            return
        # Clamp to the actual PCM, not just dur_s: read_clip rounds the frame
        # count, so a click on the last pixel can land exactly on the end.
        max_s = len(clip["pcm"]) / (2 * RATE)
        offset_s = max(0.0, min(offset_s, max_s))
        pcm = clip["pcm"]
        if offset_s > 0.0:
            pcm = pcm[round(offset_s * RATE) * 2:]
        self.stop()
        if not pcm:
            return
        if not self._player.play(pcm, str(self._voice["output"])):
            return
        if self._span_start is not None:
            span_s = (clip["start_wav"] - self._span_start) + offset_s
            self.view.set_play_start(max(0.0, span_s))

    def _seek(self, span_s: float) -> None:
        """Waveform clicked: replay the recording from that point in the span."""
        if not bool(self._voice["enabled"]):
            return
        if self._span_start is None:
            return
        wav_t = self._span_start + max(0.0, span_s)
        clip = self._clip
        if clip is not None:
            rel = wav_t - clip["start_wav"]
            if 0.0 <= rel <= clip["dur_s"]:
                self._play_from(rel)
                return
        if self._build_free_clip(wav_t) is None:
            self.stop()
            return
        self._play_from(0.0)
