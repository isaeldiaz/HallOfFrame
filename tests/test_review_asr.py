"""Transcribe (T) and Accept (A) in review (spec §13.3.4)."""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from fakes import FakeRunner
from hallofframe.asr import RunResult, TranscribeResult
from hallofframe.ui import styles
from hallofframe.ui.state import AppState
from test_asr import CANNED
from test_audio import write_tone_wav

pytestmark = pytest.mark.qt

THREE = {"transcription": CANNED["transcription"][:3]}   # 14, 7, 21


class HeldRunner(FakeRunner):
    """Runs until released or cancelled, like a real whisper-cli."""

    def __init__(self, json_text=json.dumps(THREE)):
        super().__init__(json_text)
        self.release = threading.Event()

    def run(self, cmd, out_base, timeout_s):
        self.calls.append(cmd)
        self.release.wait(10)
        return RunResult(None, "cancelled") if self.cancelled else RunResult(
            self.json_text, None)

    def cancel(self):
        super().cancel()
        self.release.set()


@pytest.fixture
def review(main_window_env, data_root, storage):
    """review(runner=..., audio=..., transcribe=...) → env with the open screen.

    Three crossings; ``env.db()`` lists (bow_number, bow_source, bow_suggested)."""
    held = []

    def make(runner=None, audio=True, transcribe=True, before_open=None):
        wav = data_root / "races" / "0001_R" / "audio.wav"
        wav.parent.mkdir(parents=True)
        write_tone_wav(wav, total_s=5.0, burst=(1.5, 1.7))
        model = data_root / "models" / "ggml-nb-whisper-base.bin"
        model.parent.mkdir()
        model.touch()
        ids = []

        def prepare(env):
            env.race_id = storage.create_race("R", 0.0, time.time(), "direct", 0.0,
                                              0.0, "screen")
            ids.extend(storage.insert_capture(
                env.race_id, n, float(n), time.time(), float(n), 0.0,
                target_ms=n * 1000) for n in (1, 2, 3))
            if audio:
                storage.set_race_audio(env.race_id, "races/0001_R/audio.wav", 0.5)
            env.controller.race_id = env.race_id

        env = main_window_env(show=True, alive=True, prepare=prepare,
                              voice={"enabled": True, "transcribe": transcribe},
                              trigger={"device_path": ""})
        env.ids = ids
        env.runner = runner or FakeRunner(json.dumps(THREE))
        if transcribe:
            env.win._transcription._transcriber.runner = env.runner
            held.append(env.runner)
        if before_open is not None:
            before_open(env)
        env.win._open_review()
        env.app.processEvents()
        env.screen = env.win._review_screen
        env.notes = []
        env.screen.notify.connect(env.notes.append)
        env.db = lambda: [(c["bow_number"], c["bow_source"], c["bow_suggested"])
                          for c in storage.captures_for_race(env.race_id)]

        def wait():
            deadline = time.monotonic() + 5
            while env.win._transcription.running and time.monotonic() < deadline:
                env.app.processEvents()
                time.sleep(0.005)
            assert not env.win._transcription.running
        env.wait = wait
        return env

    yield make
    for runner in held:
        if isinstance(runner, HeldRunner):
            runner.release.set()


def _labels(env):
    return [None if r.sugg_lbl.isHidden() else r.sugg_lbl.text()
            for r in (env.screen.list._rows[n] for n in (1, 2, 3))]


def test_off_by_default(review):
    env = review(transcribe=False)
    assert env.win._transcription is None
    assert env.screen.transcribe_btn.isHidden()
    QTest.keyClick(env.screen, Qt.Key_T)
    assert _labels(env) == [None, None, None]


def test_transcribe_fills_suggestions_and_never_a_bow(review):
    env = review()
    QTest.keyClick(env.screen, Qt.Key_T)
    assert env.screen.transcribe_btn.text() == "Transcribing…"
    assert not env.screen.transcribe_btn.isEnabled()
    env.wait()
    assert env.db() == [(None, None, "14"), (None, None, "7"), (None, None, "21")]
    assert _labels(env) == ["heard 14", "heard 7", "heard 21"]
    assert env.notes == ["3 bow suggestions — A accepts"]
    assert env.screen.transcribe_btn.isEnabled()


def test_count_mismatch_warns_that_suggestions_may_be_shifted(review):
    env = review(FakeRunner(json.dumps(CANNED)))   # four numbers, three crossings
    env.screen.transcribe()
    env.wait()
    assert len(env.notes) == 1
    assert "Heard 4 numbers for 3 crossings" in env.notes[0]


def test_result_keeps_the_bow_being_typed(review):
    env = review(HeldRunner())
    env.screen.transcribe()
    env.screen.list.focus_bow(2)
    edit = env.screen.list._edits[2]
    QTest.keyClicks(edit, "4")
    env.runner.release.set()
    env.wait()
    assert env.screen.list._edits[2] is edit
    assert edit.hasFocus() and edit.text() == "4"
    QTest.keyClicks(edit, "2")
    env.screen.setFocus()
    assert env.db()[1] == ("42", "manual", "7")


def test_unavailable_without_audio_or_while_racing(review):
    env = review(audio=False)
    assert not env.screen.transcribe_btn.isEnabled()
    env.screen.transcribe()
    env.screen.audio._path = "x"
    env.controller.running = True
    env.screen.transcribe()
    env.controller.running = False
    assert env.notes == ["Transcribe needs a finished race with audio"] * 2
    assert env.runner.calls == []


def test_failure_is_shown_and_can_be_retried(review):
    env = review(FakeRunner(None, "timed out"))
    env.screen.transcribe()
    env.wait()
    assert env.notes == ["Transcription failed: timed out"]
    assert env.screen.transcribe_btn.isEnabled()


def test_accept_saves_as_asr_and_stops_at_the_last_row(review, storage):
    env = review(before_open=lambda e: storage.set_bow_suggestions(
        e.race_id, dict(zip(e.ids, ("14", "7", "21")))))
    env.screen.setFocus()
    for _ in range(3):
        QTest.keyClick(env.screen, Qt.Key_A)
    assert [(bow, src) for bow, src, _ in env.db()] == [
        ("14", "asr"), ("7", "asr"), ("21", "asr")]
    assert env.screen._selected_seq == 3
    assert [env.screen.list._edits[n].text() for n in (1, 2, 3)] == ["14", "7", "21"]


def test_accept_follows_the_displayed_order(review, storage):
    def slowest_first_pressed(e):
        storage.set_bow_suggestions(e.race_id, dict(zip(e.ids, ("14", "7", "21"))))
        storage.set_crossing_time(e.ids[0], 9.0)      # now displayed 2, 3, 1
    env = review(before_open=slowest_first_pressed)
    env.screen._select(3)
    QTest.keyClick(env.screen, Qt.Key_A)
    assert env.screen._selected_seq == 1
    QTest.keyClick(env.screen, Qt.Key_A)
    assert env.screen._selected_seq == 1


def test_accept_without_a_suggestion_changes_nothing(review):
    env = review()
    QTest.keyClick(env.screen, Qt.Key_A)
    assert env.notes == ["No suggestion for this crossing"]
    assert env.db()[0] == (None, None, None)


def test_a_and_t_type_letters_in_a_bow_field(review, storage):
    env = review(before_open=lambda e: storage.set_bow_suggestions(
        e.race_id, {e.ids[0]: "14"}))
    env.screen.list.focus_bow(1)
    QTest.keyClicks(env.screen.list._edits[1], "at")
    assert env.screen.list._edits[1].text().lower() == "at"
    assert env.db()[0] == (None, None, "14")
    assert env.runner.calls == []


@pytest.mark.parametrize("state", [AppState.ARMED, AppState.RECORDING])
def test_a_race_cancels_the_transcription_silently(review, state):
    env = review(HeldRunner())
    env.screen.transcribe()
    env.controller.t0 = 0.0
    env.win._apply_state(state)
    assert env.runner.cancelled
    env.wait()
    assert env.notes == []
    assert env.db()[0] == (None, None, None)


def test_quit_kills_the_transcription(review):
    env = review(HeldRunner())
    env.screen.transcribe()
    thread = env.win._transcription._thread
    env.win.shutdown()
    assert env.runner.cancelled
    assert not thread.is_alive()


def test_result_for_another_race_is_not_shown(review):
    env = review()
    env.screen._on_transcribed(TranscribeResult(env.race_id + 99, 2, [], None))
    assert env.notes == []


# --- the row itself -------------------------------------------------------
def _row(**extra):
    from hallofframe.ui.crossing_list import CrossingList
    lst = CrossingList(editable=True)
    lst.set_rows([{"sequence": 1, "elapsed_s": 1.0, "image_path": None,
                   "image_flag": None, "suspect": False, "bow": "", **extra}])
    return SimpleNamespace(list=lst, row=lst._rows[1])


def test_field_is_amber_until_it_matches(qapp):
    r = _row(bow_suggested="14")
    r.list.set_selected(1)
    assert styles.AMBER in r.row.bow_edit.styleSheet()
    r.list.refresh_bow(1, "14")
    assert styles.AMBER not in r.row.bow_edit.styleSheet()
    assert styles.BLUE in r.row.bow_edit.styleSheet()
    r.row.bow_edit.setText("15")
    r.row.bow_edit.editingFinished.emit()
    assert styles.AMBER in r.row.bow_edit.styleSheet()


def test_suggestion_does_not_widen_the_row(qapp):
    assert (_row(bow_suggested="1234").row.minimumSizeHint().width()
            == _row().row.minimumSizeHint().width())
