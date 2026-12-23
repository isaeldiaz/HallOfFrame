"""Review state (REDESIGN-PLAN §6, mockup state 5).

Full-screen, not a dialog. Selected crossing's photo large on the left with a
frame scrubber underneath (discrete ticks labelled by offset ms); the crossing
list with an inline bow field per row on the right. ``↑/↓`` select a crossing,
``Shift+←/→`` step frames, ``Tab`` saves the selected frame as the crossing's
primary photo and focuses its bow field so the bow can be typed in the same
view, then ``Enter``/``Tab`` in the field commits the bow and moves to the next
crossing. ``Del`` soft-deletes the selected row, ``Shift+Del`` restores the
selected row, and ``U`` undoes deletions newest-first (the whole history, one
press each). ``Ins`` or ``Shift+D`` clones the selected crossing (the clone
lands beside its parent because both sort by ``elapsed_s``); ``Esc`` inside a
bow/time field releases the field so ``Del``/``Ins`` work again, and ``Esc`` on
the screen returns to READY. Deleted rows are
not hidden here — they stay in the list struck through and dimmed so they can be
restored (plan step 7.2). Navigation keys keep working from a focused bow field:
``Shift+←/→`` step that crossing's frames and ``↑/↓`` jump to the adjacent
crossing's bow, so the operator is never locked out of frame review once a field
has focus.

Two Qt constraints shape the key handling. ``Tab`` is spent by
``QWidget::event()`` on focus navigation *before* ``keyPressEvent()`` runs, so it
has to be intercepted in ``event()``; and ``Enter``/``Space`` are application-wide
shortcuts (main_window §4) that win over the focused widget, so MainWindow
silences them while REVIEW is on screen and while a text field has focus.
"""
from __future__ import annotations

import datetime
import time

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QLabel,
                               QLineEdit, QPushButton, QScrollArea, QVBoxLayout,
                               QWidget)

from . import styles
from .audio_view import AudioView
from .crossing_list import CrossingList
from .images import load_view
from ..audio import (RATE, clip_bounds, play_clip, player_error, process_clip,
                     read_clip, wav_duration_s)
from ..render import format_elapsed, local_hms, parse_elapsed

# Width of the crossing list. Wide enough for a row (thumbnail, mono elapsed,
# flag, bow field), but resizeEvent() keeps it under a share of the screen: a
# hard 700 px floor made the page's minimum width exceed the 1920 px panel and
# put the list and its bow fields off the right edge entirely.
PANEL_W = 700
PANEL_MIN_W = 660   # a row's natural width: below this the bow field clips
PANEL_SHARE = 0.4


class _Scrubber(QWidget):
    """Discrete per-frame tick marks, labelled by offset ms."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(72)
        self._ticks: list[dict] = []  # {frame, label, offset_ms}
        self._selected = -1
        self._sel_widget = None

        # One tick per frame: at 30 fps a +/-500 ms window is ~30 ticks, ~1600
        # px. Without the scroll area that became the window's minimum width and
        # pushed the crossing list off the right edge of the screen, so the ticks
        # scroll and the widget itself is free to shrink.
        self._host = QWidget()
        self._lay = QHBoxLayout(self._host)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._lay.setSpacing(6)
        self._area = QScrollArea()
        self._area.setWidget(self._host)
        self._area.setWidgetResizable(True)
        self._area.setFrameShape(QFrame.NoFrame)
        self._area.setFocusPolicy(Qt.NoFocus)
        self._area.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._area.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._area.setStyleSheet("QScrollArea{background:transparent;}")
        wrap = QVBoxLayout(self)
        wrap.setContentsMargins(0, 0, 0, 0)
        wrap.addWidget(self._area)
        self.setMinimumWidth(1)

    def set_frames(self, frames: list, selected_offset_ms: float) -> None:
        self._ticks = []
        for f in sorted(frames, key=lambda x: x["offset_ms"]):
            off = float(f["offset_ms"])
            label = f"{off:+.0f}" if off >= 0 else f"{off:.0f}"
            self._ticks.append({"frame": f, "label": label, "offset_ms": off})
        if not self._ticks:
            self._selected = -1
            self._rebuild()
            return
        # select the tick nearest the crossing time (primary)
        best = min(range(len(self._ticks)),
                   key=lambda i: abs(self._ticks[i]["offset_ms"] - selected_offset_ms))
        self._selected = best
        self._rebuild()

    def _rebuild(self) -> None:
        while self._lay.count():
            item = self._lay.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()
        self._sel_widget = None
        for i, t in enumerate(self._ticks):
            tick = self._make_tick(i, t)
            if i == self._selected:
                self._sel_widget = tick
            self._lay.addWidget(tick)
        self._lay.addStretch(1)
        # One event-loop turn later: the ticks have just been recreated and
        # their positions are only final once this rebuild has been laid out.
        QTimer.singleShot(0, self._scroll_to_selection)

    def _scroll_to_selection(self) -> None:
        """Centre the selected tick — the ticks scroll, so stepping must follow."""
        if self._sel_widget is None:
            return
        bar = self._area.horizontalScrollBar()
        centre = self._sel_widget.x() + self._sel_widget.width() // 2
        bar.setValue(centre - self._area.viewport().width() // 2)

    def _make_tick(self, idx: int, t: dict) -> QWidget:
        sel = idx == self._selected
        w = QWidget()
        w.setFixedHeight(56)
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 4)
        label = QLabel(t["label"])
        label.setProperty("mono", True)
        label.setAlignment(Qt.AlignHCenter | Qt.AlignBottom)
        label.setStyleSheet(
            f"font-family:'{styles.FONT_MONO}'; font-size:12px;"
            f" color:{styles.TEXT_PRIMARY if sel else styles.TEXT_FAINT};")
        lay.addWidget(label)
        w.setStyleSheet(
            f"background:{'#243440' if sel else styles.PANEL};"
            f" border:1px solid {styles.BLUE if sel else styles.DIVIDER};")
        w._idx = idx  # type: ignore[attr-defined]
        return w

    def selected_frame(self):
        if 0 <= self._selected < len(self._ticks):
            return self._ticks[self._selected]["frame"]
        return None

    def step(self, delta: int) -> None:
        n = len(self._ticks)
        if n == 0:
            return
        self._selected = (self._selected + delta) % n
        self._rebuild()

    def mousePressEvent(self, event):  # noqa: N802
        child = self.childAt(event.pos())
        idx = getattr(child, "_idx", None)
        if idx is None:
            # childAt may hit the label; walk parents
            while child is not None and getattr(child, "_idx", None) is None:
                child = child.parentWidget()
            idx = getattr(child, "_idx", None)
        if idx is not None:
            self._selected = idx
            self._rebuild()
        super().mousePressEvent(event)


class _Photo(QLabel):
    """Letterboxed frame view; re-decodes the source for whatever size it gets.

    The pane keeps the *source* (a path), not a pixmap: a QLabel reports its
    pixmap's size as its minimum size, so scaling to the label's current rect
    and nothing else both ratchets the pane wider and leaves the photo at the
    size the pane happened to have when the frame was first shown. Re-decoding
    through :func:`images.load_view` on every resize keeps the photo at the
    pane it ends up in (spec §7.2; quality matters here, so ``fast=False``).
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAlignment(Qt.AlignCenter)
        self.setMinimumSize(1, 1)
        self.setStyleSheet(f"background:{styles.LETTERBOX};")
        self._source: str | bytes | None = None
        self._empty_text = ""

    def set_frame(self, source: str | bytes | None, empty_text: str = "") -> None:
        self._source = source
        self._empty_text = empty_text
        self.clear()
        if source is None:
            self.setText(empty_text)
            return
        self._render()

    def _render(self) -> None:
        if self._source is None:
            return
        if self.width() > 1 and self.height() > 1:
            pixmap = load_view(self._source, self.size(), fast=False)
            if pixmap is not None:
                self.setPixmap(pixmap)
            else:
                self.setText(self._empty_text)

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._render()


class ReviewScreen(QWidget):
    edit_race_requested = Signal()
    notify = Signal(str)  # one-line operator message, shown as the app toast

    @property
    def _voice(self) -> dict:
        return self.controller.config.section("voice")

    def __init__(self, controller, data_root, race_id: int | None = None,
                 parent=None):
        super().__init__(parent)
        self.controller = controller
        self.race_id = race_id
        self.data_root = data_root
        self._captures: list[dict] = []
        self._selected_seq: int | None = None
        self._frame_paths: dict[int, list] = {}  # capture_id -> [frame dicts]
        self.panel: QWidget | None = None
        self._t0_wall: float | None = None
        # Monotonic race origin, used to render the press time and the frame
        # delta in the photo-pane caption ("6:12.55 · frame +2 (press 6:12.48)").
        # After a reconstructed resume the monotonic origin is on a new boot's
        # clock, so the wall-clock pair is used instead (N4).
        self._t0_mono: float | None = None
        self._t0_reconstructed = False
        # Deletion history, oldest first, so ``U`` can undo more than the last
        # removal (capture ids; reset when a different race is loaded).
        self._undo_stack: list[int] = []
        self._stack_race_id: int | None = None
        self._audio_path = None
        self._audio_offset = None
        self._player = None
        # The processed clip used for playback, so playback can start at a point
        # inside it without re-reading the WAV. Dropped when the selection
        # changes (a clip of another crossing must never be replayed).
        self._clip: dict | None = None
        # The fixed waveform: the WAV seconds spanning the first to the last
        # crossing. Built once per race; the selection only moves the red mark.
        self._span_start: float | None = None
        self._span_dur = 0.0
        self._wave_key: tuple | None = None
        self._filter_installed = False

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # --- left: photo + scrubber ---
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(32, 32, 32, 32)
        lv.setSpacing(18)

        header = QHBoxLayout()
        self.counter = QLabel("")
        self.counter.setStyleSheet(f"color:{styles.TEXT_DIM}; font-size:20px;")
        header.addWidget(self.counter)
        self.saved_lbl = QLabel("")
        self.saved_lbl.setStyleSheet(f"color:{styles.GREEN_TEXT}; font-size:15px;")
        header.addWidget(self.saved_lbl)
        self._saved_timer = QTimer(self)
        self._saved_timer.setSingleShot(True)
        self._saved_timer.timeout.connect(lambda: self.saved_lbl.setText(""))
        self.edit_btn = QPushButton("Edit race…")
        self.edit_btn.setFocusPolicy(Qt.NoFocus)
        self.edit_btn.clicked.connect(self.edit_race_requested)
        header.addWidget(self.edit_btn)
        self.play_btn = QPushButton("Play audio (P)")
        self.play_btn.setFocusPolicy(Qt.NoFocus)
        self.play_btn.clicked.connect(self.play_selected)
        header.addWidget(self.play_btn)
        self._play_timer = QTimer(self)
        self._play_timer.setInterval(200)
        self._play_timer.timeout.connect(self._poll_player)
        header.addStretch(1)
        step_hint = QLabel("Shift+←/→ to step frames · ±500 ms · Esc leaves a field")
        step_hint.setStyleSheet(f"color:{styles.TEXT_FAINT}; font-size:15px;")
        header.addWidget(step_hint)
        lv.addLayout(header)
        # Only with [voice] enabled: no recorder, no button, no P cap. (Only
        # now parented: setVisible on a parentless widget opens a stray window.)
        self.play_btn.setVisible(bool(self._voice["enabled"]))

        start_row = QHBoxLayout()
        start_row.setSpacing(10)
        start_cap = QLabel("START")
        start_cap.setStyleSheet(
            f"color:{styles.TEXT_FAINT}; font-size:14px;"
            " letter-spacing:.12em; text-transform:uppercase;")
        start_row.addWidget(start_cap)
        self.start_edit = QLineEdit()
        self.start_edit.setProperty("mono", True)
        self.start_edit.setFixedWidth(140)
        self.start_edit.setMaxLength(8)
        self.start_edit.setPlaceholderText("HH:MM:SS")
        self.start_edit.setStyleSheet(
            f"font-family:'{styles.FONT_MONO}'; font-size:20px;"
            f" color:{styles.TEXT_PRIMARY}; background:{styles.PANEL};"
            f" border:1px solid {styles.DIVIDER}; padding:4px 8px;")
        self.start_edit.editingFinished.connect(self._save_start_time)
        start_row.addWidget(self.start_edit)
        start_hint = QLabel("wall-clock start · shifts crossing times")
        start_hint.setStyleSheet(f"color:{styles.TEXT_FAINT}; font-size:14px;")
        start_row.addWidget(start_hint)
        start_row.addStretch(1)
        lv.addLayout(start_row)

        self.photo = _Photo()
        lv.addWidget(self.photo, 1)

        scrub_hdr = QHBoxLayout()
        cap = QLabel("Window frames")
        cap.setStyleSheet(
            f"color:{styles.TEXT_DIM}; font-size:15px; letter-spacing:.12em;"
            " text-transform:uppercase;")
        scrub_hdr.addWidget(cap)
        self.offset_lbl = QLabel("")
        self.offset_lbl.setProperty("mono", True)
        self.offset_lbl.setStyleSheet(
            f"font-family:'{styles.FONT_MONO}'; font-size:20px;"
            f" color:{styles.TEXT_PRIMARY};")
        scrub_hdr.addWidget(self.offset_lbl)
        scrub_hdr.addStretch(1)
        lv.addLayout(scrub_hdr)

        self.scrubber = _Scrubber()
        lv.addWidget(self.scrubber)
        self.audio_view = AudioView()
        self.audio_view.seek_requested.connect(self._seek_audio)
        lv.addWidget(self.audio_view)
        # The photo column yields first on a narrow screen: the crossing list is
        # what the operator is aiming at, and nothing in this column may set a
        # floor that pushes the list past the right edge.
        left.setMinimumWidth(1)
        root.addWidget(left, 1)

        # --- right: crossing list with bow fields ---
        right = QWidget()
        right.setStyleSheet(f"border-left:1px solid {styles.PANEL_BORDER};")
        self.list = CrossingList(editable=True)
        self.list.bow_edited.connect(self._bow_edited)
        self.list.time_edited.connect(self._time_edited)
        self.list.delete_requested.connect(self._delete)
        self.list.selection_changed.connect(self._select)
        self.list.advance_requested.connect(self._advance)
        self.list.step_frame.connect(self._step_frame)
        self.list.select_step.connect(self._select_step)
        self.list.escape_pressed.connect(self._leave_field)
        self.list.play_requested.connect(self.play_selected)
        rlay = QVBoxLayout(right)
        rlay.setContentsMargins(0, 0, 0, 0)
        rlay.setSpacing(0)
        rlay.addWidget(self.list)
        self.panel = right
        right.setFixedWidth(PANEL_W)
        root.addWidget(right)

    # --- public API -------------------------------------------------------
    def load_captures(self) -> None:
        if self._stack_race_id != self.race_id:
            self._undo_stack = []
            self._stack_race_id = self.race_id
        # dict(), not the sqlite3.Row it came from: _commit_selected_frame()
        # writes the new primary_image back into these rows, and a Row is
        # read-only (it raised TypeError on every Tab/Enter save).
        #
        # Review keeps soft-deleted rows visible and struck through (plan step
        # 7.2) so ``U``/``Shift+Del`` can restore them; the race and race-over
        # screens call captures_for_race() without include_deleted and keep
        # hiding them.
        self._captures = [dict(c) for c in
                          self.controller.storage.captures_for_race(
                              self.race_id, include_deleted=True)]
        row = self.controller.storage.get_race(self.race_id)
        self._t0_wall = row["t0_wall"] if row else None
        self._t0_mono = row["t0_monotonic"] if row else None
        self._t0_reconstructed = bool(row["t0_reconstructed"]) if row else False
        self._audio_offset = row["audio_t0_offset_s"] if row else None
        self._audio_path = None
        if row is not None and row["audio_path"]:
            candidate = self.data_root / row["audio_path"]
            if candidate.exists():
                self._audio_path = candidate
        self.play_btn.setEnabled(self._audio_path is not None)
        self.play_btn.setToolTip("" if self._audio_path is not None
                                 else "no recording for this race")
        self.start_edit.setText(
            local_hms(self._t0_wall) if self._t0_wall is not None else "")
        self.list.clear()
        for c in self._captures:
            self.list.add({
                "sequence": c["sequence"],
                "elapsed_s": c["elapsed_s"],
                "elapsed_source": c["elapsed_source"],
                "image_path": str(self.data_root / c["primary_image"])
                              if c["primary_image"] else None,
                "image_flag": c["image_flag"],
                "suspect": bool(c["debounce_suspect"]),
                "bow": c["bow_number"] or "",
                "deleted": bool(c["deleted"]),
            })
        self._load_waveform()
        if self._captures:
            # Select the first live crossing; fall back to the first row when
            # every crossing has been deleted.
            target = next((c["sequence"] for c in self._captures
                           if not c["deleted"]), self._captures[0]["sequence"])
            self._select(target)
        else:
            # A race with no crossings must not keep showing the previously
            # reviewed race's selection and photo (the screen is reused).
            self._selected_seq = None
            self._current_capture = None
            self._clip = None
            self.list.set_selected(None)
            self.counter.setText("")
            self.photo.set_frame(None, "no crossings")
            self.scrubber.set_frames([], 0)
            self.offset_lbl.setText("")

    def _select(self, sequence: int) -> None:
        self._clip = None
        self.stop_playback()
        self._selected_seq = sequence
        self.list.set_selected(sequence)
        idx = next((i for i, c in enumerate(self._captures)
                    if c["sequence"] == sequence), 0)
        self.counter.setText(
            f"Crossing <span style='color:{styles.TEXT_PRIMARY}'>"
            f"{sequence}</span> of {len(self._captures)}")
        self._show_capture(sequence)
        self._show_primary()
        self._move_press_mark()

    def _show_capture(self, sequence: int) -> None:
        cap = next((c for c in self._captures if c["sequence"] == sequence), None)
        if cap is None:
            self.photo.set_frame(None, "no crossing")
            self._current_capture = None
            return
        frames = self.controller.frames_for_capture(cap["id"])
        # The frame store keys frames by gun-time (t_ms) and marks the primary on
        # the capture (primary_frame_id); the scrubber wants a per-capture
        # offset from the selection target and a primary flag (plan step 5.3).
        target_ms = cap["target_ms"] or 0
        primary_id = cap["primary_frame_id"]
        self._frame_paths[cap["id"]] = [
            {"path": str(self.data_root / f["path"]),
             "offset_ms": f["t_ms"] - target_ms,
             "id": f["id"], "primary": f["id"] == primary_id} for f in frames]
        self._current_capture = cap

    def _show_primary(self) -> None:
        cap = getattr(self, "_current_capture", None)
        if cap is None:
            self.photo.set_frame(None, "no crossing selected")
            self.scrubber.set_frames([], 0)
            self.offset_lbl.setText("")
            return
        frames = self._frame_paths.get(cap["id"], [])
        if not frames:
            # After a time edit the controller flags a crossing with no frames in
            # its new window as ``missing`` and clears the primary; the photo
            # pane says so explicitly so the operator knows to re-pick (7.2).
            empty = ("no frames at this time"
                     if cap.get("image_flag") == "missing" else "no window frames")
            self.photo.set_frame(None, empty)
            self.scrubber.set_frames([], 0)
            self.offset_lbl.setText("")
            return
        # The committed primary (operator-chosen frame), so a frame the
        # operator promoted sticks when the crossing is revisited. Fall back to
        # the frame nearest the recorded time only when none is marked primary.
        chosen = next((f for f in frames if f["primary"]), None)
        if chosen is None:
            chosen = min(frames, key=lambda f: abs(f["offset_ms"]))
        self.scrubber.set_frames(frames, chosen["offset_ms"])
        self._show_frame(chosen["path"])

    def _show_frame(self, path: str) -> None:
        self.offset_lbl.setText(self._caption())
        self.photo.set_frame(path, "image unreadable")

    def _caption(self) -> str:
        """The photo-pane caption: published time · frame delta (press time).

        ``frame +N`` is how many frames the primary sits after the press time
        (negative when it precedes it); the parenthesised press time is the raw
        button time, which never changes."""
        cap = getattr(self, "_current_capture", None)
        if cap is None:
            return ""
        elapsed = cap["elapsed_s"]
        press = self._press_elapsed(cap)
        if press is None:
            return format_elapsed(elapsed)
        fps = float(getattr(self.controller, "preview_fps", 30.0) or 30.0)
        frames = round((elapsed - press) * fps)
        return (f"{format_elapsed(elapsed)} · frame {frames:+d} "
                f"(press {format_elapsed(press)})")

    def _press_elapsed(self, cap: dict) -> float | None:
        """The crossing's raw press elapsed, boot-independent (N4-safe)."""
        if self._t0_reconstructed and self._t0_wall is not None:
            return cap["t_press_wall"] - self._t0_wall
        if self._t0_mono is None:
            return None
        return cap["t_press"] - self._t0_mono

    # --- waveform ---------------------------------------------------------
    def _press_wav(self, cap: dict) -> float | None:
        """The crossing's press in WAV seconds (None when it has no usable audio)."""
        if cap.get("t0_reconstructed"):
            return None
        elapsed = self._press_elapsed(cap)
        if elapsed is None or self._audio_offset is None:
            return None
        return elapsed - self._audio_offset

    def _compute_span(self) -> tuple[float, float] | None:
        """(start, dur) in WAV seconds from the first to the last crossing press.

        Padded by the play window so every crossing's clip is inside the span,
        then clamped to the recording. Deleted crossings are included so
        deleting a row never shifts the waveform."""
        if self._audio_path is None:
            return None
        presses = [p for p in (self._press_wav(c) for c in self._captures)
                   if p is not None]
        if not presses:
            return None
        try:
            total_s = wav_duration_s(self._audio_path)
        except Exception:
            return None
        lo = max(0.0, min(presses) - float(self._voice["play_before_s"]))
        hi = min(total_s, max(presses) + float(self._voice["play_after_s"]))
        if hi <= lo:
            return None
        return (lo, hi - lo)

    def _load_waveform(self) -> None:
        """Build the fixed first→last-crossing envelope for the loaded race.

        The audio is read only when the span changes (the enclosing
        ``load_captures`` rebuilds the tick marks either way), so crossing the
        list, cloning or reloading leaves the waveform untouched."""
        span = self._compute_span() if bool(self._voice["enabled"]) else None
        if span is None:
            self._span_start = None
            self._span_dur = 0.0
            self._wave_key = None
            self._clip = None
            self.audio_view.clear()
            return
        start_s, dur_s = span
        key = (self.race_id, round(start_s, 3), round(dur_s, 3))
        if key == self._wave_key:
            self._clip = None
            self._update_marks()
            return
        try:
            pcm = read_clip(self._audio_path, start_s, dur_s)
        except Exception:
            self._span_start = None
            self._span_dur = 0.0
            self._wave_key = None
            self._clip = None
            self.audio_view.clear()
            return
        self._span_start = start_s
        self._span_dur = dur_s
        self._wave_key = key
        self._clip = None
        self.audio_view.set_waveform(pcm, dur_s)
        self._update_marks()

    def _press_in_span(self, cap: dict) -> float | None:
        """The crossing's press in span seconds, or None when it has no audio."""
        p = self._press_wav(cap)
        if p is None or self._span_start is None:
            return None
        return p - self._span_start

    def _update_marks(self) -> None:
        """Fill the waveform's marks: all crossing ticks and the selected red one.

        Every crossing (live or deleted) with audio gets an amber tick, so the
        tick set never changes; the selected crossing is highlighted red on top.
        Moving the selection therefore only moves the red line."""
        if self._span_start is None:
            return
        others = []
        for c in self._captures:
            p = self._press_in_span(c)
            if p is not None and 0.0 <= p <= self._span_dur:
                others.append(p)
        self.audio_view.set_marks(self._selected_press(), others)

    def _selected_press(self) -> float | None:
        """The selected crossing's press in span seconds, clamped to the span.

        A crossing whose recording started late can sit before the span; the
        red mark is pinned to the edge rather than drawn off-canvas."""
        cap = self._selected_capture()
        if cap is None:
            return None
        p = self._press_in_span(cap)
        if p is None:
            return None
        return min(max(p, 0.0), self._span_dur)

    def _move_press_mark(self) -> None:
        """Move only the red press mark to follow the selection."""
        if self._span_start is None:
            return
        self.audio_view.set_press(self._selected_press())

    # --- persistence ------------------------------------------------------
    def _save_start_time(self) -> None:
        """Commit the edited wall-clock start time, shifting crossing times."""
        text = self.start_edit.text().strip()
        parts = text.split(":")
        if len(parts) != 3:
            self.start_edit.setText(local_hms(self._t0_wall)
                                    if self._t0_wall is not None else "")
            return
        try:
            hh, mm, ss = (int(p) for p in parts)
            if not (0 <= hh < 24 and 0 <= mm < 60 and 0 <= ss < 60):
                raise ValueError
        except ValueError:
            self.start_edit.setText(local_hms(self._t0_wall)
                                    if self._t0_wall is not None else "")
            return
        base = datetime.datetime.fromtimestamp(self._t0_wall or time.time()).date()
        new = datetime.datetime.combine(
            base, datetime.time(hh, mm, ss)).timestamp()
        if self._t0_wall is not None and self.controller.set_start_time(
                self.race_id, new):
            self._t0_wall = new
        self.start_edit.setText(local_hms(self._t0_wall)
                                if self._t0_wall is not None else "")

    def _bow_edited(self, sequence: int, value: str) -> None:
        cap = next((c for c in self._captures if c["sequence"] == sequence), None)
        if cap and (value or "") != (cap["bow_number"] or ""):
            self.controller.set_bow_number(cap["id"], value or None)
            cap["bow_number"] = value or None

    def _time_edited(self, sequence: int, raw: str) -> None:
        """Parse and persist an edited elapsed time; revert invalid input.

        A successful edit can move the crossing's target to a time with no
        frames; the controller then flags it ``missing`` and clears the primary
        (step 7.1). Re-read the row so the flag column and the photo pane both
        show the new state.
        """
        cap = next((c for c in self._captures if c["sequence"] == sequence), None)
        if cap is None:
            return
        # editingFinished also fires on Return/Enter and on a focus move after an
        # edit, not only on a real change: advancing through a row would otherwise
        # rewrite a full-precision stored time with the rounded M:SS.cc the field
        # displays (and churn updated_at, which the web "Results updated"/ETag
        # read). Skip when the text still matches.
        if raw.strip() == format_elapsed(cap["elapsed_s"]):
            return
        elapsed = parse_elapsed(raw)
        if elapsed is None:
            self.list.refresh_time(sequence, cap["elapsed_s"])
            return
        if not self.controller.update_crossing_time(cap["id"], elapsed):
            self.list.refresh_time(sequence, cap["elapsed_s"])
            return
        cap["elapsed_s"] = elapsed
        cap["elapsed_source"] = "manual"
        self.list.refresh_time(sequence, elapsed, "manual")
        fresh = self.controller.storage.capture(cap["id"])
        if fresh is not None:
            cap["image_flag"] = fresh["image_flag"]
            cap["primary_image"] = fresh["primary_image"]
            cap["primary_frame_id"] = fresh["primary_frame_id"]
            cap["target_ms"] = fresh["target_ms"]
        self.list.refresh_flag(sequence, cap["image_flag"],
                               bool(cap.get("debounce_suspect")))
        if self._selected_seq == sequence:
            self._show_capture(sequence)
            self._show_primary()

    # --- remove / restore / clone ----------------------------------------
    def _selected_capture(self) -> dict | None:
        if self._selected_seq is None:
            return None
        return next((c for c in self._captures
                     if c["sequence"] == self._selected_seq), None)

    def remove_selected(self) -> None:
        """Soft-delete the selected crossing (``Del``); it stays in the list."""
        if self._selected_seq is not None:
            self._delete(self._selected_seq)

    def restore_selected(self) -> None:
        """Restore the selected crossing if it is struck through (``Shift+Del``)."""
        cap = self._selected_capture()
        if cap is None or not cap.get("deleted"):
            return
        self._restore(cap)

    def undo_delete(self) -> None:
        """Undo deletions newest-first (``U``), walking the whole history.

        Each press restores the most recently soft-deleted crossing and selects
        it, so a run of deletions can be undone one press at a time. Restoring a
        specific struck-through row is still possible with ``Shift+Del`` after
        selecting it.
        """
        cap = self._pop_deleted_from_history()
        if cap is not None:
            self._restore(cap)

    def _restore(self, cap: dict) -> None:
        self.controller.restore(cap["id"])
        cap["deleted"] = 0
        if cap["id"] in self._undo_stack:
            self._undo_stack.remove(cap["id"])
        self.list.set_deleted(cap["sequence"], False)
        self._select(cap["sequence"])

    def _pop_deleted_from_history(self) -> dict | None:
        """Newest still-deleted crossing from the history, discarding stale ids."""
        while self._undo_stack:
            capture_id = self._undo_stack.pop()
            cap = next((c for c in self._captures if c["id"] == capture_id), None)
            if cap is not None and cap.get("deleted"):
                return cap
        return None

    def clone_selected(self) -> None:
        """Duplicate the selected crossing (``Ins`` / ``Shift+D``).

        The clone copies the parent's ``elapsed_s`` so it sorts right beside it;
        reloading picks up the new ``MAX(sequence)+1`` row (spec §6.7)."""
        cap = self._selected_capture()
        if cap is None:
            return
        new = self.controller.clone(cap["id"])
        self.load_captures()
        if new is not None and getattr(new, "sequence", None) is not None:
            self._select(new.sequence)

    def _delete(self, sequence: int) -> None:
        """Soft-delete one row in place; the row is struck through, not removed."""
        cap = next((c for c in self._captures if c["sequence"] == sequence), None)
        if cap is None or cap.get("deleted"):
            return
        self.controller.remove(cap["id"])
        cap["deleted"] = 1
        self.list.set_deleted(sequence, True)
        self._undo_stack.append(cap["id"])

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        if self.panel is None:
            return
        width = min(PANEL_W, max(PANEL_MIN_W, int(self.width() * PANEL_SHARE)))
        if self.panel.width() != width:
            self.panel.setFixedWidth(width)

    # --- stop playback on any key ----------------------------------------
    def showEvent(self, event):  # noqa: N802
        """Watch every key while REVIEW is up, so any press stops playback."""
        super().showEvent(event)
        if not self._filter_installed:
            QApplication.instance().installEventFilter(self)
            self._filter_installed = True

    def hideEvent(self, event):  # noqa: N802
        super().hideEvent(event)
        if self._filter_installed:
            QApplication.instance().removeEventFilter(self)
            self._filter_installed = False
        self.stop_playback()

    def eventFilter(self, obj, event):  # noqa: N802
        """Stop playback on any key without consuming it: its action still runs."""
        if event.type() in (QEvent.KeyPress, QEvent.Shortcut):
            self.stop_playback()
        return super().eventFilter(obj, event)

    # --- keyboard ---------------------------------------------------------
    def event(self, event):
        """Intercept Tab before Qt spends it on focus navigation.

        ``QWidget::event()`` hands Tab to ``focusNextPrevChild()`` and calls
        ``keyPressEvent()`` only if that fails, so a Tab branch in
        ``keyPressEvent`` can never run while the screen has a focusable child.
        """
        if (event.type() == QEvent.KeyPress
                and event.key() in (Qt.Key_Tab, Qt.Key_Backtab)):
            self._save_and_focus_bow()
            return True
        return super().event(event)

    def keyPressEvent(self, event):  # noqa: N802
        # Let focused text inputs (bow fields) handle their own keys first.
        if isinstance(self.focusWidget(), QLineEdit):
            super().keyPressEvent(event)
            return
        key = event.key()
        mods = event.modifiers()
        # The list is fastest-first (top = smallest elapsed), so Up must move to
        # the previous (faster) row and Down to the next (slower) one.
        if key == Qt.Key_Up:
            self._move_selection(-1)
            return
        if key == Qt.Key_Down:
            self._move_selection(1)
            return
        if key == Qt.Key_Left and mods & Qt.ShiftModifier:
            self._step_and_bind(-1)
            return
        if key == Qt.Key_Right and mods & Qt.ShiftModifier:
            self._step_and_bind(1)
            return
        if key == Qt.Key_0 and not (mods & (Qt.ShiftModifier | Qt.ControlModifier
                                            | Qt.AltModifier | Qt.MetaModifier)):
            self.reset_selected_time()
            return
        if key in (Qt.Key_Return, Qt.Key_Enter):
            # Save the selected frame and move to the next crossing's bow.
            self._save_and_advance()
            return
        if key == Qt.Key_Delete:
            # Shift+Del restores; plain Del soft-deletes (plan step 7.2).
            if mods & Qt.ShiftModifier:
                self.restore_selected()
            else:
                self.remove_selected()
            return
        if key == Qt.Key_Insert:
            self.clone_selected()
            return
        if key == Qt.Key_U and not (mods & (Qt.ShiftModifier | Qt.ControlModifier
                                            | Qt.AltModifier | Qt.MetaModifier)):
            self.undo_delete()
            return
        if key == Qt.Key_P and not (mods & (Qt.ShiftModifier | Qt.ControlModifier
                                            | Qt.AltModifier | Qt.MetaModifier)):
            self.play_selected()
            return
        if key == Qt.Key_D and mods & Qt.ShiftModifier:
            self.clone_selected()
            return
        super().keyPressEvent(event)

    def _move_selection(self, delta: int) -> None:
        if not self._captures:
            return
        idx = next((i for i, c in enumerate(self._captures)
                    if c["sequence"] == self._selected_seq), 0)
        idx = (idx + delta) % len(self._captures)
        self._select(self._captures[idx]["sequence"])

    def _advance(self, sequence: int) -> None:
        """Save the selected frame, then move focus to the next crossing's bow."""
        self._save_and_advance()

    def _step_frame(self, delta: int) -> None:
        """Step the scrubber from a bow field (Shift+←/→), keeping focus there."""
        self._step_and_bind(delta)

    def _step_and_bind(self, delta: int) -> None:
        """Step one frame and make it the primary, moving the time with it.

        Stepping is timing: the published ``elapsed_s`` shifts by the frame
        delta. A crossing with no frames (``missing``) has nothing to step, so
        the operator gets a toast instead of a silent no-op."""
        cap = getattr(self, "_current_capture", None)
        if cap is None:
            return
        if cap.get("image_flag") == "missing" and not self._frame_paths.get(cap["id"]):
            self.notify.emit("no frames for this crossing")
            return
        self.scrubber.step(delta)
        f = self.scrubber.selected_frame()
        if f is not None:
            self._bind_selected_frame(f)

    def reset_selected_time(self) -> None:
        """``0`` — restore the crossing's raw press time ("time from press")."""
        cap = self._selected_capture()
        if cap is None:
            return
        elapsed = self.controller.reset_time_to_press(cap["id"])
        if elapsed is None:
            return
        cap["elapsed_s"] = elapsed
        cap["elapsed_source"] = "press"
        for c in self._captures:
            if c["id"] == cap["id"]:
                c["elapsed_s"] = elapsed
                c["elapsed_source"] = "press"
        fresh = self.controller.storage.capture(cap["id"])
        if fresh is not None:
            cap["primary_image"] = fresh["primary_image"]
            cap["primary_frame_id"] = fresh["primary_frame_id"]
            cap["target_ms"] = fresh["target_ms"]
            cap["image_flag"] = fresh["image_flag"]
        self.list.refresh_time(cap["sequence"], elapsed, "press")
        self.list.refresh_flag(cap["sequence"], cap["image_flag"],
                               bool(cap.get("debounce_suspect")))
        self.list.set_selected(cap["sequence"])
        if cap["primary_image"]:
            self.list.update_thumb(cap["sequence"],
                                   str(self.data_root / cap["primary_image"]))
        self._show_capture(cap["sequence"])
        self._show_primary()

    def play_selected(self) -> None:
        """Play [press − play_before_s, press + play_after_s] of the race audio."""
        if not bool(self._voice["enabled"]):
            return
        if self._build_clip() is None:
            self.stop_playback()
            return
        self._play_from(0.0)

    def _build_clip(self) -> dict | None:
        """Read and filter the selected crossing's clip; cache it for playback.

        Returns the clip dict (``pcm`` bytes, ``dur_s`` and ``start_wav`` — the
        clip start in WAV seconds) or None after emitting a toast. The waveform
        shows even when ``aplay`` is missing."""
        cap = self._selected_capture()
        if cap is None:
            return None
        if self._audio_path is None or self._audio_offset is None:  # `is None`: 0.0 is valid
            self.notify.emit("No audio recording for this race")
            return None
        if cap.get("t0_reconstructed"):
            self.notify.emit("No audio for crossings recorded after a restart")
            return None
        elapsed = self._press_elapsed(cap)
        if elapsed is None:
            self.notify.emit("No audio recording for this race")
            return None
        try:
            total_s = wav_duration_s(self._audio_path)
        except Exception:
            self.notify.emit("No audio recording for this race")
            return None
        bounds = clip_bounds(elapsed, 0.0, self._audio_offset,
                             float(self._voice["play_before_s"]),
                             float(self._voice["play_after_s"]),
                             total_s)
        if bounds is None:
            self.notify.emit("Crossing is outside the recording")
            return None
        try:
            pcm = read_clip(self._audio_path, *bounds)
        except Exception:
            self.notify.emit("No audio recording for this race")
            return None
        start_s, dur_s = bounds
        press_in_clip = (elapsed - self._audio_offset) - start_s
        mute_ms = float(self._voice["press_mute_ms"])
        mute = None
        if mute_ms > 0:
            half = mute_ms / 2000.0
            mute = (press_in_clip - half, press_in_clip + half)
        pcm = process_clip(pcm, gain_db=float(self._voice["gain_db"]),
                           highpass_hz=float(self._voice["highpass_hz"]), mute=mute)
        self._clip = {"pcm": pcm, "dur_s": dur_s, "start_wav": start_s}
        return self._clip

    def _build_free_clip(self, start_wav: float) -> dict | None:
        """Read and filter a clip starting at an arbitrary WAV time (a click).

        A crossing press inside the window is muted like a clip's own press, so
        clicking the red mark never replays the button click."""
        if self._audio_path is None:
            return None
        try:
            total_s = wav_duration_s(self._audio_path)
        except Exception:
            return None
        start_s = max(0.0, min(start_wav, total_s))
        dur_s = float(self._voice["play_before_s"]) + float(self._voice["play_after_s"])
        end_s = min(total_s, start_s + dur_s)
        if end_s <= start_s:
            return None
        try:
            pcm = read_clip(self._audio_path, start_s, end_s - start_s)
        except Exception:
            return None
        mute = None
        mute_ms = float(self._voice["press_mute_ms"])
        if mute_ms > 0:
            inside = [p for p in (self._press_wav(c) for c in self._captures)
                      if p is not None and start_s <= p <= end_s]
            if inside:
                half = mute_ms / 2000.0
                at = min(inside, key=lambda p: abs(p - start_s)) - start_s
                mute = (at - half, at + half)
        pcm = process_clip(pcm, gain_db=float(self._voice["gain_db"]),
                           highpass_hz=float(self._voice["highpass_hz"]), mute=mute)
        self._clip = {"pcm": pcm, "dur_s": end_s - start_s, "start_wav": start_s}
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
        self.stop_playback()
        if not pcm:
            return
        self._player = play_clip(pcm, device=str(self._voice["output"]))
        if self._player is None:
            self.notify.emit("aplay not available — install alsa-utils")
            return
        if self._span_start is not None:
            span_s = (clip["start_wav"] - self._span_start) + offset_s
            self.audio_view.set_play_start(max(0.0, span_s))
        self._play_timer.start()

    def _seek_audio(self, span_s: float) -> None:
        """Waveform clicked: replay the recording from that point in the span."""
        if not bool(self._voice["enabled"]):
            return
        if self._span_start is None:
            return
        wav_t = self._span_start + max(0.0, span_s)
        clip = self._clip
        if clip is not None and clip.get("start_wav") is not None:
            rel = wav_t - clip["start_wav"]
            if 0.0 <= rel <= clip["dur_s"]:
                self._play_from(rel)
                return
        if self._build_free_clip(wav_t) is None:
            self.stop_playback()
            return
        self._play_from(0.0)

    def _poll_player(self) -> None:
        """Surface a player that exited with an error (wrong device, card busy)."""
        proc = self._player
        if proc is None:
            self._play_timer.stop()
            return
        if proc.poll() is None:
            return
        self._play_timer.stop()
        self._player = None
        self.audio_view.stop_playhead()
        error = player_error(proc)
        self._close_pipes(proc)
        if error:
            self.notify.emit(error)

    @staticmethod
    def _close_pipes(proc) -> None:
        for pipe in (proc.stdin, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except (OSError, ValueError):
                    pass

    def stop_playback(self) -> None:
        """Stop any clip still playing and the playhead (review left, key pressed)."""
        self._play_timer.stop()
        self.audio_view.stop_playhead()
        proc = self._player
        self._player = None
        if proc is None:
            return
        if proc.poll() is None:
            proc.kill()
        self._close_pipes(proc)

    def _select_step(self, delta: int) -> None:
        """Move the selection from a bow field (↑/↓), landing in the new bow."""
        if not self._captures:
            return
        idx = next((i for i, c in enumerate(self._captures)
                    if c["sequence"] == self._selected_seq), 0)
        seq = self._captures[(idx + delta) % len(self._captures)]["sequence"]
        self._select(seq)
        self.list.focus_bow(seq)

    def _leave_field(self) -> None:
        """Esc inside a bow/time field: return the keyboard to the screen.

        Committing happens via editingFinished when focus moves. With focus back
        on the screen, ``Del``/``Ins``/``U`` and the arrows work again; a second
        Esc then closes REVIEW (the application-wide Esc shortcut).
        """
        self.setFocus()

    def _save_and_focus_bow(self) -> None:
        """Promote the selected frame, then focus the current crossing's bow."""
        self._commit_selected_frame()
        if self._selected_seq is not None:
            self.list.focus_bow(self._selected_seq)

    def _save_and_advance(self) -> None:
        """Promote the selected frame, then advance to the next crossing."""
        self._commit_selected_frame()
        self._move_selection(1)
        if self._selected_seq is not None:
            self.list.focus_bow(self._selected_seq)

    def _bind_selected_frame(self, f: dict) -> bool:
        """Promote *f* to primary and pull its time change into the row/list.

        The controller shifts ``elapsed_s`` by the frame delta (the scrub path
        uses ``bind_time=True``), so the row's time, its ·p/·m marker and the
        fastest-first order all refresh; the crossing stays selected even if it
        changes position."""
        cap = getattr(self, "_current_capture", None)
        if cap is None or f is None:
            return False
        old_elapsed = cap["elapsed_s"]
        path = self.controller.set_primary(cap["id"], f["id"])
        if not path:
            return False
        fresh = self.controller.storage.capture(cap["id"])
        if fresh is not None:
            cap["elapsed_s"] = fresh["elapsed_s"]
            cap["elapsed_source"] = fresh["elapsed_source"]
        for c in self._captures:
            if c["id"] == cap["id"]:
                c["primary_image"] = path
                c["primary_frame_id"] = f["id"]
                c["elapsed_s"] = cap["elapsed_s"]
                c["elapsed_source"] = cap["elapsed_source"]
        if cap["elapsed_s"] != old_elapsed:
            # A real time change can reorder the fastest-first list. When the
            # time did not move (Tab re-affirming the same frame) skip the
            # rebuild so an in-progress time edit in the field is not clobbered.
            self.list.refresh_time(cap["sequence"], cap["elapsed_s"],
                                   cap.get("elapsed_source"))
            self.list.set_selected(cap["sequence"])
        self.list.update_thumb(cap["sequence"], str(self.data_root / path))
        self._show_frame(f["path"])
        return True

    def _commit_selected_frame(self) -> bool:
        """Promote the scrubber's selected frame to the crossing's primary."""
        cap = getattr(self, "_current_capture", None)
        if cap is None:
            return False
        f = self.scrubber.selected_frame()
        if f is None:
            return False
        if not self._bind_selected_frame(f):
            return False
        self.saved_lbl.setText("saved")
        self._saved_timer.start(1800)
        return True
