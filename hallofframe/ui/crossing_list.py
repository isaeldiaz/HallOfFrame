"""Crossing list widget (spec §7.3, §13.2).

One class for both the read-only race screen and the editable review screen.
Rows are always ordered **fastest at top, slowest at bottom** (spec §7.3, decided
2026-10-06, §13.2) — there is deliberately no ``order`` argument and no config
key, so the configurable ordering that caused the confusion cannot come back.

One row per crossing: position (fastest-first rank, not the DB ``sequence``),
thumbnail, elapsed (mono), a word flag column, and — only when ``editable`` —
inline bow-number and elapsed-time fields.

Flags use words, not punctuation: ``NO IMAGE`` (missing), ``APPROX``
(approximate), ``DOUBLE?`` (debounce suspect).
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtGui import QFont, QPixmap
from PySide6.QtWidgets import (QFrame, QGraphicsOpacityEffect, QHBoxLayout,
                               QLabel, QLineEdit, QScrollArea, QVBoxLayout,
                               QWidget)

from ..render import flag_word as flag_text, format_elapsed
from . import styles
from .images import load_view

# Thumbnail box (w, h): the read-only race-screen list is a little larger than
# the review list, which has two edit fields competing for the row width.
THUMB_W, THUMB_H = 104, 66
EDIT_THUMB_W, EDIT_THUMB_H = 92, 58


def flag_word(image_flag: str | None, suspect: bool) -> tuple[str, str]:
    """(word, colour) for a capture's flag column."""
    word = flag_text(image_flag, suspect)
    return word, (styles.AMBER_TEXT if word else styles.TEXT_DIM)


# Which datum produced a crossing's published time, shown as a small suffix
# after the time: nothing for a frame-bound time, ·p for a raw press time, ·m
# for a typed one. The tooltip spells the suffix out (spec §6.5, §7.3).
SOURCE_SUFFIX = {"press": "·p", "manual": "·m", "frame": ""}
SOURCE_TIP = {
    "press": "Time from the button press — not yet frame-bound.",
    "manual": "Time typed in review.",
    "frame": "Time follows the selected frame.",
}


def source_suffix(source: str | None) -> str:
    return SOURCE_SUFFIX.get(source or "press", "")


def source_tip(source: str | None) -> str:
    return SOURCE_TIP.get(source or "press", "")


class _Thumb(QWidget):
    """Letterboxed placeholder that shows the photo when available."""

    def __init__(self, w: int, h: int, parent=None):
        super().__init__(parent)
        self.setFixedSize(w, h)
        self.setStyleSheet(f"background:{styles.LETTERBOX};")
        self._pm: QPixmap | None = None

    def set_thumb(self, pm: QPixmap | None) -> None:
        self._pm = pm
        self.update()

    def paintEvent(self, event):  # noqa: N802
        from PySide6.QtGui import QPainter
        p = QPainter(self)
        p.fillRect(self.rect(), styles.LETTERBOX)
        if self._pm is not None:
            x = (self.width() - self._pm.width()) // 2
            y = (self.height() - self._pm.height()) // 2
            p.drawPixmap(x, y, self._pm)
        p.end()


class _BowEdit(QLineEdit):
    """Bow-number field; Enter or Tab commits and requests advance.

    Shift+←/→ step the crossing's frame and ↑/↓ move the selection, so the
    operator is never locked out of navigation once a field has focus. These
    have to be taken in ``event()``: a focused QLineEdit consumes every key it
    sees before the parent's ``keyPressEvent`` ever runs, which is exactly why
    navigation died after Tab/Enter landed in a field.
    """

    advance = Signal(int)     # sequence (Enter/Tab)
    step_frame = Signal(int)  # +1/-1 (Shift+←/→)
    select_step = Signal(int)  # +1/-1 (↑/↓)
    escape = Signal()          # Esc: release the field, keep the screen
    play = Signal()            # P: play audio (never a valid bow/time char)

    def __init__(self, sequence, *a, **k):
        super().__init__(*a, **k)
        self._seq = sequence
        self.returnPressed.connect(lambda: self.advance.emit(self._seq))

    def event(self, event):
        # Tab has to be taken in event(): QWidget::event() spends it on focus
        # navigation before keyPressEvent() is ever called, so a Tab branch there
        # never runs (it moved focus to the list's scroll area instead of
        # advancing). Leaving the field emits editingFinished, which persists it.
        if event.type() == QEvent.ShortcutOverride and event.key() == Qt.Key_Escape:
            # Claim Esc before the application-wide "back to Ready" shortcut:
            # inside a field it must release the field, not leave REVIEW.
            event.accept()
            return True
        if event.type() == QEvent.KeyPress:
            key = event.key()
            mods = event.modifiers()
            if key == Qt.Key_Escape:
                self.escape.emit()
                return True
            if key in (Qt.Key_Tab, Qt.Key_Backtab):
                self.advance.emit(self._seq)
                return True
            if key == Qt.Key_Left and mods & Qt.ShiftModifier:
                self.step_frame.emit(-1)
                return True
            if key == Qt.Key_Right and mods & Qt.ShiftModifier:
                self.step_frame.emit(1)
                return True
            # Fastest-first list: Up selects the previous (faster) row.
            if key == Qt.Key_Up:
                self.select_step.emit(-1)
                return True
            if key == Qt.Key_Down:
                self.select_step.emit(1)
                return True
            if key == Qt.Key_P and mods == Qt.NoModifier:
                self.play.emit()
                return True
        return super().event(event)


class _TimeEdit(_BowEdit):
    """Editable elapsed-time field (``M:SS.cc``); commits on editingFinished.

    Reuses ``_BowEdit`` so Tab/Enter advance and Shift+←/→/↑/↓ keep working
    while the field has focus. The raw text is emitted; the screen owns parsing
    (via :func:`parse_elapsed`) so invalid input can be reverted there.
    """

    time_committed = Signal(int, str)  # sequence, raw text

    def __init__(self, sequence, *a, **k):
        super().__init__(sequence, *a, **k)
        self.editingFinished.connect(
            lambda: self.time_committed.emit(self._seq, self.text()))

    def focusInEvent(self, event):  # noqa: N802
        super().focusInEvent(event)
        self.selectAll()


class _Row(QWidget):
    """One crossing row; bow and time fields appear only when *editable*."""

    bow_edited = Signal(int, str)
    time_edited = Signal(int, str)

    def __init__(self, data: dict, thumb_w: int, thumb_h: int,
                 editable: bool, show_bow: bool = True, parent=None):
        super().__init__(parent)
        self.sequence = data["sequence"]
        self.elapsed_s = data["elapsed_s"]
        self.editable = editable
        self.deleted = bool(data.get("deleted"))
        self._data = data
        self._selected = False
        self._suggested = data.get("bow_suggested")
        self._base_border = "transparent"
        self.lay = QHBoxLayout(self)
        self.lay.setContentsMargins(28, 12, 28, 12)
        self.lay.setSpacing(20)

        self.seq_lbl = QLabel(f"{self.sequence:03d}")
        self.seq_lbl.setProperty("mono", True)
        self.seq_lbl.setStyleSheet(
            f"font-family:'{styles.FONT_MONO}'; font-size:26px;"
            f" color:{styles.TEXT_DIM}; width:58px;")
        self.lay.addWidget(self.seq_lbl)

        self.thumb = _Thumb(thumb_w, thumb_h)
        self.thumb.set_thumb(
            load_view(data.get("image_path"), QSize(thumb_w, thumb_h)))
        self.lay.addWidget(self.thumb)

        if editable:
            self.time_edit = _TimeEdit(self.sequence,
                                       format_elapsed(self.elapsed_s))
            self.time_edit.setFixedWidth(120)
            self.time_edit.setFixedHeight(46)
            self.time_edit.setAlignment(Qt.AlignCenter)
            self.time_edit.time_committed.connect(
                lambda seq, raw: self.time_edited.emit(seq, raw))
            self.time_edit.setStyleSheet(
                f"QLineEdit{{background:#0b0f12;"
                f" border:1px solid {styles.PANEL_BORDER};"
                f" border-radius:2px; color:{styles.TEXT_PRIMARY};"
                f" font-family:'{styles.FONT_MONO}'; font-size:26px;"
                f" font-weight:500; text-align:center; padding:4px;}}")
            self.lay.addWidget(self.time_edit)
        else:
            self.time_lbl = QLabel(format_elapsed(self.elapsed_s))
            self.time_lbl.setProperty("mono", True)
            self.time_lbl.setStyleSheet(
                f"font-family:'{styles.FONT_MONO}'; font-size:34px;"
                f" font-weight:500; color:{styles.TEXT_PRIMARY};")
            self.lay.addWidget(self.time_lbl)

            if show_bow:
                self.bow_lbl = QLabel(data.get("bow") or "")
                self.bow_lbl.setProperty("mono", True)
                self.bow_lbl.setStyleSheet(
                    f"font-family:'{styles.FONT_MONO}'; font-size:30px;"
                    f" color:{styles.TEXT_PRIMARY};")
                self.bow_lbl.setFixedWidth(90)
                self.bow_lbl.setAlignment(Qt.AlignCenter)
                self.lay.addWidget(self.bow_lbl)

        self.src_lbl = QLabel("")
        self.src_lbl.setProperty("mono", True)
        self.src_lbl.setStyleSheet(
            f"font-family:'{styles.FONT_MONO}'; font-size:14px;"
            f" color:{styles.TEXT_FAINT};")
        self.lay.addWidget(self.src_lbl)
        self.set_source(data.get("elapsed_source"))

        self.lay.addStretch(1)

        word, colour = flag_word(data.get("image_flag"), data.get("suspect"))
        self.flag_lbl = QLabel(word)
        self.flag_lbl.setProperty("mono", True)
        self.flag_lbl.setStyleSheet(
            f"font-family:'{styles.FONT_MONO}'; font-size:14px;"
            f" letter-spacing:.08em; color:{colour};")
        self.flag_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.lay.addWidget(self.flag_lbl)

        if editable:
            self.bow_edit = _BowEdit(self.sequence, data.get("bow") or "")
            self.bow_edit.setPlaceholderText("bow")
            self.bow_edit.setFixedWidth(84)
            self.bow_edit.setFixedHeight(46)
            self.bow_edit.setAlignment(Qt.AlignCenter)
            self.bow_edit.editingFinished.connect(
                lambda: self.bow_edited.emit(self.sequence,
                                             self.bow_edit.text()))
            self.bow_edit.editingFinished.connect(self._restyle_bow)
            # Under the field, not beside it: the panel has no width to spare.
            self.sugg_lbl = QLabel("")
            self.sugg_lbl.setAlignment(Qt.AlignCenter)
            self.sugg_lbl.setFixedWidth(84)
            bow_col = QVBoxLayout()
            bow_col.setSpacing(2)
            bow_col.addWidget(self.bow_edit)
            bow_col.addWidget(self.sugg_lbl)
            self.lay.addLayout(bow_col)
            self.set_highlight(False)
        else:
            self.apply_deleted_style()

    # --- soft-delete presentation ----------------------------------------
    def _strike_widgets(self) -> list:
        """The row's text widgets, which get a strike-through font when deleted."""
        ws = [self.seq_lbl, self.flag_lbl, self.src_lbl]
        if hasattr(self, "time_edit"):
            ws.append(self.time_edit)
        elif hasattr(self, "time_lbl"):
            ws.append(self.time_lbl)
        if hasattr(self, "bow_edit"):
            ws.append(self.bow_edit)
        if hasattr(self, "bow_lbl"):
            ws.append(self.bow_lbl)
        return ws

    def apply_deleted_style(self) -> None:
        """Render a soft-deleted row struck through and dimmed in place.

        Deleted crossings are never hidden in review (plan step 7.2): the row
        stays selectable so ``U`` / ``Shift+Del`` can restore it. The opacity
        effect dims the whole row; the strike-out font marks it as void.
        """
        for w in self._strike_widgets():
            f = QFont(w.font())
            f.setStrikeOut(self.deleted)
            w.setFont(f)
        if self.deleted:
            effect = QGraphicsOpacityEffect(self)
            effect.setOpacity(0.45)
            self.setGraphicsEffect(effect)
        else:
            self.setGraphicsEffect(None)

    def set_deleted(self, deleted: bool) -> None:
        self.deleted = deleted
        self.apply_deleted_style()

    def set_flag(self, image_flag: str | None, suspect: bool) -> None:
        word, colour = flag_word(image_flag, suspect)
        self.flag_lbl.setText(word)
        self.flag_lbl.setStyleSheet(
            f"font-family:'{styles.FONT_MONO}'; font-size:14px;"
            f" letter-spacing:.08em; color:{colour};")

    def set_source(self, source: str | None) -> None:
        """Mark which datum produced the row's time (press / frame / manual)."""
        self.src_lbl.setText(source_suffix(source))
        self.src_lbl.setToolTip(source_tip(source))

    def set_bow(self, text: str | None) -> None:
        """Update the row's bow number (label or edit field)."""
        if self.editable:
            if not self.bow_edit.hasFocus():
                self.bow_edit.setText(text or "")
            self._restyle_bow()
        elif hasattr(self, "bow_lbl"):
            self.bow_lbl.setText(text or "")

    def set_suggestion(self, suggested: str | None) -> None:
        """Show the bow number heard on the recording (§13.3.4), or hide it."""
        self._suggested = suggested
        self._restyle_bow()

    def _disagrees(self) -> bool:
        return (self._suggested is not None
                and self.bow_edit.text().strip() != self._suggested)

    def _restyle_bow(self) -> None:
        """Amber while the suggestion and the bow field differ."""
        self.bow_edit.setStyleSheet(self._bow_style())
        self.sugg_lbl.setVisible(self._suggested is not None)
        self.sugg_lbl.setText(f"heard {self._suggested}")
        colour = styles.AMBER_TEXT if self._disagrees() else styles.TEXT_DIM
        self.sugg_lbl.setStyleSheet(
            f"border:none; font-family:'{styles.FONT_MONO}'; font-size:13px;"
            f" color:{colour};")
        # setStyleSheet may reset the field's font, and with it the strike-through.
        self.apply_deleted_style()

    def _bow_style(self) -> str:
        border = (styles.AMBER if self._disagrees()
                  else styles.BLUE if self._selected else styles.PANEL_BORDER)
        return (f"QLineEdit{{background:#0b0f12; border:1px solid {border};"
                f" border-radius:2px; color:{styles.TEXT_PRIMARY};"
                f" font-family:'{styles.FONT_MONO}'; font-size:24px;"
                " text-align:center; padding:4px;}")

    def set_highlight(self, on: bool) -> None:
        self._selected = on
        border = styles.BLUE if on else self._base_border
        self.setStyleSheet(f"QWidget{{border-left:3px solid {border};"
                           f" background:{styles.PANEL if on else 'transparent'};}}")
        # setStyleSheet may reset the fields' fonts, so the deleted
        # strike-through is re-applied after the highlight style.
        if self.editable:
            self._restyle_bow()
        else:
            self.apply_deleted_style()
        self.update()


class CrossingList(QWidget):
    """Fastest-first crossing list (spec §7.3, §13.2).

    ``editable=True`` adds the inline bow and time fields (review screen);
    ``editable=False`` is the read-only race-screen/RACE_OVER variant. Order is
    fixed: :meth:`_rebuild` sorts by ``elapsed_s`` ascending, on every screen,
    with no parameter to change it.
    """

    bow_edited = Signal(int, str)          # sequence, value
    time_edited = Signal(int, str)         # sequence, raw elapsed text
    delete_requested = Signal(int)         # sequence
    selection_changed = Signal(int)        # sequence
    advance_requested = Signal(int)        # sequence (Enter/Tab in a field)
    step_frame = Signal(int)               # +1/-1 (Shift+←/→ in a field)
    select_step = Signal(int)              # +1/-1 (↑/↓ in a field)
    escape_pressed = Signal()              # Esc in a field: release focus
    play_requested = Signal()              # P in a field: play audio

    def __init__(self, *, editable: bool, show_bow: bool = True, parent=None):
        super().__init__(parent)
        self._editable = editable
        self._show_bow = show_bow
        self._rows: dict[int, _Row] = {}
        self._edits: dict[int, QLineEdit] = {}
        self._selected: int | None = None
        self._positions: dict[int, int] = {}  # sequence -> fastest-first rank

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        header = QHBoxLayout()
        cap = QLabel("Crossings")
        cap.setStyleSheet(
            f"color:{styles.TEXT_DIM}; font-size:15px; letter-spacing:.12em;"
            " text-transform:uppercase;")
        header.addWidget(cap)
        header.addStretch(1)
        right = QLabel("fastest first")
        right.setStyleSheet(f"color:{styles.TEXT_FAINT}; font-size:14px;")
        header.addWidget(right)
        hw = QWidget()
        hw.setStyleSheet(f"background:{styles.PANEL}; border-bottom:1px solid"
                         f" {styles.PANEL_BORDER};")
        hw.setLayout(header)
        hw.setFixedHeight(58)
        lay.addWidget(hw)

        self._host = QWidget()
        self._v = QVBoxLayout(self._host)
        self._v.setContentsMargins(0, 0, 0, 0)
        self._v.setSpacing(0)
        self._v.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self._host)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setFocusPolicy(Qt.NoFocus)
        scroll.setStyleSheet("QScrollArea{background:transparent;}")
        lay.addWidget(scroll, 1)

    # --- public API -------------------------------------------------------
    def set_rows(self, rows: list[dict]) -> None:
        """Replace every row, laying the list out once."""
        self._rows.clear()
        self._edits.clear()
        for data in rows:
            self._make_row(data)
        self._rebuild()

    def add(self, data: dict) -> None:
        self._make_row(data)
        self._rebuild()

    def _make_row(self, data: dict) -> None:
        if self._editable:
            row = _Row(data, EDIT_THUMB_W, EDIT_THUMB_H, True, parent=self._host)
            row.bow_edited.connect(self.bow_edited)
            row.time_edited.connect(self.time_edited)
            row.bow_edit.advance.connect(self.advance_requested)
            row.bow_edit.step_frame.connect(self.step_frame)
            row.bow_edit.select_step.connect(self.select_step)
            row.bow_edit.escape.connect(self.escape_pressed)
            row.bow_edit.play.connect(self.play_requested)
            row.time_edit.advance.connect(self.advance_requested)
            row.time_edit.step_frame.connect(self.step_frame)
            row.time_edit.select_step.connect(self.select_step)
            row.time_edit.escape.connect(self.escape_pressed)
            row.time_edit.play.connect(self.play_requested)
            self._edits[data["sequence"]] = row.bow_edit
        else:
            row = _Row(data, THUMB_W, THUMB_H, False, show_bow=self._show_bow,
                       parent=self._host)
        self._rows[data["sequence"]] = row

    def update_thumb(self, sequence: int, path: str | None) -> None:
        """Populate a row's thumbnail once the deferred image is selected."""
        row = self._rows.get(sequence)
        if row is not None:
            row.thumb.set_thumb(load_view(
                path, QSize(row.thumb.width(), row.thumb.height())))

    def remove(self, sequence: int) -> None:
        """Drop a row from the list (used when a crossing is soft-deleted)."""
        self._edits.pop(sequence, None)
        if self._rows.pop(sequence, None) is not None:
            self._rebuild()

    def clear(self) -> None:
        self._rows.clear()
        self._edits.clear()
        self._rebuild()

    def count(self) -> int:
        """Number of live rows (replaces callers poking ``_rows``)."""
        return len(self._rows)

    def set_selected(self, sequence: int | None) -> None:
        changed = {self._selected, sequence}
        self._selected = sequence
        for seq in changed:  # styling a row is slow; the others are unchanged
            row = self._rows.get(seq)
            if row is not None:
                row.set_highlight(seq == sequence)

    def set_deleted(self, sequence: int, deleted: bool) -> None:
        """Mark a row deleted/restored in place (plan step 7.2)."""
        row = self._rows.get(sequence)
        if row is not None:
            row.set_deleted(deleted)

    def refresh_flag(self, sequence: int, image_flag: str | None,
                     suspect: bool) -> None:
        """Update a row's flag column after a time edit changed the image."""
        row = self._rows.get(sequence)
        if row is not None:
            row.set_flag(image_flag, suspect)

    def refresh_source(self, sequence: int, source: str | None) -> None:
        """Update a row's ·p/·m marker when its time did not change."""
        row = self._rows.get(sequence)
        if row is not None:
            row.set_source(source)

    def refresh_bow(self, sequence: int, text: str | None) -> None:
        """Update one row's bow number (live capture flow)."""
        row = self._rows.get(sequence)
        if row is not None:
            row.set_bow(text)

    def refresh_bows(self, bows: dict[int, str | None]) -> None:
        """Update the bow number of every known row in *bows*."""
        for sequence, text in bows.items():
            self.refresh_bow(sequence, text)

    def set_suggestion(self, sequence: int, suggested: str | None) -> None:
        """Update one row's speech-to-text suggestion (editable lists only)."""
        row = self._rows.get(sequence)
        if row is not None and row.editable:
            row.set_suggestion(suggested)

    def focus_bow(self, sequence: int) -> None:
        edit = self._edits.get(sequence)
        if edit is not None:
            edit.setFocus()
            edit.selectAll()

    def position_of(self, sequence: int) -> int | None:
        """Fastest-first rank (1-based) for a crossing, or None if not shown.

        The number on a row is this position, not the database ``sequence``: the
        operator cares where a crossing finished relative to the others, and a
        clone shares its parent's time so it lands beside it (spec §7.3).
        """
        return self._positions.get(sequence)

    def sequences(self) -> list[int]:
        """Every row's ``sequence``, top to bottom as displayed."""
        return list(self._positions)

    def refresh_time(self, sequence: int, elapsed_s: float,
                     source: str | None = None) -> None:
        """Reset a row's time field to the stored value (after commit/revert).

        A corrected time can change the crossing's rank, so re-sort so the list
        stays fastest-first (spec §7.3). *source* (when given) also refreshes the
        ·p/·m marker and its tooltip."""
        row = self._rows.get(sequence)
        if row is None:
            return
        row.elapsed_s = elapsed_s
        if source is not None:
            row.set_source(source)
        if self._editable and hasattr(row, "time_edit"):
            row.time_edit.setText(format_elapsed(elapsed_s))
            if row.time_edit.hasFocus():
                row.time_edit.selectAll()  # as on focus: typing replaces it
        self._rebuild()

    # --- internals --------------------------------------------------------
    def _rebuild(self) -> None:
        while self._v.count():
            item = self._v.takeAt(0)
            w = item.widget()
            if w is None:
                continue
            # Our own rows stay children of the host: reparenting restyles the
            # whole row (very slow in a long list) and drops keyboard focus.
            if self._rows.get(w.sequence) is not w:
                w.deleteLater()
        # Fastest first; ties (a clone shares its parent's time) fall back to the
        # database sequence so the order — and therefore the position number — is
        # stable rather than depending on insertion order.
        ordered = sorted(self._rows.values(),
                         key=lambda r: (r.elapsed_s, r.sequence))
        self._positions = {}
        for pos, row in enumerate(ordered, start=1):
            self._positions[row.sequence] = pos
            row.seq_lbl.setText(f"{pos:03d}")
            self._v.addWidget(row)
        self._v.addStretch(1)
