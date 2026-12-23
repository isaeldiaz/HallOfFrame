"""Offline Norwegian ASR suggestions (spec §13.3.4): whisper.cpp over the race WAV,
spoken numbers → ``capture.bow_suggested``. Never writes the bow number itself."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

NUMBER_WORDS: dict[str, int] = {
    "null": 0, "en": 1, "ett": 1, "én": 1, "ein": 1, "eitt": 1, "to": 2, "tre": 3,
    "fire": 4, "fem": 5, "seks": 6, "sju": 7, "syv": 7, "åtte": 8, "ni": 9, "ti": 10,
    "elleve": 11, "tolv": 12, "tretten": 13, "fjorten": 14, "femten": 15,
    "seksten": 16, "sytten": 17, "atten": 18, "nitten": 19, "tjue": 20, "tyve": 20,
    "tretti": 30, "tredve": 30, "førti": 40, "femti": 50, "seksti": 60, "sytti": 70,
    "åtti": 80, "nitti": 90, "hundre": 100}
UNITS = {w: v for w, v in NUMBER_WORDS.items() if v < 10}
TENS = {w: v for w, v in NUMBER_WORDS.items() if 20 <= v <= 90}
MAX_DIGITS = 4
PROMPT = "null en to tre fire fem seks sju åtte ni"


# --- words ----------------------------------------------------------------
def clean_word(raw: str) -> str:
    """Lower-case letters and digits only (Unicode-aware: å, ø, é survive)."""
    return "".join(ch for ch in raw.lower() if ch.isalpha() or ch.isdigit())


def word_to_digits(raw: str) -> str | None:
    """The digits one spoken or written word stands for, or None."""
    word = clean_word(raw)
    if not word:
        return None
    if word.isascii() and word.isdigit():
        return word
    if word in NUMBER_WORDS:
        return str(NUMBER_WORDS[word])
    for tens, value in TENS.items():
        unit = 0
        if word.startswith(tens):              # tjueen
            unit = UNITS.get(word[len(tens):], 0)
        elif word.endswith("og" + tens):       # enogtyve
            unit = UNITS.get(word[:-len("og" + tens)], 0)
        if unit:
            return str(value + unit)
    return None


@dataclass(frozen=True)
class Word:
    text: str
    start_s: float
    end_s: float
    p: float


@dataclass(frozen=True)
class Utterance:
    value: str
    start_s: float
    end_s: float
    p_min: float


def _join(pieces: list[str]) -> str:
    """Join token texts. One letter's UTF-8 bytes can be split between tokens;
    the runner keeps such bytes as surrogates, so they decode once joined."""
    data = "".join(pieces).encode("utf-8", "surrogateescape")
    return data.decode("utf-8", "replace").strip()


def parse_whisper_json(obj: dict) -> list[Word]:
    """Words with times from whisper.cpp ``--output-json-full``.

    A token starting with a space begins a new word; others continue it
    (" fjor" + "ten"). A token without its own offsets takes the segment's."""
    words: list[Word] = []
    for seg in obj["transcription"]:
        seg_off = seg["offsets"]
        if not seg.get("tokens"):
            words += [Word(text, seg_off["from"] / 1000, seg_off["to"] / 1000, 1.0)
                      for text in _join([seg["text"]]).split()]
            continue
        groups: list[list[dict]] = []
        for tok in seg["tokens"]:
            if tok["text"].startswith("[_"):
                continue
            if groups and not tok["text"].startswith(" "):
                groups[-1].append(tok)
            else:
                groups.append([tok])
        for toks in groups:
            words.append(Word(
                _join([t["text"] for t in toks]),
                toks[0].get("offsets", seg_off)["from"] / 1000,
                toks[-1].get("offsets", seg_off)["to"] / 1000,
                min(t.get("p", 1.0) for t in toks)))
    return sorted(words, key=lambda w: w.start_s)


def group_utterances(words: list[Word], gap_s: float,
                     max_digits: int = MAX_DIGITS) -> list[Utterance]:
    """Runs of number words no more than *gap_s* apart, one bow number each.

    Digits concatenate ("en fire" → 14) except tens + unit ("tjue en" → 21).
    Any other word ends the run; bare punctuation does not. A value longer than
    *max_digits* is a whisper repetition loop and is dropped."""
    runs: list[list[Word]] = []
    split = True
    for word in words:
        if not clean_word(word.text):
            continue
        if word_to_digits(word.text) is None:
            split = True
            continue
        if split or word.start_s - runs[-1][-1].end_s > gap_s:
            runs.append([])
        runs[-1].append(word)
        split = False

    out = []
    for run in runs:
        value, prev = "", ""
        for word in run:
            clean = clean_word(word.text)
            if prev in TENS and UNITS.get(clean, 0):
                value = value[:-1] + str(UNITS[clean])
            else:
                value += word_to_digits(clean)
            prev = clean
        if len(value) <= max_digits:
            out.append(Utterance(value, run[0].start_s, run[-1].end_s,
                                 min(w.p for w in run)))
    return out


# --- whisper-cli ----------------------------------------------------------
def build_command(whisper_cli: str, model: Path, wav: Path, out_base: Path) -> list[str]:
    return [whisper_cli, "-m", str(model), "-f", str(wav), "-l", "no", "-t", "1",
            "-ojf", "-of", str(out_base), "-np", "--prompt", PROMPT]


def model_path(voice: dict, data_root: Path) -> Path:
    """``[voice] model``: a path to a .bin, or an NB-Whisper size name."""
    model = str(voice["model"])
    if "/" in model or model.endswith(".bin"):
        return Path(model).expanduser()
    return data_root / "models" / f"ggml-nb-whisper-{model}.bin"


@dataclass
class RunResult:
    json_text: str | None
    error: str | None


class Runner(Protocol):
    def run(self, cmd: list[str], out_base: Path, timeout_s: float) -> RunResult: ...
    def cancel(self) -> None: ...


class SubprocessRunner:
    """Runs whisper-cli at low priority; one run at a time, never raises."""

    def __init__(self):
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._cancelled = False

    def run(self, cmd: list[str], out_base: Path, timeout_s: float) -> RunResult:
        if shutil.which(cmd[0]) is None:
            return RunResult(None, f"{cmd[0]} not found")
        out = out_base.with_suffix(".json")
        # POSIX only: there nice execs the command, so kill() reaches whisper-cli.
        # Git Bash's nice on Windows starts a child that would outlive it.
        prefix = (["nice", "-n", "19"]
                  if os.name == "posix" and shutil.which("nice") else [])
        try:
            # whisper-cli can exit 0 without writing: never read an older run's file.
            out.unlink(missing_ok=True)
            with self._lock:
                self._cancelled = False
                proc = self._proc = subprocess.Popen(
                    prefix + cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    encoding="utf-8", errors="replace")
        except OSError as exc:
            return RunResult(None, str(exc))
        try:
            _, err = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return RunResult(None, "timed out")
        finally:
            with self._lock:
                self._proc = None
        if self._cancelled:
            return RunResult(None, "cancelled")
        if proc.returncode != 0:
            return RunResult(None, err[-300:].strip()
                             or f"{cmd[0]} exited {proc.returncode}")
        try:
            return RunResult(out.read_text(encoding="utf-8", errors="surrogateescape"),
                             None)
        except OSError:
            return RunResult(None, err[-300:].strip() or "no whisper output")

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            if self._proc is not None:
                self._proc.kill()


# --- race -----------------------------------------------------------------
def assign(utterances: list[Utterance], capture_ids: list[int]) -> dict[int, str | None]:
    """k-th utterance → k-th capture; captures beyond the last utterance → None."""
    values = [u.value for u in utterances[:len(capture_ids)]]
    values += [None] * (len(capture_ids) - len(values))
    return dict(zip(capture_ids, values))


@dataclass
class TranscribeResult:
    race_id: int
    count: int                      # captures that received a suggestion
    utterances: list[Utterance]
    error: str | None


class Transcriber:
    def __init__(self, storage, runner: Runner, *, whisper_cli: str, model: Path,
                 gap_s: float, timeout_s: float, data_root: Path, logger=None):
        self.storage = storage
        self.runner = runner
        self.whisper_cli = whisper_cli
        self.model = model
        self.gap_s = gap_s
        self.timeout_s = timeout_s
        self.data_root = data_root
        self.logger = logger

    @classmethod
    def from_config(cls, config, storage, runner=None, logger=None) -> "Transcriber":
        v = config.section("voice")
        return cls(storage, runner or SubprocessRunner(),
                   whisper_cli=str(v["whisper_cli"]),
                   model=model_path(v, config.data_root),
                   gap_s=float(v["utterance_gap_s"]),
                   timeout_s=float(v["transcribe_timeout_s"]),
                   data_root=config.data_root, logger=logger)

    def run(self, race_id: int) -> TranscribeResult:
        """Transcribe one race and store the suggestions. Never raises."""
        try:
            result = self._run(race_id)
        except Exception as exc:
            result = TranscribeResult(race_id, 0, [], str(exc) or repr(exc))
        if self.logger:
            if result.error:
                self.logger.warning("asr", "failed", race_id=race_id, reason=result.error)
            else:
                self.logger.info("asr", "done", race_id=race_id, count=result.count,
                                 heard=[u.value for u in result.utterances])
        return result

    def _run(self, race_id: int) -> TranscribeResult:
        def err(msg: str) -> TranscribeResult:
            return TranscribeResult(race_id, 0, [], msg)

        race = self.storage.get_race(race_id)
        if race is None or race["audio_path"] is None:
            return err("no audio for this race")
        wav = self.data_root / race["audio_path"]
        if not wav.exists():
            return err("audio file missing")
        if not self.model.exists():
            return err(f"model not found: {self.model}")
        out_base = wav.with_name("asr")
        res = self.runner.run(
            build_command(self.whisper_cli, self.model, wav, out_base),
            out_base, self.timeout_s)
        if res.json_text is None:
            return err(res.error or "no whisper output")
        try:
            words = parse_whisper_json(json.loads(res.json_text))
        except (ValueError, TypeError, KeyError, AttributeError):
            return err("unreadable whisper output")
        utterances = group_utterances(words, self.gap_s)
        offset = race["audio_t0_offset_s"]
        if offset is not None:
            # Audio second s is gun time s + offset; below zero is pre-gun chatter.
            utterances = [u for u in utterances if u.start_s + offset >= 0]
        captures = self.storage.captures_for_race(race_id)
        mapping = assign(utterances, [c["id"] for c in captures])
        self.storage.set_bow_suggestions(race_id, mapping)
        count = sum(v is not None for v in mapping.values())
        return TranscribeResult(race_id, count, utterances, None)

    def cancel(self) -> None:
        self.runner.cancel()
