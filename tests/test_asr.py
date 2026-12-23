"""Speech-to-text bow suggestions (spec §13.3.4): numbers, cutting, order rule, runner."""
from __future__ import annotations

import array
import json
import math
import random
import sys
import threading
import time
import wave
from pathlib import Path

import pytest

from fakes import FakeRunner
from hallofframe.asr import (PROMPT, SubprocessRunner, Transcriber, Utterance, assign,
                             build_command, find_speech, model_path, numbers_in,
                             word_to_digits, write_clips)

RATE = 16000


def write_bursts(path, starts, dur=0.4, total=None, noise=0, rumble=0):
    """A WAV with an 800 Hz burst at each start, over optional noise / 20 Hz rumble."""
    rng = random.Random(1)
    total = total if total is not None else max(starts, default=0) + 1.5
    samples = array.array("h", (
        round(rng.gauss(0, noise) + rumble * math.sin(2 * math.pi * 20 * i / RATE)
              + (8000 * math.sin(2 * math.pi * 800 * i / RATE)
                 if any(s <= i / RATE < s + dur for s in starts) else 0))
        for i in range(round(total * RATE))))
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(samples.tobytes())


# --- numbers --------------------------------------------------------------
@pytest.mark.parametrize("raw, digits", [
    ("en", "1"), ("ett", "1"), ("sju", "7"), ("syv", "7"), ("tjue", "20"),
    ("tyve", "20"), ("null", "0"), ("fjorten", "14"), ("tjueen", "21"),
    ("Tjue-en,", "21"), ("enogtyve", "21"), ("førtisju", "47"), ("åttiåtte", "88"),
    ("14", "14"), ("1-4", "14"), ("og", None), ("klar", None), ("", None)])
def test_word_to_digits(raw, digits):
    assert word_to_digits(raw) == digits


@pytest.mark.parametrize("text, values", [
    # As whisper wrote them for known bow numbers.
    ("Fjorten.", ["14"]), ("En fire?", ["14"]), ("2-1.", ["21"]), ("To en.", ["21"]),
    ("Åtte-åtte.", ["88"]), ("Fem ...?", ["5"]), ("En 02.", ["102"]),
    ("En null to.", ["102"]), ("Juhu! 21?", ["21"]), ("Tjue en", ["21"]),
    # A repeated number is said once; a repeated digit is two digits.
    ("21, 21.", ["21"]), ("Fjorten, 14.", ["14"]), ("8 8", ["88"]),
    # Hundreds.
    ("Hundre og to.", ["102"]), ("hundre", ["100"]), ("to hundre og tjue en", ["221"]),
    ("en hundre fjorten", ["114"]), ("hundre og", ["100"]),
    # A complete number, or another word, ends a bow.
    ("Fjorten, sju.", ["14", "7"]), ("35. 47.", ["35", "47"]),
    ("sju og tre", ["7", "3"]),
    # Nothing usable.
    ("Huff!", []), ("", []), ("Tre tre tre tre tre", [])])
def test_numbers_in(text, values):
    assert numbers_in(text) == values


# --- cutting at pauses ----------------------------------------------------
def _starts(path, gap_s=0.6):
    return [round(start, 1) for start, _end in find_speech(path, gap_s)]


@pytest.mark.parametrize("background", [{}, {"noise": 300}, {"rumble": 12000}])
def test_find_speech(tmp_path, background):
    wav = tmp_path / "a.wav"
    write_bursts(wav, [1.0, 3.0, 5.5], **background)
    assert _starts(wav) == pytest.approx([1.0, 3.0, 5.5], abs=0.11)


def test_find_speech_joins_short_pauses(tmp_path):
    wav = tmp_path / "a.wav"
    write_bursts(wav, [1.0, 1.8, 4.0])     # 0.4 s, then 1.8 s apart
    assert len(find_speech(wav, 0.6)) == 2
    assert len(find_speech(wav, 0.2)) == 3


def test_find_speech_in_silence_and_in_an_empty_file(tmp_path):
    wav = tmp_path / "a.wav"
    write_bursts(wav, [], total=3.0)
    assert find_speech(wav, 0.6) == []
    write_bursts(wav, [], total=0.0)
    assert find_speech(wav, 0.6) == []


def test_write_clips_pads_and_stays_inside_the_recording(tmp_path):
    wav = tmp_path / "a.wav"
    write_bursts(wav, [0.1, 2.0], total=2.5)
    clips = write_clips(wav, [(0.1, 0.2), (1.0, 2.5)], tmp_path)
    seconds = []
    for clip in clips:
        with wave.open(str(clip)) as f:
            assert (f.getframerate(), f.getnchannels()) == (RATE, 1)
            seconds.append(f.getnframes() / RATE)
    assert seconds == pytest.approx([1.1, 1.8])   # minimum length; cut at the end


# --- command and runner ---------------------------------------------------
def test_build_command_exact_argv():
    assert build_command("whisper-cli", Path("m.bin"), [Path("0.wav"), Path("1.wav")]) == [
        "whisper-cli", "-m", "m.bin", "-l", "no", "-t", "1", "-oj", "-np",
        "--prompt", PROMPT, "-f", "0.wav", "-of", "0", "-f", "1.wav", "-of", "1"]


def test_model_path(tmp_path):
    assert model_path({"model": "base"}, tmp_path) == (
        tmp_path / "models" / "ggml-nb-whisper-base.bin")
    assert model_path({"model": "/x/y.bin"}, tmp_path) == Path("/x/y.bin")


def _py(code):
    # Not the venv's launcher: on Windows that starts a child which survives kill().
    return [getattr(sys, "_base_executable", None) or sys.executable, "-c", code]


@pytest.mark.parametrize("code, error", [
    ("pass", None),
    ("import sys; print('bad model', file=sys.stderr); sys.exit(3)", "bad model")])
def test_subprocess_runner(code, error):
    assert SubprocessRunner().run(_py(code), 30) == error


def test_subprocess_runner_missing_binary():
    assert (SubprocessRunner().run(["definitely-missing-whisper"], 5)
            == "definitely-missing-whisper not found")


def test_subprocess_runner_timeout_kills():
    assert SubprocessRunner().run(_py("import time; time.sleep(30)"), 0.2) == "timed out"


def test_subprocess_runner_cancel():
    runner, results = SubprocessRunner(), []
    thread = threading.Thread(target=lambda: results.append(
        runner.run(_py("import time; time.sleep(30)"), 30)))
    thread.start()
    deadline = time.monotonic() + 10
    while runner._proc is None and time.monotonic() < deadline:
        time.sleep(0.01)
    runner.cancel()
    thread.join(10)
    assert results == ["cancelled"]


# --- assignment and Transcriber -------------------------------------------
def test_assign_order_and_padding():
    utts = [Utterance("14", 1.0), Utterance("7", 3.0)]
    assert assign(utts, [10, 11, 12]) == {10: "14", 11: "7", 12: None}
    assert assign(utts, [10]) == {10: "14"}


FOUR = ["Fjorten.", "Sju?", "to en", "Tre."]      # 14, 7, 21, 3


@pytest.fixture
def race(storage, data_root):
    """make(...) → (race_id, Transcriber): speech at 1, 4, 7, 9 s; crossing 5 deleted."""
    def make(offset=0.5, crossings=4, runner=None, audio=True):
        rid = storage.create_race("R", 0.0, 0.0, "direct", 0.0, 0.0, "screen")
        wav = data_root / "races" / "0001_R" / "audio.wav"
        wav.parent.mkdir(parents=True)
        write_bursts(wav, [1.0, 4.0, 7.0, 9.0])
        if audio:
            storage.set_race_audio(rid, "races/0001_R/audio.wav", offset)
        model = data_root / "models" / "ggml-nb-whisper-base.bin"
        model.parent.mkdir()
        model.touch()
        for seq in range(1, crossings + 1):
            storage.insert_capture(rid, seq, float(seq), float(seq), float(seq), 0.0,
                                   bow_number="7" if seq == 2 else None)
        extra = storage.insert_capture(rid, crossings + 1, 9.0, 9.0, 9.0, 0.0)
        storage.update_capture(extra, deleted=1)
        return rid, Transcriber(
            storage, runner or FakeRunner(FOUR), whisper_cli="whisper-cli",
            model=model, gap_s=0.6, timeout_s=5, data_root=data_root)
    return make


def _suggested(storage, rid):
    return [c["bow_suggested"]
            for c in storage.captures_for_race(rid, include_deleted=True)]


def test_transcriber_writes_suggestions_in_sequence_order(race, storage, data_root):
    rid, tr = race()
    for _ in range(2):      # a second run gives the same
        result = tr.run(rid)
        assert (result.race_id, result.count, result.error) == (rid, 4, None)
        assert _suggested(storage, rid) == ["14", "7", "21", "3", None]
    record = json.loads((data_root / "races/0001_R/asr.json").read_text(encoding="utf-8"))
    assert [r["text"] for r in record] == FOUR
    assert [r["start_s"] for r in record] == pytest.approx([1, 4, 7, 9], abs=0.11)


def test_transcriber_never_writes_bow_number(race, storage):
    rid, tr = race()

    def bows():
        return [(c["bow_number"], c["bow_source"]) for c in storage.captures_for_race(rid)]

    before = bows()
    tr.run(rid)
    assert bows() == before


def test_a_noise_between_numbers_does_not_shift_them(race, storage):
    rid, tr = race(runner=FakeRunner(["14", "Huff!", "7", "21"]))
    assert tr.run(rid).count == 3
    assert _suggested(storage, rid) == ["14", "7", "21", None, None]


def test_transcriber_drops_pre_gun_utterances(race, storage):
    rid, tr = race(offset=-5.0)
    assert tr.run(rid).count == 2
    assert _suggested(storage, rid) == ["21", "3", None, None, None]


def test_transcriber_count_is_captures_filled(race):
    rid, tr = race(crossings=2)
    result = tr.run(rid)
    assert (result.count, len(result.utterances)) == (2, 4)


def test_silent_recording_needs_no_whisper(race, data_root):
    rid, tr = race()
    write_bursts(data_root / "races/0001_R/audio.wav", [], total=3.0)
    result = tr.run(rid)
    assert (result.count, result.error, tr.runner.calls) == (0, None, [])


@pytest.mark.parametrize("runner, error", [
    (FakeRunner(error="timed out"), "timed out"),
    (FakeRunner(FOUR[:2]), "unreadable whisper output")])    # two clips without output
def test_transcriber_failure_keeps_earlier_suggestions(race, storage, runner, error):
    rid, tr = race(runner=runner)
    first = storage.captures_for_race(rid)[0]["id"]
    storage.set_bow_suggestions(rid, {first: "5"})
    assert tr.run(rid).error == error
    assert _suggested(storage, rid)[0] == "5"


def test_cancel_while_cutting_never_starts_whisper(race, monkeypatch):
    rid, tr = race()

    def cut_then_cancel(*args):
        tr.cancel()
        return write_clips(*args)

    monkeypatch.setattr("hallofframe.asr.write_clips", cut_then_cancel)
    assert tr.run(rid).error == "cancelled"
    assert tr.runner.calls == []


def test_transcriber_without_audio_or_model(race):
    rid, tr = race(audio=False)
    assert tr.run(rid).error == "no audio for this race"
    tr.storage.set_race_audio(rid, "races/0001_R/audio.wav", 0.5)
    tr.model.unlink()
    assert tr.run(rid).error == f"model not found: {tr.model}"
    assert tr.runner.calls == []


def test_transcriber_from_config(config, storage):
    cfg = config(voice={"model": "small", "utterance_gap_s": 0.7})
    tr = Transcriber.from_config(cfg, storage)
    assert tr.model == cfg.data_root / "models" / "ggml-nb-whisper-small.bin"
    assert (tr.gap_s, tr.timeout_s, tr.whisper_cli) == (0.7, 1800.0, "whisper-cli")
