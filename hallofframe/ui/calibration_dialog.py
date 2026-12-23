"""Calibration dialog (spec §5.5).

Sequential by design (single-display constraint 2): a full-screen millisecond
counter, then capture of 20 frames, then (after leaving full screen) entry of
the 20 counter values one at a time. Writes the calibration result file.
"""
from __future__ import annotations

import time

from PySide6.QtCore import QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QMessageBox, QPushButton, QScrollArea,
                               QStackedWidget, QVBoxLayout, QWidget)

from .. import calibration as cal
from ..framebuffer import FrameBuffer
from . import styles
from .audio_page import AudioPage
from .images import load_scaled
from .reaction_page import ReactionPage

_SAMPLES = 40
_MIN_READABLE = 8


class FullScreenCounter(QWidget):
    """Large high-contrast monotonic-milliseconds counter (spec §5.5 step 1)."""

    def __init__(self, tick_ms: int = 16, parent=None):
        super().__init__(parent)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setStyleSheet(
            "background: #000000; color: #ffffff; border: none;")
        self.label = QLabel("", self)
        self.label.setAlignment(Qt.AlignCenter)
        font = QFont("sans-serif", 180, QFont.Bold)
        self.label.setFont(font)
        # Slightly off-white, not pure white: extreme contrast over a dark scene
        # blows the digits out in the phone's exposure (overexposure).
        self.label.setStyleSheet("color: #d8d8d8; background: #000000;")
        instr = QLabel("RECORDING — POINT THE PHONE AT THIS COUNTER",
                       self, alignment=Qt.AlignHCenter)
        instr.setStyleSheet("color: #ff4444; background: #000000;"
                            "font-size: 34px; font-weight: bold;")
        lay = QVBoxLayout(self)
        lay.addWidget(self.label, 1)
        lay.addWidget(instr)
        lay.setContentsMargins(0, 0, 0, 60)
        # Show time.monotonic() in ms (spec §5.5) — the SAME domain as
        # Frame.t_recv, so L = t_recv - T_shown is meaningful. (ms since boot.)
        # Update once per camera frame period (tick_ms), NOT faster: digits that
        # change more than once within a single exposure smear (the fast ms
        # digits blur while the stable high digits stay crisp). One change per
        # exposure frame (spec §5.5). tick_ms should be ~1000 / camera_fps.
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(tick_ms)

    def present(self) -> None:
        """Full-screen, front, focused. Do NOT call show() again afterwards —
        it knocks the window out of fullscreen and behind the app."""
        self.showFullScreen()
        self.raise_()
        self.activateWindow()
        # Some WMs/compositors ignore the initial raise or get it wrong; re-raise
        # on a timer so nothing can sit on top of the counter during capture.
        self._keep_top = QTimer(self)
        self._keep_top.timeout.connect(self._top)
        self._keep_top.start(100)

    def _top(self) -> None:
        self.raise_()
        self.activateWindow()

    def close(self) -> bool:  # noqa: N802
        if getattr(self, "_keep_top", None):
            self._keep_top.stop()
        return super().close()

    def _tick(self) -> None:
        ms = int(time.monotonic() * 1000)
        # Space the digits so they stay distinguishable under slight blur.
        self.label.setText(" ".join(f"{ms:08d}"))


class LatencyPage(QWidget):
    """Latency calibration phase: full-screen counter → capture → read values."""

    run_started = Signal()
    run_finished = Signal()
    finished_ok = Signal()

    def __init__(self, buffer: FrameBuffer, data_root, config, parent=None):
        super().__init__(parent)
        self.buffer = buffer
        self.data_root = data_root
        self.config = config
        self.captured: list = []

        lay = QVBoxLayout(self)
        hint = QLabel(
            "Point the phone at the full-screen counter at ~0.5 m so it fills "
            "the frame, then press Capture. Use the same lens/resolution/fps "
            "the race will use, over a HIGH-ENTROPY background (spec §5.5).\n\n"
            "After capture, the saved images are shown below. For each image, "
            "read the NUMBER on the counter visible in that image (an 8-digit "
            "millisecond value) and type it into the box beside it.\n\n"
            "A rolling counter always blurs the frame whose exposure catches a "
            "digit transition — that is normal. Only the low digit(s) blur; the "
            "rest stay crisp. Type '?' for any digit you cannot read clearly "
            "(e.g. 8327093?); the code midpoints it (±5 ms) instead of "
            "discarding the frame. Leave the box empty if you cannot read it at "
            "all. At least "
            f"{_MIN_READABLE} readable images are required.")
        hint.setWordWrap(True)
        # A wrapped label reports the full unwrapped width as its hint; cap it
        # so word wrap cannot inflate the dialog width.
        hint.setMinimumWidth(0)
        hint.setMaximumWidth(900)
        lay.addWidget(hint)

        row = QHBoxLayout()
        self.capture_btn = QPushButton(f"Capture {_SAMPLES} frames")
        self.capture_btn.clicked.connect(self._capture)
        row.addWidget(self.capture_btn)
        lay.addLayout(row)

        self.status = QLabel("No frames captured.")
        lay.addWidget(self.status)

        # Scrollable area that holds one image + input row per captured frame.
        self.entries_host = QWidget()
        self.entries_layout = QVBoxLayout(self.entries_host)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setWidget(self.entries_host)
        lay.addWidget(self.scroll, 1)

        self.value_fields: list[QLineEdit] = []
        self.finish_btn = QPushButton(
            f"Compute and save {cal.CALIBRATION_FILENAME}")
        self.finish_btn.setEnabled(False)
        self.finish_btn.clicked.connect(self._finish)
        lay.addWidget(self.finish_btn)

    def _capture(self) -> None:
        # Non-blocking so the full-screen counter actually paints and ticks while
        # the phone films it (spec §5.5). Sample the buffer on a QTimer; each tick
        # must not block the event loop.
        fps = _measure_fps(self.buffer.recent(30))
        if not fps or fps <= 0:
            fps = float(self.buffer.assumed_fps or 30)
        # One counter change per camera frame period keeps the low digits crisp
        # at any fps (30, 60, ...): tick once per ~frame, not at a fixed 60 Hz.
        tick_ms = max(1, int(round(1000.0 / fps)))
        self.counter = FullScreenCounter(tick_ms=tick_ms)
        self.counter.present()
        try:
            self._capture_impl()
        except Exception as exc:
            self.counter.close()
            self.run_finished.emit()
            self.capture_btn.setEnabled(True)
            QMessageBox.critical(self, "Calibration", f"Capture error: {exc}")

    def _capture_impl(self) -> None:
        self.captured = []
        self._seen = set()
        self.capture_btn.setEnabled(False)
        self.status.setText("Capturing... keep the phone on the counter.")
        self._cap_timer = QTimer(self)
        self._cap_timer.timeout.connect(self._sample)
        # Hide the page so the full-screen counter is the only thing on
        # screen (spec §5.5 constraint 2 is sequential). Re-shown in _finish_capture.
        self.run_started.emit()
        # IMPORTANT: do NOT start the sampling timer immediately. An immediate
        # tick (interval 0) accesses the shared FrameBuffer while the full-screen
        # counter is still being mapped, which prevents the counter window from
        # ever appearing when the reader thread is live. Start only after the
        # aiming delay so the counter is on screen first — AND set the sample
        # start instant there too, so frames captured during the window/app→
        # counter transition (which show a mix of the app and counter) are NOT
        # sampled (§5.5). Only frames received after the counter is fully up count.
        QTimer.singleShot(1500, self._begin_capture)

    def _begin_capture(self) -> None:
        self._t0_capture = time.monotonic()
        self._deadline = self._t0_capture + 10.0
        self._cap_timer.start(30)

    def _sample(self) -> None:
        span = self.buffer.span()
        if span is not None:
            snapshot = self.buffer.recent(self.buffer.maxlen)
            # Walk NEWEST first (the deque is oldest→newest, so reversed), and
            # stop as soon as frames fall before the capture started — those are
            # stale pre-counter frames and every earlier one is older still.
            for f in reversed(snapshot):
                if f.t_recv < self._t0_capture:
                    break
                if id(f) not in self._seen:
                    self._seen.add(id(f))
                    self.captured.append(f)
                    if len(self.captured) >= _SAMPLES:
                        break
        if len(self.captured) >= _SAMPLES:
            self._cap_timer.stop()
            self._finish_capture()
        elif time.monotonic() > self._deadline:
            self._cap_timer.stop()
            self._finish_capture(partial=True)

    def _finish_capture(self, partial: bool = False) -> None:
        self.counter.close()
        self.run_finished.emit()  # bring the dialog back over the closed counter
        self.capture_btn.setEnabled(True)
        frames = self.captured
        if len(frames) < _SAMPLES:
            QMessageBox.warning(self, "Calibration",
                                f"Only {len(frames)}/{_SAMPLES} frames captured. "
                                "Is the stream running and the phone in focus?")
            return
        self.captured = frames
        # Save the captured JPEGs so the operator can read the counter value
        # visible in each (spec §5.5 step 3 + 5).
        caldir = self.data_root / "calibration_frames"
        caldir.mkdir(parents=True, exist_ok=True)
        self.frame_paths = []
        for i, f in enumerate(frames, 1):
            p = caldir / f"frame_{i:02d}_{f.seq:08d}.jpg"
            p.write_bytes(f.jpeg)
            self.frame_paths.append(p)

        self.status.setText(
            f"Captured {len(frames)} frames at "
            f"{int(self.buffer.assumed_fps)} fps nominal. For each image, read "
            "the 8-digit counter number and type it into the box beside it. "
            f"Enter at least {_MIN_READABLE}; use '?' for a blurred digit, or "
            "leave blank to skip a frame you cannot read.")
        # Clear any previous entries.
        while self.entries_layout.count():
            item = self.entries_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

        self.value_fields = []
        for i, path in enumerate(self.frame_paths, 1):
            lay_row = QHBoxLayout()
            img = QLabel()
            pm = load_scaled(str(path), QSize(460, 346), fast=False)
            if pm is not None:
                img.setPixmap(pm)
            img.setAlignment(Qt.AlignCenter)
            lay_row.addWidget(img, 1)
            right = QVBoxLayout()
            right.addWidget(QLabel(f"Image {i}: counter shown (ms)"))
            fld = QLineEdit()
            fld.setPlaceholderText("e.g. 83270995  or  8327093?")
            right.addWidget(fld)
            right.addStretch(1)
            lay_row.addLayout(right)
            self.entries_layout.addLayout(lay_row)
            self.value_fields.append(fld)
        self.entries_layout.addStretch(1)
        self.finish_btn.setEnabled(True)

    def _finish(self) -> None:
        values = []
        frames = []
        for fld, frame in zip(self.value_fields, self.captured):
            text = fld.text().strip()
            if not text:
                continue  # skip unreadable (fully blurred) frames
            # '?' marks a blurred digit (only the low digits blur); midpoint it.
            midpoint = cal.readable_value(text)
            if midpoint is None:
                QMessageBox.warning(
                    self, "Calibration",
                    f"Invalid entry: {text!r}. Use 8 digits; '?' for a blurred "
                    "digit (e.g. 8327093?).")
                return
            values.append(midpoint)
            frames.append(frame)
        if len(values) < _MIN_READABLE:
            QMessageBox.warning(
                self, "Calibration",
                f"Need at least {_MIN_READABLE} readable frames, "
                f"got {len(values)}. Re-capture or enter the readable ones.")
            return
        result = cal.compute_latency(frames, values)
        resolution, mean_bytes = _measure_format(self.captured)
        cal.write_calibration(
            self.data_root, result["latency_median_ms"], result["latency_iqr_ms"],
            result["samples_ms"], self.config.section("timing")["viewing_mode"],
            resolution=resolution, fps=_measure_fps(self.captured), lens="",
            mean_frame_bytes=mean_bytes)
        QMessageBox.information(
            self, "Calibration",
            f"median L = {result['latency_median_ms']:.1f} ms  "
            f"(n={result['n']})\n"
            f"IQR      = {result['latency_iqr_ms']:.1f} ms\n\n"
            f"Latency written to {cal.CALIBRATION_FILENAME}.")
        self.finished_ok.emit()

    def cancel(self) -> None:
        """Stop an in-flight capture without writing (used when skipping the phase)."""
        timer = getattr(self, "_cap_timer", None)
        if timer is not None:
            timer.stop()
        counter = getattr(self, "counter", None)
        if counter is not None:
            counter.close()


class CalibrationDialog(QDialog):
    """Multi-phase calibration: each phase reports completion, or is skipped.

    Skipping one phase advances to the next; the dialog closes after the last
    phase (completed or skipped). Presses (evdev) arrive via :meth:`on_press`.
    """

    notify = Signal(str)

    def __init__(self, buffer: FrameBuffer, data_root, config, parent=None,
                 *, evdev: bool = False):
        super().__init__(parent)
        self.data_root = data_root
        self.config = config
        self.latency = LatencyPage(buffer, data_root, config, self)
        self.reaction = ReactionPage(data_root, config.section("voice"),
                                     evdev=evdev, parent=self)
        self.audio = AudioPage(config)
        self._pages = [("Latency", self.latency), ("Reaction", self.reaction),
                       ("Audio", self.audio)]
        self._index = 0
        self.skipped: set[int] = set()

        # The app-wide stylesheet sets light text on every widget, but QDialog
        # keeps the platform's light background by default — text would be
        # light-on-light. Force the dark console background here.
        self.setStyleSheet(f"QWidget{{ background:{styles.BG}; color:{styles.TEXT_PRIMARY}; }}")
        self.setWindowTitle("Calibrate")

        lay = QVBoxLayout(self)
        self.phase_label = QLabel()
        lay.addWidget(self.phase_label)
        self.stack = QStackedWidget()
        for _name, page in self._pages:
            # Each phase scrolls instead of growing the dialog: a stacked
            # widget's size hint is the max over all pages, so an uncapped page
            # (e.g. a laptop HDA mixer with ~10 controls) could exceed the panel.
            scroller = QScrollArea()
            scroller.setWidgetResizable(True)
            scroller.setFrameShape(QFrame.NoFrame)
            scroller.setWidget(page)
            self.stack.addWidget(scroller)
        lay.addWidget(self.stack, 1)

        nav = QHBoxLayout()
        self.back_btn = QPushButton("Back")
        self.back_btn.clicked.connect(self._back)
        nav.addWidget(self.back_btn)
        nav.addStretch(1)
        self.skip_btn = QPushButton("Skip this phase")
        self.skip_btn.setToolTip("Skip only this phase and move on.")
        self.skip_btn.clicked.connect(self._skip)
        nav.addWidget(self.skip_btn)
        self.finish_btn = QPushButton("Finish")
        self.finish_btn.clicked.connect(self._finish)
        nav.addWidget(self.finish_btn)
        lay.addLayout(nav)

        # Click-only, as everywhere else in the app: the trigger's SPACE/ENTER
        # also arrives here as an ordinary key and must not press a button.
        for btn in self.findChildren(QPushButton):
            btn.setFocusPolicy(Qt.NoFocus)
            btn.setAutoDefault(False)

        # Size to the panel (1920x1080 internal laptop screens): never fixed, so
        # any page can scroll rather than push the dialog off-screen.
        avail = (self.screen().availableGeometry() if self.screen()
                 else QRect(0, 0, 1920, 1080))
        self.resize(min(960, avail.width() - 80), min(820, avail.height() - 80))
        self.setMinimumSize(640, 480)

        self.latency.run_started.connect(self.hide)
        self.latency.run_finished.connect(self.show)
        self.latency.finished_ok.connect(self._advance)
        self.reaction.run_started.connect(self.hide)
        self.reaction.run_finished.connect(self.show)
        self.reaction.notify.connect(self.notify)
        self.audio.notify.connect(self.notify)
        # accept()/reject() bypass closeEvent, so stop the meter/player on any
        # exit (Finish, Esc, Back-to-close, window close) via the finished signal.
        self.finished.connect(lambda *_: self.audio.stop())
        self._show_phase()

    # --- navigation -------------------------------------------------------
    def _show_phase(self) -> None:
        self.stack.setCurrentIndex(self._index)
        name = self._pages[self._index][0]
        self.phase_label.setText(
            f"Phase {self._index + 1} of {len(self._pages)} — {name}")
        self.back_btn.setEnabled(self._index > 0)
        self.skip_btn.setEnabled(True)

    def _advance(self) -> None:
        if self._index < len(self._pages) - 1:
            self._index += 1
            self._show_phase()
        else:
            self.accept()

    def _back(self) -> None:
        if self._index > 0:
            self._index -= 1
            self._show_phase()

    def _skip(self) -> None:
        page = self._pages[self._index][1]
        cancel = getattr(page, "cancel", None)
        if cancel is not None:
            cancel()
        self.skipped.add(self._index)
        self._advance()

    def _finish(self) -> None:
        self.accept()

    # --- evdev routing ----------------------------------------------------
    def on_press(self, t: float) -> None:
        """Kernel-timestamped press while the dialog is open → reaction page."""
        self.reaction.on_press(t)

    def closeEvent(self, event) -> None:  # noqa: N802
        self.reaction.abort()
        self.latency.cancel()
        self.audio.stop()
        super().closeEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape:
            self.reaction.abort()
        super().keyPressEvent(event)


def _measure_fps(frames):
    """Actual stream fps from the captured frames' arrival timestamps."""
    if len(frames) < 2:
        return 0.0
    dt = abs(frames[-1].t_recv - frames[0].t_recv)
    if dt <= 0:
        return 0.0
    return (len(frames) - 1) / dt


def _measure_format(frames):
    """Return (resolution_string, mean_frame_bytes) from the captured frames."""
    from PIL import Image
    import io as _io
    w = h = 0
    total = 0
    for f in frames:
        total += len(f.jpeg)
        try:
            im = Image.open(_io.BytesIO(f.jpeg))
            im.load()
            w, h = im.size
        except Exception:
            pass
    mean = int(total / len(frames)) if frames else 0
    res = f"{w}x{h}" if w and h else ""
    return res, mean
