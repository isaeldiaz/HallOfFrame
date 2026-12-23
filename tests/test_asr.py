"""Speech-to-text bow suggestions (spec §13.3.4): parsing, order rule, runners."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

from fakes import FakeRunner
from hallofframe.asr import (PROMPT, SubprocessRunner, Transcriber, Utterance, Word,
                             assign, build_command, group_utterances, model_path,
                             parse_whisper_json, word_to_digits)


def _tok(text, start=None, end=None, p=0.9):
    tok = {"text": text, "p": p}
    if start is not None:
        tok["offsets"] = {"from": start, "to": end}
    return tok


def _seg(start, end, text, *tokens):
    seg = {"offsets": {"from": start, "to": end}, "text": text}
    if tokens:
        seg["tokens"] = list(tokens)
    return seg


# The spec's example: "en fire", "sju", "to en", "tre" → 14, 7, 21, 3.
CANNED = {"transcription": [
    _seg(1000, 2100, " en fire", _tok("[_BEG_]", 1000, 1000, 1.0),
         _tok(" en", 1200, 1500, 0.91), _tok(" fire", 1600, 2100, 0.88)),
    _seg(4000, 4400, " sju", _tok(" sju", 4000, 4400, 0.95)),
    _seg(7000, 8300, " to en", _tok(" to", 7000, 7300), _tok(" en", 7500, 7800)),
    _seg(9000, 9300, " tre", _tok(" tre", 9000, 9300))]}


@pytest.mark.parametrize("raw, digits", [
    ("en", "1"), ("ett", "1"), ("sju", "7"), ("syv", "7"), ("tjue", "20"),
    ("tyve", "20"), ("null", "0"), ("fjorten", "14"), ("tjueen", "21"),
    ("Tjue-en,", "21"), ("enogtyve", "21"), ("førtisju", "47"), ("åttiåtte", "88"),
    ("14", "14"), ("1-4", "14"), ("og", None), ("klar", None), ("", None)])
def test_word_to_digits(raw, digits):
    assert word_to_digits(raw) == digits


# --- parsing --------------------------------------------------------------
def test_parse_skips_special_tokens_and_joins_subwords():
    obj = {"transcription": [_seg(1000, 2000, " fjorten", _tok("[_BEG_]", 1000, 1000),
                                  _tok(" fjor", 1200, 1500, 0.8), _tok("ten", 1500, 1900))]}
    assert parse_whisper_json(obj) == [Word("fjorten", 1.2, 1.9, 0.8)]


def test_parse_fallback_without_tokens():
    assert parse_whisper_json({"transcription": [_seg(1000, 2000, " en fire")]}) == [
        Word("en", 1.0, 2.0, 1.0), Word("fire", 1.0, 2.0, 1.0)]


def test_parse_token_without_offsets_inherits_segment():
    obj = {"transcription": [_seg(1000, 2000, " en fire", _tok(" en"),
                                  _tok(" fire", 1600, 2000))]}
    assert [(w.text, w.start_s, w.end_s) for w in parse_whisper_json(obj)] == [
        ("en", 1.0, 2.0), ("fire", 1.6, 2.0)]


def test_parse_rejoins_a_letter_split_between_tokens():
    first, second = (bytes([b]).decode("utf-8", "surrogateescape")
                     for b in "å".encode())
    obj = {"transcription": [_seg(0, 500, " åtte", _tok(" " + first, 0, 100),
                                  _tok(second + "tte", 100, 500))]}
    assert [w.text for w in parse_whisper_json(obj)] == ["åtte"]


# --- grouping -------------------------------------------------------------
def _words(*texts, step=0.1):
    """Words of zero gap-noise: each lasts *step*, *step* apart."""
    return [Word(t, i * 2 * step, (i * 2 + 1) * step, 0.9) for i, t in enumerate(texts)]


def _values(words, gap_s=0.4):
    return [u.value for u in group_utterances(words, gap_s)]


def test_group_canned():
    utts = group_utterances(parse_whisper_json(CANNED), 0.4)
    assert [u.value for u in utts] == ["14", "7", "21", "3"]
    assert [u.start_s for u in utts] == [1.2, 4.0, 7.0, 9.0]
    assert utts[0].p_min == 0.88


@pytest.mark.parametrize("words, values", [
    (("en", ",", "fire"), ["14"]),          # punctuation does not split
    (("en", "og", "to"), ["1", "2"]),       # another word does
    (("tjue", "en"), ["21"]),
    (("Tjue-", "en."), ["21"]),
    (("en",) * 6, [])])                     # repetition loop
def test_group(words, values):
    assert _values(_words(*words)) == values


def test_group_gap_splits():
    assert _values([Word("en", 1.0, 1.2, 1.0), Word("fire", 2.0, 2.2, 1.0)]) == ["1", "4"]


# --- command and runner ---------------------------------------------------
def test_build_command_exact_argv():
    model, wav, out = Path("m.bin"), Path("a.wav"), Path("asr")
    assert build_command("whisper-cli", model, wav, out) == [
        "whisper-cli", "-m", "m.bin", "-f", "a.wav", "-l", "no", "-t", "1",
        "-ojf", "-of", "asr", "-np", "--prompt", PROMPT]


def test_model_path(tmp_path):
    assert model_path({"model": "base"}, tmp_path) == (
        tmp_path / "models" / "ggml-nb-whisper-base.bin")
    assert model_path({"model": "/x/y.bin"}, tmp_path) == Path("/x/y.bin")


def _py(code, *args):
    # Not the venv's launcher: on Windows that starts a child which survives kill().
    exe = getattr(sys, "_base_executable", None) or sys.executable
    return [exe, "-c", code, *map(str, args)]


def test_subprocess_runner_missing_binary(tmp_path):
    res = SubprocessRunner().run(["definitely-missing-whisper"], tmp_path / "asr", 5)
    assert res.json_text is None
    assert res.error == "definitely-missing-whisper not found"


def test_subprocess_runner_reports_stderr_on_failure(tmp_path):
    res = SubprocessRunner().run(
        _py("import sys; print('bad model', file=sys.stderr); sys.exit(3)"),
        tmp_path / "asr", 30)
    assert (res.json_text, res.error) == (None, "bad model")


def test_subprocess_runner_reads_output(tmp_path):
    out = tmp_path / "asr"
    res = SubprocessRunner().run(
        _py("import sys; open(sys.argv[1], 'wb').write(b'\\xc3\\xa5 \\xc3')",
            out.with_suffix(".json")), out, 30)
    assert res.error is None
    assert res.json_text == "å \udcc3"   # a stray byte survives for _join


def test_subprocess_runner_never_reads_an_older_result(tmp_path):
    (tmp_path / "asr.json").write_text("old")
    res = SubprocessRunner().run(_py("pass"), tmp_path / "asr", 30)
    assert (res.json_text, res.error) == (None, "no whisper output")


def test_subprocess_runner_timeout_kills(tmp_path):
    res = SubprocessRunner().run(_py("import time; time.sleep(30)"), tmp_path / "asr", 0.2)
    assert res.error == "timed out"


def test_subprocess_runner_cancel(tmp_path):
    runner, results = SubprocessRunner(), []
    thread = threading.Thread(target=lambda: results.append(
        runner.run(_py("import time; time.sleep(30)"), tmp_path / "asr", 30)))
    thread.start()
    deadline = time.monotonic() + 10
    while runner._proc is None and time.monotonic() < deadline:
        time.sleep(0.01)
    runner.cancel()
    thread.join(10)
    assert results[0].error == "cancelled"


# --- assignment and Transcriber -------------------------------------------
def test_assign_order_and_padding():
    utts = [Utterance("14", 1, 2, 1), Utterance("7", 3, 4, 1)]
    assert assign(utts, [10, 11, 12]) == {10: "14", 11: "7", 12: None}
    assert assign(utts, [10]) == {10: "14"}


@pytest.fixture
def race(storage, data_root):
    """make(...) → (race_id, Transcriber); crossing 5 is deleted."""
    def make(offset=0.5, crossings=4, runner=None, audio=True):
        rid = storage.create_race("R", 0.0, 0.0, "direct", 0.0, 0.0, "screen")
        wav = data_root / "races" / "0001_R" / "audio.wav"
        wav.parent.mkdir(parents=True)
        wav.write_bytes(b"RIFF")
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
            storage, runner or FakeRunner(json.dumps(CANNED)),
            whisper_cli="whisper-cli", model=model, gap_s=0.4, timeout_s=5,
            data_root=data_root)
    return make


def _suggested(storage, rid):
    return [c["bow_suggested"]
            for c in storage.captures_for_race(rid, include_deleted=True)]


def test_transcriber_writes_suggestions_in_sequence_order(race, storage, data_root):
    rid, tr = race()
    result = tr.run(rid)
    assert (result.race_id, result.count, result.error) == (rid, 4, None)
    assert _suggested(storage, rid) == ["14", "7", "21", "3", None]
    wav = data_root / "races/0001_R/audio.wav"
    assert tr.runner.calls == [
        (build_command("whisper-cli", tr.model, wav, wav.with_name("asr")),
         wav.with_name("asr"), 5)]
    tr.run(rid)
    assert _suggested(storage, rid) == ["14", "7", "21", "3", None]


def test_transcriber_never_writes_bow_number(race, storage):
    rid, tr = race()

    def bows():
        return [(c["bow_number"], c["bow_source"]) for c in storage.captures_for_race(rid)]

    before = bows()
    tr.run(rid)
    assert bows() == before


def test_transcriber_drops_pre_gun_utterances(race, storage):
    rid, tr = race(offset=-5.0)
    assert tr.run(rid).count == 2
    assert _suggested(storage, rid) == ["21", "3", None, None, None]


def test_transcriber_count_is_captures_filled(race):
    rid, tr = race(crossings=2)
    result = tr.run(rid)
    assert (result.count, len(result.utterances)) == (2, 4)


@pytest.mark.parametrize("runner, error", [
    (FakeRunner(None, "timed out"), "timed out"),
    (FakeRunner("{not json"), "unreadable whisper output"),
    (FakeRunner('{"transcription": [{}]}'), "unreadable whisper output")])
def test_transcriber_failure_keeps_earlier_suggestions(race, storage, runner, error):
    rid, tr = race(runner=runner)
    first = storage.captures_for_race(rid)[0]["id"]
    storage.set_bow_suggestions(rid, {first: "5"})
    assert tr.run(rid).error == error
    assert _suggested(storage, rid)[0] == "5"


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
    assert (tr.gap_s, tr.timeout_s, tr.whisper_cli) == (0.7, 600.0, "whisper-cli")
