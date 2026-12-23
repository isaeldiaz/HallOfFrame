"""Main window (REDESIGN-PLAN §1, §3–§7; spec §7).

One full-screen surface that changes with application state. A single ``AppState``
enum (``ui/state.py``) drives everything: the state band on top, the centre pane
(ready / armed / recording / race-over / review), and the key bar at the bottom.
The red banner is retired as a general-purpose channel — warnings go to a
bottom-right toast, the band is persistent, and capture confirmation is the
last-capture panel flash.

Timing is untouched: ``t_press`` still comes from evdev kernel timestamps
(``trigger.py``); this window only renders and orchestrates. No modal dialogs
during a race (§7.5).
"""
from __future__ import annotations

import shutil
import sqlite3
import time

from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtCore import QMimeData
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QLineEdit, QMainWindow,
                               QStackedWidget, QVBoxLayout, QWidget)

from ..calibration import Calibration
from ..controller import (CalibrationError, CaptureController, RaceStateError,
                          calibration_status)
from ..render import local_hms
from ..render.clipboard import clipboard_data
from ..render.html import export_all_html
from ..framebuffer import FrameBuffer
from ..roster import Roster, format_display, race_key, recorded_keys
from ..session import (KEYBAR_NOTE, KEYMAP, Phase, Session, SessionError,
                       derive_state)
from ..ui import styles
from ..ui.calibration_dialog import CalibrationDialog
from ..ui.misc_screens import ArmedScreen, RaceOverScreen
from ..ui.race_screen import RaceScreen
from ..ui.ready_screen import ReadyScreen
from ..ui.review_screen import ReviewScreen
from ..ui.about_screen import AboutOverlay
from ..ui.roster_view import RosterView
from ..ui.state import AppState
from ..ui.widgets import Banner, BannerHost, KeyBar, StateBand, Toast


class _ExcelMimeData(QMimeData):
    """Clipboard payload carrying both TSV and an Excel-compatible HTML table."""

    def __init__(self, tsv: str, markup: str):
        super().__init__()
        self._tsv = tsv
        self._markup = markup
        self.setData("text/html", markup.encode("utf-8"))

    def formats(self) -> list[str]:
        return ["text/html", "text/plain"]

    def hasText(self) -> bool:
        return True

    def text(self) -> str:
        return self._tsv


def keycode_names(codes) -> str:
    """Human-readable names for a list of Linux keycodes (e.g. [88] -> 'F12').

    Degrades to the raw codes when ``evdev`` is not installed (the Qt-fallback
    setup and CI), so the window can be built without the evdev dependency."""
    try:
        import evdev.ecodes as ec
    except ImportError:
        ec = None
    names = []
    for c in codes:
        name = ec.KEY.get(int(c), "") if ec is not None else ""
        names.append(name.removeprefix("KEY_") if name else str(c))
    return ", ".join(names) if names else str(codes)


# Application-wide shortcuts beat any focused window, so these would never reach
# the calibration dialog or its full-screen stimulus (Esc = close/abort,
# SPACE/Enter = the Qt-fallback press).
_CALIBRATION_KEYS = {"Esc", "SPACE", "Return", "Enter"}


class MainWindow(QMainWindow):
    # Emitted at the end of every ``_apply_state`` so ``main.py`` can tie the
    # trigger-device grab to state without the window knowing about evdev (§9).
    state_changed = Signal(object)

    def __init__(self, config, controller: CaptureController,
                 buffer: FrameBuffer, logger=None):
        super().__init__()
        self.config = config
        self.controller = controller
        self.buffer = buffer
        # True once main.py has built an evdev trigger: the Qt start/crossing
        # caps and shortcuts are then disabled so a click or keypress can never
        # supply a Qt-loop timestamp in place of the kernel one (§5.3, §6.4).
        self._evdev_active = False
        # Why the evdev timing device died, or None. Set by on_trigger_lost.
        self.trigger_lost: str | None = None
        self._trigger_banner: Banner | None = None
        # True once main.py has built a separate (ungrabbed) end-device
        # listener: that keyboard's F12 then arrives through evdev, so the Qt
        # F12 shortcut must stand down or every race ends twice.
        self.end_evdev_active = False
        # Set while the calibration dialog is open: evdev presses go to it
        # instead of start/crossing.
        self.press_hook = None
        self._cal_dialog: CalibrationDialog | None = None
        self._logger = logger

        self.setWindowTitle("HallOfFrame — Finish-Line Timer")
        self.resize(1280, 720)

        root = QWidget()
        root.setObjectName("Root")
        self._root_lay = QVBoxLayout(root)
        self._root_lay.setContentsMargins(0, 0, 0, 0)
        self._root_lay.setSpacing(0)

        # --- state band (top) ---
        self.band = StateBand()
        self._root_lay.addWidget(self.band)

        # --- roster-load banners (F10), full-width above the content ---
        self.banner_host = BannerHost()
        self._root_lay.addWidget(self.banner_host)

        # --- centre pane (one page per state) ---
        self.center = QStackedWidget()
        self.ready = ReadyScreen(buffer)
        self.ready.finish_line_changed.connect(self._finish_line_changed)
        self.armed = ArmedScreen(on_start=lambda: self._armed_start_clicked())
        self.recording = RaceScreen(show_bow=bool(
            config.section("scratchpad")["enabled"]))
        self.scratchpad = None
        if bool(config.section("scratchpad")["enabled"]):
            from ..ui.scratchpad_widget import ScratchpadWidget
            self.scratchpad = ScratchpadWidget()
            self.recording.set_scratchpad(self.scratchpad)
            self.scratchpad.committed.connect(self._scratch_commit)
            self.scratchpad.undo_requested.connect(self.controller.undo_scratch)
        self.race_over = RaceOverScreen()
        self.center.addWidget(self.ready)
        self.center.addWidget(self.armed)
        self.center.addWidget(self.recording)
        self.center.addWidget(self.race_over)
        self._root_lay.addWidget(self.center, 1)

        # --- key bar (bottom) ---
        self.keybar = KeyBar()
        self.keybar.setStyleSheet(f"background:{styles.PANEL};"
                                  f" border-top:1px solid {styles.PANEL_BORDER};")
        self._root_lay.addWidget(self.keybar)

        self.setCentralWidget(root)

        # Toast floats over the centre pane (bottom-right), as a child of root
        # so move() is parent-relative and it overlays the stacked pages.
        self.toast = Toast(root)
        self._toast_initialized = False
        self.about = AboutOverlay(self.config, root)

        # --- timers ---
        self.status_timer = QTimer(self)
        self.status_timer.timeout.connect(self._update_status)
        self.status_timer.start(500)

        # --- state fields ---
        # The operator's position in the lifecycle lives in one object; the
        # window only reads ``session.phase`` / ``session.focused_race_id``.
        self.session = Session()
        self._review_screen: ReviewScreen | None = None
        self._transcription = None   # speech-to-text, only with [voice] transcribe
        if bool(config.section("voice")["transcribe"]):
            from ..asr import Transcriber
            from .transcription import Transcription
            self._transcription = Transcription(
                Transcriber.from_config(config, controller.storage, logger=logger),
                parent=self)
        self._cal_ok = True
        self._cal_detail = ""
        self._cal_check_at = 0.0
        self._last_state = None
        self._advance_race_default = False
        self._resume_banner: Banner | None = None
        self.roster = Roster(None)
        self.roster_view = RosterView(
            ready=self.ready, banner_host=self.banner_host, roster=self.roster,
            storage=self.controller.storage, toast=self._show_toast, parent=self,
            logger=self._logger, state=lambda: self._last_state,
            focused_race_id=lambda: (self.session.focused_race_id
                                     or self.controller.race_id),
            recompute=self._recompute_state)

        try:
            self.roster_view.load()
        except Exception as exc:  # never let a bad CSV stop the window
            if self._logger is not None:
                self._logger.error("roster", "load failed", error=str(exc))
            self.roster.result.file_error = str(exc)
            self.roster_view.render()
        self.ready.race_selected.connect(self._on_race_selected)
        self.ready.add_race_clicked.connect(self.roster_view.open_add_race)
        self.ready.skip_clicked.connect(self.roster_view.toggle_skip)
        self.ready.roi_changed.connect(self._roi_changed)
        self._restore_ui_settings()
        self._set_trigger_label()

        self._connect_controller()
        self._install_keymap()
        self._apply_state(self._derive())
        self._update_status()

    @property
    def evdev_active(self) -> bool:
        return self._evdev_active

    @evdev_active.setter
    def evdev_active(self, active: bool) -> None:
        # main.py assigns this after the Ready screen has rendered its checks.
        self._evdev_active = active
        self.ready.set_checks(self._pre_race_checks())

    # ------------------------------------------------------------------ wiring
    def _connect_controller(self) -> None:
        # capture_added and image_ready are routed through the bridge in main.py;
        # these defaults keep the window usable outside Qt (tests).
        self.controller.events = self._on_controller_event

    def _on_controller_event(self, kind: str, payload: dict) -> None:
        """Single subscription to ``CaptureController.events`` (step 1.3)."""
        if kind == "capture_added":
            self.on_capture(payload["capture"])
        elif kind == "capture_deleted":
            self.on_capture_deleted(payload["sequence"])
        elif kind == "image_ready":
            self.on_image_ready(payload["sequence"], payload["path"])
        elif kind == "race_ended":
            self.on_race_ended(payload["race_id"])
        elif kind == "scratch_changed":
            self.on_scratch_changed(payload)
        elif kind == "warning":
            self._show_toast(payload["message"])

    def _scratch_commit(self, text: str) -> None:
        if self.controller.add_scratch(text):
            if self.scratchpad is not None:
                self.scratchpad.clear_field()
        else:
            self.scratchpad.flash()

    def on_scratch_changed(self, payload: dict) -> None:
        if self.scratchpad is None:
            return
        # A late event from a just-ended race must not clobber the live screen
        # (the writer queue usually drains first, but not under disk pressure).
        rid = payload.get("race_id")
        if (rid is not None and self.controller.race_id is not None
                and rid != self.controller.race_id):
            return
        self.scratchpad.set_counts(payload["typed"], payload["crossings"])
        self.recording.set_bows(payload["bows"])

    def _restore_ui_settings(self) -> None:
        """Restore the persisted ROI and finish line (spec §13.3).

        Both are global UI settings in the ``meta`` table; the finish line
        falls back to ``[ui] finish_line_x`` in config.toml on a fresh DB."""
        storage = self.controller.storage
        try:
            raw = storage.get_setting("ui.roi")
        except Exception:
            raw = None
        self.ready.set_roi(self._parse_roi(raw))
        try:
            fl = storage.get_setting("ui.finish_line_x")
        except Exception:
            fl = None
        if fl is None:
            fl = self.config.section("ui")["finish_line_x"]
        try:
            self.ready.set_finish_line(float(fl))
        except (TypeError, ValueError):
            self.ready.set_finish_line(0.5)

    @staticmethod
    def _parse_roi(text):
        if not text:
            return None
        try:
            x, y, w, h = (float(v) for v in str(text).split(","))
        except (TypeError, ValueError):
            return None
        return (x, y, w, h)

    def _set_trigger_label(self) -> None:
        trig = self.config.section("trigger")
        end = keycode_names(trig["end_keycodes"])
        device = trig["device_path"] or "Qt fallback"
        if self._single_key_mode():
            label = (f"First press starts the race; each press after records a "
                     f"crossing ({device}). {end} or Esc to disarm.")
        else:
            label = f"({device}). {end} or Esc to disarm."
        self.armed.set_trigger_label(label)

    def _single_key_mode(self) -> bool:
        """True when the same evdev keycode drives both start and crossing
        (single-key armed first-press = t0 flow, spec §5.3)."""
        trig = self.config.section("trigger")
        cross = {int(c) for c in trig["crossing_keycodes"]}
        start = {int(c) for c in trig["start_keycodes"]}
        return bool(cross & start)

    def _install_keymap(self) -> None:
        """Build one application shortcut per distinct ``KEYMAP`` key (step 3.3).

        ApplicationShortcut context: these never lose to a focused button (§4).
        Each distinct key maps to one action across every state, so a single
        QShortcut per key is enough; ``_enable_shortcuts`` turns on exactly the
        ones the current state lists."""
        self._shortcuts: dict[str, QShortcut] = {}
        for keys in KEYMAP.values():
            for k in keys:
                if not k.shortcut or k.key in self._shortcuts:
                    continue
                sc = QShortcut(QKeySequence(k.key), self,
                               context=Qt.ApplicationShortcut)
                sc.activated.connect(getattr(self, k.action))
                self._shortcuts[k.key] = sc
        app = QApplication.instance()
        if app is not None:
            # Bound method, not a lambda: Qt drops the connection when this
            # window is destroyed instead of calling into a dead object.
            app.focusChanged.connect(self._focus_changed)

    def _focus_changed(self, _old=None, _new=None) -> None:
        self._enable_shortcuts()

    def _enable_shortcuts(self, state: AppState | None = None) -> None:
        """Enable exactly the shortcuts the current state lists, and silence the
        typable ones while a QLineEdit has focus (§4) so bow numbers arrive."""
        state = self._last_state if state is None else state
        typing = isinstance(QApplication.focusWidget(), QLineEdit)
        keys = KEYMAP.get(state, [])
        active = {k.key for k in keys if k.shortcut}
        typable = {k.key for k in keys if k.shortcut and k.typable}
        if self._cal_dialog is not None:
            active -= _CALIBRATION_KEYS
        for key, shortcut in self._shortcuts.items():
            shortcut.setEnabled(key in active and not (typing and key in typable))

    def _rebuild_keybar(self, state: AppState) -> None:
        kb = self.keybar
        kb.clear()
        for k in KEYMAP.get(state, []):
            if not k.show or not self._feature_on(k.feature):
                continue
            # A click on the F12 cap has no evdev twin, so it always works.
            action = "_end_clicked" if k.action == "_end_key" else k.action
            callback = None if action == "_noop" else getattr(self, action)
            kb.add(k.key, k.label, k.hot, callback)
        note = self._note_for(state)
        if note:
            kb.set_note(note)

    def _feature_on(self, feature: str | None) -> bool:
        """A cap tied to an optional feature (``[voice]``) hides when it is off."""
        return feature is None or bool(self.config.section(feature)["enabled"])

    def _note_for(self, state: AppState) -> str:
        if state == AppState.RECORDING:
            return self._grab_note()
        if state == AppState.ARMED:
            end = keycode_names(self.config.section("trigger")["end_keycodes"])
            return (f"Trigger device grabbed while armed — {end} or Esc disarms "
                    "and releases it, then quit normally.")
        return KEYBAR_NOTE.get(state, "")

    def _apply_keymap(self, state: AppState) -> None:
        self._rebuild_keybar(state)
        self._enable_shortcuts(state)

    # ---------------------------------------------------------- keymap actions
    def _noop(self) -> None:
        """Informational key-bar cap (REVIEW arrows / Tab / Del): no shortcut."""

    def _undo_last(self) -> None:
        self.controller.undo_last()

    def _end_key(self) -> None:
        # With the trigger lost the end listener may be gone too: accept Qt's
        # F12 as well. If both arrive, the second only toasts "end ignored".
        if self.end_evdev_active and self.trigger_lost is None:
            return
        self._end_clicked()

    def _end_clicked(self) -> None:
        self.on_evdev_end(time.monotonic(), 88)

    def _qt_timing_blocked(self) -> bool:
        """A Qt timestamp must never stand in for a kernel one (§5.3), and
        losing the trigger device does not bring the Qt fallback back."""
        return self.evdev_active or self.trigger_lost is not None

    def _armed_start_clicked(self) -> None:
        if self._qt_timing_blocked():
            return  # use the trigger device; Qt must not supply the timestamp
        self.on_evdev_start(time.monotonic())

    def _start_key(self) -> None:
        if self._qt_timing_blocked():
            return
        self.on_evdev_start(time.monotonic())

    def _crossing_key(self) -> None:
        if self._qt_timing_blocked():
            return
        self.controller.record_crossing(time.monotonic())

    def _move_up(self) -> None:
        self.roster_view.move_selected(-1)

    def _move_down(self) -> None:
        self.roster_view.move_selected(1)

    # ---------------------------------------------------------------- state band
    def _health_labels(self) -> list[str]:
        return ["Stream", "Δ latency", "Disk"]

    def _update_health(self) -> None:
        _, fps, _ = self.buffer.health()
        free = shutil.disk_usage(self.config.data_root).free / 1e9
        self.band.set_health(self._health_labels())
        self.band.set_health_value("Stream", f"{fps:.1f} fps",
                                   styles.GREEN_TEXT if fps > 0 else styles.RED_TEXT)
        self.band.set_health_value("Disk", f"{int(free)} GB")
        lag = self._cal_latency_ms()
        self.band.set_health_value(
            "Δ latency", f"{lag:.0f} ms" if lag else "—")

    def _cal_latency_ms(self) -> float | None:
        cal = Calibration.load(self.config.data_root)
        return (cal.latency_median_ms
                if cal is not None and cal.has_latency else None)

    # ------------------------------------------------------------------- status
    def _update_status(self) -> None:
        self._update_health()
        self._recompute_state()

    def _derive(self) -> AppState:
        alive, _fps, _age = self.buffer.health()
        return derive_state(self.session, alive, self._cal_ok)

    def _recompute_state(self) -> None:
        # Calibration is only gateable in water mode; screen mode cancels
        # latency entirely and needs no calibration file (§5.4, §8).
        if self.config.section("timing")["viewing_mode"] == "screen":
            self._cal_ok, self._cal_detail = True, ""
        # Re-check calibration ~every 3 s (decodes a frame for resolution).
        elif time.monotonic() - self._cal_check_at >= 3.0:
            self._cal_check_at = time.monotonic()
            self._cal_ok, self._cal_detail = calibration_status(self.config, self.buffer)
        state = self._derive()
        if state != self._last_state:
            self._apply_state(state)
        else:
            # keep the band race name / fix fresh even if state unchanged
            self._refresh_band(state)

    # States where the stored race is the one on screen (still meaningful to show
    # its name). In READY/ARMED the band should reflect the NEXT race from the
    # dropdown, not the one that just finished (controller.race_id is not cleared
    # when a race ends).
    _ACTIVE_RACE_STATES = (AppState.RECORDING, AppState.RACE_OVER, AppState.REVIEW)

    def _race_name(self, state: AppState) -> str:
        if state in self._ACTIVE_RACE_STATES and self.controller.race_id is not None:
            row = self.controller.storage.get_race(self.controller.race_id)
            if row:
                return format_display(row["race_no"], row["heat_no"], row["name"])
        return self.ready.current_race_name()

    def _refresh_band(self, state: AppState) -> None:
        fix = ""
        if state == AppState.STREAM_DOWN:
            fix = "No frames arriving — check the camera app and the USB cable"
        elif state == AppState.RECALIBRATE:
            fix = f"{self._cal_detail} — press C to calibrate"
        self.band.set_state(state, self._race_name(state), fix)

    # ---------------------------------------------------------------- apply state
    def _refresh_race_selector(self) -> None:
        """Re-read recorded races so completed ones turn gray immediately,
        without disturbing the operator's current selection (overwrite stays
        available)."""
        self.ready.refresh_recorded(recorded_keys(self.controller.storage))

    def _apply_state(self, state: AppState) -> None:
        self._last_state = state
        # Draw-zoom is a READY-only gesture. If the operator armed/started while
        # it was pending, drop it so the next Esc is not swallowed by it.
        if (state not in (AppState.READY, AppState.STREAM_DOWN)
                and self.ready.preview.is_zoom_draw()):
            self.ready.preview.cancel_zoom_draw()
        # A state transition means the previous warning's context is gone:
        # drop any sticky toast (e.g. the persistent "Armed…" hint, calibration
        # mismatch) so it can't linger past when it stopped being relevant.
        self.toast.dismiss()
        pages = {
            AppState.READY: self.ready, AppState.ARMED: self.armed,
            AppState.RECORDING: self.recording,
            AppState.RACE_OVER: self.race_over, AppState.REVIEW: self._review_screen,
        }
        page = pages.get(state)
        if state in (AppState.STREAM_DOWN, AppState.RECALIBRATE):
            page = self.ready
        if page is not None and self.center.currentWidget() is not page:
            self.center.setCurrentWidget(page)

        if (self._transcription is not None
                and state in (AppState.ARMED, AppState.RECORDING)):
            self._transcription.cancel()   # the race gets the CPU

        # the race screen runs its own clock timer between begin() and end()
        if state == AppState.RECORDING:
            self.recording.begin(self.controller.t0)
            self.recording.focus_scratchpad()
        else:
            self.recording.end()
            # Drop any number typed but never committed so it cannot leak into
            # the next race's first crossing.
            if self.scratchpad is not None:
                self.scratchpad.clear_field()

        self._refresh_band(state)
        self._apply_keymap(state)
        if state == AppState.READY:
            if self._advance_race_default:
                # A race just finished: jump the default to the next race in the
                # roster that is not yet recorded (skipping the one we just ran).
                self.ready.select_first_unrecorded()
                self._advance_race_default = False
            self._refresh_race_selector()
            self.ready.set_checks(self._pre_race_checks())
            self.ready.set_lag(self._measure_lag())
        self.state_changed.emit(state)

    def _grab_note(self) -> str:
        trig = self.config.section("trigger")
        dev = trig["device_path"] or "Qt fallback"
        grabbed = "trigger device grabbed" if trig["grab_device"] else "grab disabled"
        return f"{grabbed} · {dev}"

    def _trigger_check(self) -> dict:
        device = self.config.section("trigger")["device_path"]
        if self.trigger_lost is not None:
            return {"mark": "✗", "label": "Trigger device",
                    "detail": "LOST · reconnect, restart the app",
                    "accent": styles.RED}
        if self.evdev_active:
            return {"mark": "✓", "label": "Trigger device",
                    "detail": device or "—", "accent": styles.GREEN}
        # No path here: a by-id name plus this text overflows the fixed column.
        why = "device not opened" if device else "no device set"
        return {"mark": "!", "label": "Trigger device",
                "detail": f"{why} · Qt keys, degraded timing",
                "accent": styles.AMBER}

    def _pre_race_checks(self) -> list[dict]:
        alive, fps, _ = self.buffer.health()
        disk = shutil.disk_usage(self.config.data_root).free / 1e9
        checks = [
            {"mark": "✓" if alive else "✗", "label": "MJPEG stream",
             "detail": f"{fps:.1f} fps",
             "accent": styles.GREEN if alive else styles.RED},
            {"mark": "✓", "label": "Calibration Δ",
             "detail": self._cal_detail or "ok", "accent": styles.GREEN},
            self._trigger_check(),
            {"mark": "✓", "label": "Disk headroom", "detail": f"{int(disk)} GB free",
             "accent": styles.GREEN},
        ]
        lag = self._measure_lag()
        if lag is not None and lag >= 0.3:
            checks.append({"mark": "!", "label": "Preview lag",
                           "detail": f"+{lag:.1f} s · framing only",
                           "accent": styles.AMBER})
        return checks

    def _measure_lag(self) -> float | None:
        # In screen mode the calibration measured glass-to-screen lag directly.
        if self.config.section("timing")["viewing_mode"] != "screen":
            return None
        return self._cal_latency_ms() / 1000.0 if self._cal_latency_ms() else None

    # -------------------------------------------------------------------- events
    def _scratch_arm_block(self) -> str | None:
        """Why the scratchpad forbids arming, or None when it is safe.

        Operator 2 types on the laptop keyboard for the whole heat, so the
        trigger must be an external evdev button (§13.3). An empty
        ``device_path`` means the Qt fallback, which the scratchpad cannot use:
        the focused field would swallow the SPACE/Enter shortcut keys."""
        if self.scratchpad is None:
            return None
        from ..trigger import is_internal_keyboard
        device = self.config.section("trigger")["device_path"]
        if not device:
            return ("Scratchpad needs the external trigger button: "
                    "[trigger] device_path is empty (§13.3).")
        if not self.evdev_active:
            # The path is set but no listener was built (device unplugged,
            # evdev missing): the Qt fallback's SPACE/Return are typable and
            # stand down while the field has focus, so no crossing could be
            # recorded.
            return ("Scratchpad needs the external trigger button: "
                    f"{device} could not be opened (Qt fallback) (§13.3).")
        if is_internal_keyboard(device):
            return ("Scratchpad needs the external trigger button: "
                    "[trigger] device_path is the laptop keyboard (§13.3).")
        return None

    def _calibration_blocks(self) -> bool:
        """Toast and return True while the calibration dialog is open: it takes
        the trigger presses and can cover the whole screen mid-race."""
        if self._cal_dialog is None:
            return False
        self._show_toast("Close the calibration window first.")
        return True

    def _arm_start(self) -> None:
        if self.session.phase is Phase.ARMED:
            return
        if self._calibration_blocks():
            return
        if self._advance_race_default and self.session.phase in (Phase.IDLE,
                                                                 Phase.RACE_OVER):
            # A race just finished: advance the default to the next unrecorded
            # race even when arming straight from RACE_OVER (without passing
            # READY, which is where _apply_state would otherwise do this).
            self.ready.select_first_unrecorded()
            self._advance_race_default = False
        # With no stream, start_race auto-degrades to timing-only (§6.5), so
        # arming is allowed in STREAM_DOWN. RECALIBRATE (stream up, stale Δ) is
        # still blocked: start_race's calibration gate will refuse it anyway.
        if self._last_state == AppState.RECALIBRATE:
            self._show_toast("Calibration no longer matches the stream — "
                             "press C to re-calibrate.")
            return
        blocked = self._scratch_arm_block()
        if blocked is not None:
            self._show_toast(blocked)
            return
        try:
            self.session.arm()
        except SessionError as exc:
            self._show_toast(str(exc))
            return
        trig = self.config.section("trigger")
        start_keys = keycode_names(trig["start_keycodes"])
        device = trig["device_path"] or "keyboard"
        self._recompute_state()
        if self._single_key_mode():
            self._show_toast(f"Armed. First press on {start_keys} starts the race; "
                             f"each press after records a crossing ({device}).",
                             timeout_ms=0)
        else:
            self._show_toast(f"Armed. Press {start_keys} on the trigger device "
                             f"({device}) to start.", timeout_ms=0)

    def on_evdev_start(self, t_press: float) -> None:
        if (self.press_hook is not None
                and self.session.phase not in (Phase.ARMED, Phase.RECORDING)):
            self.press_hook(t_press)
            return
        if self.session.phase is not Phase.ARMED:
            return
        # WP7: an unlisted race records under a provisional (timestamp) key with
        # null race_no/heat_no, identified once afterwards in review.
        race, is_unlisted = self.ready.current_selection()
        try:
            self.controller.start_race(
                t_press, name=race.name,
                race_no=None if is_unlisted else race.race_no,
                heat_no=None if is_unlisted else race.heat_no)
        except (CalibrationError, RaceStateError, sqlite3.Error) as exc:
            # start_race refuses (calibration mismatch, already running, or a
            # prior race never ended) or the race row could not be written. Surface it without a modal (§7.5) and
            # fall back to IDLE, exactly as the pre-Session code disarmed.
            self._show_toast(f"Race NOT started: {exc}"
                             if isinstance(exc, sqlite3.Error) else str(exc))
            self.session.disarm()
            self._recompute_state()
            return
        if self.controller.running:
            self.session.race_started(self.controller.race_id)
            self.recording.clear_captures()
            # A new race supersedes the startup "un-ended race" offer.
            self._clear_resume_banner()
        self._recompute_state()

    def on_evdev_crossing(self, t_press: float, code: int, suspect: bool = False) -> None:
        if (self.press_hook is not None
                and self.session.phase not in (Phase.ARMED, Phase.RECORDING)):
            self.press_hook(t_press)
            return
        # Single-key flow (§5.3): when the trigger key is armed, the first press
        # IS t0 (start). On the main thread via the bridge, so reading the
        # session phase here is safe. Once a race is running, every press is a
        # crossing.
        if self.session.phase is Phase.ARMED:
            self.on_evdev_start(t_press)
            return
        self.controller.record_crossing(t_press, debounce_suspect=suspect)

    def on_evdev_end(self, t_press: float, code: int = 0) -> None:
        if self.session.phase is Phase.ARMED:
            # Escape hatch while armed: the trigger keyboard is grabbed, so the
            # Qt shortcuts (Esc / Ctrl+Q) are unreachable. The END key disarms
            # and releases the grab back to READY, where normal quit works.
            # Timing is unaffected — this is the pre-race ARMED state, and the
            # RECORDING end path below is untouched.
            try:
                self.session.disarm()
            except SessionError:
                return
            self._recompute_state()
            self._show_toast("Disarmed. Keyboard released.")
            return
        if code == 1:
            # KEY_ESC while recording: ignore so accidental Esc does not end a race.
            return
        self._end_race()

    def _end_race(self) -> None:
        self.controller.end_race()

    def on_race_ended(self, race_id: int) -> None:
        if self.session.phase is Phase.RECORDING:
            self.session.race_ended(race_id)
        caps = self.controller.storage.captures_for_race(race_id)
        self.race_over.set_summary(list(caps), self._start_text(race_id))
        self._advance_race_default = True
        self.ready.reset_provisional()
        self._refresh_race_selector()
        self._recompute_state()
        if self.scratchpad is not None:
            # Read the committed counts, not the widget/last-event state: the
            # final ``scratch_changed`` is delivered through the bridge after
            # this synchronous call, so the widget can lag by one recompute.
            typed, crossings = self.controller.storage.scratch_counts(race_id)
            if typed != crossings:
                self._show_toast(
                    f"Scratchpad: {typed} typed / {crossings} crossings — "
                    "fix bow numbers in review", timeout_ms=0)

    def _start_text(self, race_id: int) -> str:
        row = self.controller.storage.get_race(race_id)
        t0_wall = row["t0_wall"] if row else None
        return local_hms(t0_wall) if t0_wall is not None else "—"

    def on_capture(self, cap) -> None:
        primary = getattr(cap, "primary_image", None)
        self.recording.add_capture({
            "sequence": cap.sequence,
            "elapsed_s": cap.elapsed_s,
            "elapsed_source": getattr(cap, "elapsed_source", "press"),
            "image_path": str(self.config.data_root / primary) if primary else None,
            "image_flag": cap.image_flag,
            "suspect": cap.debounce_suspect,
        })

    def on_image_ready(self, sequence: int, path: str) -> None:
        self.recording.update_image(sequence, str(self.config.data_root / path))

    def on_capture_deleted(self, sequence: int) -> None:
        self.recording.remove_capture(sequence)

    # ---------------------------------------------------------------- review
    def _open_review(self, race_id: int | None = None) -> None:
        if race_id is None:
            race_id = self.session.focused_race_id or self.controller.race_id
        if race_id is None:
            return
        try:
            self.session.open_review(race_id)
        except SessionError as exc:
            self._show_toast(str(exc))
            return
        if self._review_screen is None:
            self._review_screen = ReviewScreen(self.controller, self.config.data_root,
                                               race_id=race_id,
                                               transcription=self._transcription)
            self.center.addWidget(self._review_screen)
            self._review_screen.edit_race_requested.connect(self.roster_view.edit_race)
            self._review_screen.notify.connect(self._show_toast)
        elif self._review_screen.race_id != race_id:
            self._review_screen.race_id = race_id
        self._review_screen.load_captures()
        self._recompute_state()
        self._review_screen.setFocus()

    def _close_review(self) -> None:
        if self._review_screen is not None:
            self._review_screen.stop_playback()
        race_id = self.session.focused_race_id
        if race_id is not None:
            self.controller.storage.mark_race_reviewed(race_id)
        try:
            self.session.close_review()
        except SessionError as exc:
            self._show_toast(str(exc))
            return
        if self.session.phase is Phase.RACE_OVER and race_id is not None:
            caps = self.controller.storage.captures_for_race(race_id)
            self.race_over.set_summary(list(caps), self._start_text(race_id))
        self._recompute_state()

    # Review keybar caps forward to the review screen's selected crossing
    # (plan step 7.2). The keys themselves are handled by the screen's
    # keyPressEvent, so these exist for the clickable key-bar caps and to keep
    # every KEYMAP action resolving to a real MainWindow method.
    def _review_remove(self) -> None:
        if self._review_screen is not None:
            self._review_screen.remove_selected()

    def _review_restore(self) -> None:
        if self._review_screen is not None:
            self._review_screen.restore_selected()

    def _review_undo(self) -> None:
        if self._review_screen is not None:
            self._review_screen.undo_delete()

    def _review_clone(self) -> None:
        if self._review_screen is not None:
            self._review_screen.clone_selected()

    def _review_time_from_press(self) -> None:
        if self._review_screen is not None:
            self._review_screen.reset_selected_time()

    def _review_play(self) -> None:
        if self._review_screen is not None:
            self._review_screen.play_selected()

    def _review_transcribe(self) -> None:
        if self._review_screen is not None:
            self._review_screen.transcribe()

    def _review_accept(self) -> None:
        if self._review_screen is not None:
            self._review_screen.accept_suggestion()

    # ---------------------------------------------------------------- actions
    def _on_race_selected(self, row) -> None:
        if self._last_state == AppState.RACE_OVER:
            self.session.dismiss()
            self._recompute_state()

    def _next_race(self) -> None:
        if self._last_state == AppState.READY:
            self.ready.next_race()
        elif self._last_state == AppState.RACE_OVER:
            self.ready.next_race()
            self.session.dismiss()
            self._recompute_state()
        else:
            self._show_toast("Next race only in Ready / Race-over.")

    def _on_r(self) -> None:
        """R: from RACE_OVER open REVIEW (no-op elsewhere — race summary was
        folded into Load race)."""
        if self._last_state == AppState.RACE_OVER:
            self._open_review()

    def _load_selected_race(self) -> None:
        """L: reload the race selected in the next-race dropdown into the
        RACE_OVER window, so its summary and crossings can be reviewed (R) or
        copied (E) without re-arming. Only recorded races can be loaded."""
        if self._last_state not in (AppState.READY, AppState.STREAM_DOWN,
                                    AppState.RECALIBRATE):
            self._show_toast("Load race only in Ready.")
            return
        race, is_unlisted = self.ready.current_selection()
        if race is None or is_unlisted:
            self._show_toast("Select a recorded race to load.")
            return
        target = None
        for row in self.controller.storage.all_races():
            if race_key(row["race_no"], row["heat_no"], row["name"]) == race.key:
                target = row
        if target is None:
            self._show_toast("This race isn't recorded yet — arm and run it first.")
            return
        try:
            self.session.load_race(target["id"])
        except SessionError as exc:
            self._show_toast(str(exc))
            return
        caps = self.controller.storage.captures_for_race(target["id"])
        self.race_over.set_summary(list(caps), self._start_text(target["id"]))
        self._recompute_state()

    def _on_e(self) -> None:
        """E: edit the selected/under-review race; export in Race-over."""
        if self._last_state == AppState.RACE_OVER:
            self._export()
        elif self._last_state == AppState.REVIEW:
            self.roster_view.edit_race()
        else:
            self.roster_view.open_rename()

    def _toggle_about(self) -> None:
        # The trigger keyboard is grabbed while armed or recording: nothing may
        # cover the clock or the last-capture panel mid-race (§7.5).
        if self._last_state in (AppState.ARMED, AppState.RECORDING):
            self._show_toast("About is unavailable during a race — F12 ends it.")
            return
        if self.about.toggle():
            self.about.setGeometry(self.centralWidget().rect())

    def _calibrate(self) -> None:
        # The trigger keyboard is grabbed while armed or recording: a
        # full-screen counter (and the modal message boxes it raises) must never
        # cover the clock or block the trigger path mid-race (§7.5).
        if self._last_state in (AppState.ARMED, AppState.RECORDING):
            self._show_toast("Calibration is unavailable during a race — F12 ends it.")
            return
        if self._cal_dialog is not None:
            # Hidden means a full-screen counter/stimulus is running on top.
            if self._cal_dialog.isVisible():
                self._cal_dialog.raise_()
                self._cal_dialog.activateWindow()
            return
        dlg = CalibrationDialog(self.buffer, self.config.data_root, self.config,
                                self, evdev=self.evdev_active)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dlg.notify.connect(self._show_toast)
        self._cal_dialog = dlg
        self.press_hook = dlg.on_press
        self._enable_shortcuts()
        # ``finished`` covers every close of the visible dialog, ``destroyed``
        # one that is closed while hidden for a full-screen run.
        dlg.finished.connect(lambda *_: self._calibration_closed(dlg))
        dlg.destroyed.connect(lambda *_: self._calibration_closed(dlg))
        dlg.show()

    def _calibration_closed(self, dlg) -> None:
        # ``destroyed`` arrives late: ignore it once a newer dialog is open.
        if self._cal_dialog is not dlg:
            return
        self._cal_dialog = None
        self.press_hook = None
        self._enable_shortcuts()

    def _export(self) -> None:
        race_id = self.session.focused_race_id or self.controller.race_id
        if race_id is None:
            self._show_toast("No race to export yet.")
            return
        tsv, markup = clipboard_data(self.controller.storage, race_id)
        cb = QApplication.clipboard()
        cb.setMimeData(_ExcelMimeData(tsv, markup))
        self._show_toast("Copied to clipboard — paste into Excel.")

    def _export_html(self) -> None:
        # Renders the whole database on the GUI thread: never mid-race.
        if self.session.phase in (Phase.ARMED, Phase.RECORDING):
            self._show_toast("Can't export while armed or recording.")
            return
        stamp = time.strftime("%Y%m%d-%H%M")
        out = self.config.data_root / f"export_{stamp}.html"
        try:
            export_all_html(self.controller.storage, out)
        except OSError as exc:
            self._show_toast(f"Export failed: {exc}")
            return
        self._show_toast(f"Saved full database to {out}")

    def shutdown(self) -> None:
        """Stop the window's own background work (main.shutdown, on quit)."""
        if self._transcription is not None:
            self._transcription.shutdown()

    def _quit(self) -> None:
        self.close()

    def closeEvent(self, event):  # noqa: N802
        dlg = self._cal_dialog
        if dlg is not None:
            # Ends a full-screen run too: its parentless window would outlive us.
            dlg.close()
            self._calibration_closed(dlg)
        super().closeEvent(event)

    def _focus_filter(self) -> None:
        if self._last_state in (AppState.READY, AppState.STREAM_DOWN,
                                AppState.RECALIBRATE):
            self.ready.begin_filter()

    def _end_unlisted(self) -> None:
        if self._last_state in (AppState.READY, AppState.STREAM_DOWN,
                                AppState.RECALIBRATE):
            self.ready.end_select_unlisted()

    def _esc(self) -> None:
        if self.about.isVisible():
            self.about.close_about()
            return
        if self.ready.preview.is_zoom_draw():
            self.ready.preview.cancel_zoom_draw()
            return
        if self.ready._filter_active:
            self.ready.clear_filter()
            return
        if self.session.phase is Phase.REVIEW:
            self._close_review()
        elif self.session.phase is Phase.ARMED:
            self.session.disarm()
            self._recompute_state()
        elif self.session.phase is Phase.RACE_OVER:
            self.session.dismiss()
            self._recompute_state()
        # No fallback: Esc never quits the application. Only Ctrl+Q does.

    def _persist_setting(self, key: str, value) -> None:
        """Best-effort UI-setting write (spec §13.3).

        A cosmetic setting is never worth crashing on: a momentarily locked DB
        (e.g. an export in flight) reports once via the banner and leaves the
        on-screen value in place, matching ``_restore_ui_settings``."""
        try:
            self.controller.storage.set_setting(key, value)
        except Exception as exc:
            self._show_toast(f"Couldn't save {key.split('.')[-1]} setting: {exc}")

    def _finish_line_changed(self, x: float) -> None:
        # Persist to the meta table (spec §13.3); no _touch, so the web ETag
        # does not churn for a cosmetic setting.
        self._persist_setting("ui.finish_line_x", f"{x:.4f}")

    def _roi_changed(self, roi) -> None:
        """Persist the zoom ROI; display-only, so no results timestamp moves."""
        if roi is None:
            self._persist_setting("ui.roi", None)
        else:
            self._persist_setting(
                "ui.roi", ",".join(f"{v:.4f}" for v in roi))
        # A zoom change is only editable in READY/STREAM_DOWN, where the race
        # and review screens are not visible; the next show re-decodes through
        # load_view. A repaint is enough to keep anything already on screen
        # from showing a stale crop.
        self.recording.update()
        if self._review_screen is not None:
            self._review_screen.update()

    def _zoom_draw(self) -> None:
        if self._last_state in (AppState.READY, AppState.STREAM_DOWN):
            self.ready.begin_zoom_draw()

    def _zoom_reset(self) -> None:
        if self._last_state in (AppState.READY, AppState.STREAM_DOWN):
            self.ready.reset_zoom()

    # -------------------------------------------------------------------- toast
    def _show_toast(self, msg: str, timeout_ms: int = 6000) -> None:
        self._toast_initialized = True
        self.toast.show_message(msg, timeout_ms)
        self.toast.reposition(self.ready.width(), self.ready.height())

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        if self._toast_initialized:
            self.toast.reposition(self.ready.width(), self.ready.height())
        if self.about.isVisible():
            self.about.setGeometry(self.centralWidget().rect())

    # ----------------------------------------------------------- trigger lost
    def on_trigger_lost(self, reason: str) -> None:
        """The evdev timing device died (main.py, via a queued signal).

        Shows a banner that stays until the app is restarted, in every state
        including a running race, and fails the pre-race check."""
        self.trigger_lost = reason
        if self._trigger_banner is not None:
            self.banner_host.remove(self._trigger_banner)
        self._trigger_banner = Banner(
            styles.RED,
            "Trigger device lost — crossings are NOT being recorded",
            f"{reason}. Reconnect it and restart the app (Ctrl+Q): a running "
            "race can be resumed. F12 still ends the race.")
        self.banner_host.add_banner(self._trigger_banner)
        self.ready.set_checks(self._pre_race_checks())

    def on_end_device_lost(self, reason: str) -> None:
        """The separate end-key device died; timing is unaffected. Qt's F12 was
        silenced in favour of that device, so hand F12 back to it."""
        self.end_evdev_active = False
        self._show_toast(f"End-key device lost ({reason}). Crossings are still "
                         "recorded; end the race with F12 on another keyboard "
                         "or the F12 button on screen.", timeout_ms=0)

    # ----------------------------------------------------------------- resume
    def offer_resume(self, race_id: int) -> None:
        """Startup prompt for a race left un-ended (plan step 3.5, N4). Non-modal:
        the operator may resume timing or discard the incomplete race."""
        self._resume_banner = Banner(
            styles.AMBER,
            f"Race {race_id} was not ended — Resume / Discard",
            "The app was closed mid-race. Resume continues timing; "
            "Discard marks the race finished.",
            [("Resume", lambda: self._resume_race(race_id)),
             ("Discard", lambda: self._discard_race(race_id))])
        self.banner_host.add_banner(self._resume_banner)

    def _clear_resume_banner(self) -> None:
        if self._resume_banner is not None:
            self.banner_host.remove(self._resume_banner)
            self._resume_banner = None

    def _resume_race(self, race_id: int) -> None:
        # The banner lingers until dismissed, so the operator can be well past
        # startup when they click Resume. Never let it hijack a race already on
        # screen (or leave the session in an illegal phase).
        if self.controller.running or self.session.phase is not Phase.IDLE:
            self._show_toast("Can't resume — a race is already on screen.")
            return
        if self._calibration_blocks():
            return
        blocked = self._scratch_arm_block()
        if blocked is not None:
            self._show_toast(blocked)
            return
        self._clear_resume_banner()
        self.controller.resume_race(race_id)
        root = self.config.data_root
        self.recording.load_captures([{
            "sequence": c["sequence"],
            "elapsed_s": c["elapsed_s"],
            "elapsed_source": c["elapsed_source"],
            "image_path": str(root / c["primary_image"]) if c["primary_image"] else None,
            "image_flag": c["image_flag"],
            "suspect": bool(c["debounce_suspect"]),
            "bow": c["bow_number"] or "",
        } for c in self.controller.storage.captures_for_race(race_id)])
        self.session.arm()
        self.session.race_started(race_id)
        self._recompute_state()

    def _discard_race(self, race_id: int) -> None:
        self._clear_resume_banner()
        self.controller.storage.mark_race_ended(race_id, None)
        self._refresh_race_selector()
