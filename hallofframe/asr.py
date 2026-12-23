"""Offline Norwegian ASR suggestions (spec §13.3.4): whisper.cpp over the race WAV,
spoken numbers → ``capture.bow_suggested``. Never writes the bow number itself.

The recording is cut at its pauses and each piece transcribed on its own: over a
whole race whisper drops and merges isolated numbers, and its word times are
seconds off."""
from __future__ import annotations

import array
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import wave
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


def _below_100(words: list[str], i: int) -> tuple[int, int] | None:
    """(value, next index) of the number word(s) at *i*: "tjue en", "fjorten"."""
    if i >= len(words):
        return None
    if words[i] in TENS and i + 1 < len(words) and UNITS.get(words[i + 1], 0):
        return TENS[words[i]] + UNITS[words[i + 1]], i + 2
    digits = word_to_digits(words[i])
    if digits is None or words[i].isdigit() or int(digits) >= 100:
        return None
    return int(digits), i + 1


def _number_at(words: list[str], i: int) -> tuple[str, int] | None:
    """(digits, next index) of the spoken or written number starting at *i*."""
    hundreds = 0
    if words[i] == "hundre":
        hundreds, i = 1, i + 1
    elif UNITS.get(words[i], 0) and words[i + 1:i + 2] == ["hundre"]:
        hundreds, i = UNITS[words[i]], i + 2
    if hundreds:
        rest = _below_100(words, i + 1 if words[i:i + 1] == ["og"] else i)
        value, i = rest if rest is not None else (0, i)
        return str(hundreds * 100 + value), i
    small = _below_100(words, i)
    if small is not None:
        return str(small[0]), small[1]
    digits = word_to_digits(words[i])
    return None if digits is None else (digits, i + 1)


def numbers_in(text: str, max_digits: int = MAX_DIGITS) -> list[str]:
    """The bow numbers in one piece of speech, usually exactly one.

    Neighbouring digits belong to one bow ("en, fire." → 14). A number of ten or
    more is complete, so what follows is the next bow ("fjorten, sju"), as is
    anything after another word. A value longer than *max_digits* is a whisper
    repetition loop and is dropped."""
    words = [w for w in map(clean_word, re.split(r"[\W_]+", text)) if w]
    values, current, last, i = [], "", "", 0
    while i < len(words):
        number = _number_at(words, i)
        if number is None:
            values.append(current)
            current, last, i = "", "", i + 1
        else:
            digits, i = number
            if len(last) > 1:
                if digits == last:
                    continue    # "21, 21." is whisper repeating itself
                values.append(current)
                current = ""
            current += digits
            last = digits
    values.append(current)
    return [v for v in values if 0 < len(v) <= max_digits]


@dataclass(frozen=True)
class Utterance:
    value: str
    start_s: float      # start of its piece of speech, WAV seconds


# --- cutting at pauses ----------------------------------------------------
_FRAME_S = 0.02
_ABOVE_FLOOR_DB = 6.0       # speech is this much above the background
_MIN_SPEECH_S = 0.12
_PAD_S = (0.3, 0.4)         # kept before / after each piece
_MIN_CLIP_S = 1.1           # whisper refuses anything shorter than a second


def _frame_levels(wav: wave.Wave_read) -> list[float]:
    """Level (dB) per 20 ms frame, of the sample-to-sample difference: that damps
    wind and engine rumble. ``sumprod`` keeps an hour of audio to a few seconds."""
    size = round(wav.getframerate() * _FRAME_S)
    levels = []
    while True:
        x = array.array("h", wav.readframes(size))
        if len(x) < size:
            return levels
        energy = (2 * math.sumprod(x, x) - 2 * math.sumprod(x[1:], x[:-1])
                  - x[0] ** 2 - x[-1] ** 2)
        levels.append(10 * math.log10(energy / size + 1))


def find_speech(path: Path, gap_s: float) -> list[tuple[float, float]]:
    """(start, end) seconds of every sound louder than the background; sounds no
    more than *gap_s* apart are one piece."""
    with wave.open(str(path), "rb") as wav:
        levels = _frame_levels(wav)
    if not levels:
        return []
    smooth = [sum(part) / len(part) for part in
              (levels[max(0, i - 2):i + 3] for i in range(len(levels)))]
    # The quietest fifth is background; at least 10 dB so digital silence works.
    threshold = max(sorted(smooth)[len(smooth) // 5], 10.0) + _ABOVE_FLOOR_DB
    pieces: list[list[float]] = []
    for i, level in enumerate(smooth):
        if level <= threshold:
            continue
        t = i * _FRAME_S
        if pieces and t - pieces[-1][1] <= gap_s:
            pieces[-1][1] = t
        else:
            pieces.append([t, t])
    return [(a, b) for a, b in pieces if b - a >= _MIN_SPEECH_S]


def write_clips(path: Path, pieces: list[tuple[float, float]], out_dir: Path) -> list[Path]:
    """One WAV per piece, padded, in order."""
    clips = []
    with wave.open(str(path), "rb") as wav:
        rate, total = wav.getframerate(), wav.getnframes()
        for n, (start_s, end_s) in enumerate(pieces):
            first = max(0, round((start_s - _PAD_S[0]) * rate))
            last = min(total, round((end_s + _PAD_S[1]) * rate))
            wav.setpos(first)
            pcm = wav.readframes(last - first)
            clip = out_dir / f"{n:04d}.wav"
            with wave.open(str(clip), "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(rate)
                out.writeframes(pcm.ljust(round(_MIN_CLIP_S * rate) * 2, b"\0"))
            clips.append(clip)
    return clips


# --- whisper-cli ----------------------------------------------------------
def build_command(whisper_cli: str, model: Path, clips: list[Path]) -> list[str]:
    """One run (one model load) over every clip; writes ``<clip>.json`` beside each."""
    cmd = [whisper_cli, "-m", str(model), "-l", "no", "-t", "1", "-oj", "-np",
           "--prompt", PROMPT]
    for clip in clips:
        cmd += ["-f", str(clip), "-of", str(clip.with_suffix(""))]
    return cmd


def read_text(clip: Path) -> str:
    """What whisper heard in *clip*. Raises OSError/ValueError without a result."""
    obj = json.loads(clip.with_suffix(".json").read_text(encoding="utf-8",
                                                         errors="replace"))
    return " ".join(seg["text"].strip() for seg in obj["transcription"])


def model_path(voice: dict, data_root: Path) -> Path:
    """``[voice] model``: a path to a .bin, or an NB-Whisper size name."""
    model = str(voice["model"])
    if "/" in model or model.endswith(".bin"):
        return Path(model).expanduser()
    return data_root / "models" / f"ggml-nb-whisper-{model}.bin"


class Runner(Protocol):
    def run(self, cmd: list[str], timeout_s: float) -> str | None: ...
    def cancel(self) -> None: ...


class SubprocessRunner:
    """Runs whisper-cli at low priority; one run at a time, never raises."""

    def __init__(self):
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._cancelled = False

    def run(self, cmd: list[str], timeout_s: float) -> str | None:
        """Run to completion; None on success, else a one-line reason."""
        if shutil.which(cmd[0]) is None:
            return f"{cmd[0]} not found"
        # POSIX only: there nice execs the command, so kill() reaches whisper-cli.
        # Git Bash's nice on Windows starts a child that would outlive it.
        prefix = (["nice", "-n", "19"]
                  if os.name == "posix" and shutil.which("nice") else [])
        try:
            with self._lock:
                self._cancelled = False
                proc = self._proc = subprocess.Popen(
                    prefix + cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    encoding="utf-8", errors="replace")
        except OSError as exc:
            return str(exc)
        try:
            _, err = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return "timed out"
        finally:
            with self._lock:
                self._proc = None
        if self._cancelled:
            return "cancelled"
        if proc.returncode != 0:
            return err[-300:].strip() or f"{cmd[0]} exited {proc.returncode}"
        return None

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            if self._proc is not None:
                self._proc.kill()


# --- race -----------------------------------------------------------------
_LAGS_S = [n * 0.25 for n in range(-8, 33)]     # number called 2 s before … 8 s after
_SKIP_COST_S = 2.5      # leaving one number or crossing out costs this much lag error


def assign(utterances: list[Utterance], capture_ids: list[int],
           press_s: list[float] | None = None) -> dict[int, str | None]:
    """Give each capture the number called for it, or None.

    As many numbers as crossings: the k-th goes to the k-th. Otherwise something
    was missed or is not a call, and going by order would shift every later one,
    so the times decide when *press_s* (the presses, on the utterances' clock) is
    known."""
    if press_s is None or len(utterances) == len(capture_ids):
        pairs = {k: k for k in range(min(len(utterances), len(capture_ids)))}
    else:
        pairs = _match_times([u.start_s for u in utterances], press_s)
    return {cid: utterances[pairs[j]].value if j in pairs else None
            for j, cid in enumerate(capture_ids)}


def _match_times(calls: list[float], presses: list[float]) -> dict[int, int]:
    """{press index: call index}, in order, for the steady lag that fits best.

    The caller names a boat a roughly constant time after its press; for each
    candidate lag this is a classic alignment with a fixed cost per item skipped."""
    def table(lag: float) -> list[list[float]]:
        cost = [[j * _SKIP_COST_S for j in range(len(presses) + 1)]]
        for i, call in enumerate(calls, start=1):
            row = [i * _SKIP_COST_S]
            for j, press in enumerate(presses, start=1):
                row.append(min(cost[i - 1][j - 1] + abs(call - press - lag),
                               cost[i - 1][j] + _SKIP_COST_S, row[j - 1] + _SKIP_COST_S))
            cost.append(row)
        return cost

    # Evenly spaced crossings fit several lags equally well: prefer the shortest.
    lag = min(_LAGS_S, key=lambda lag: table(lag)[-1][-1] + 0.05 * abs(lag))
    cost, i, j, pairs = table(lag), len(calls), len(presses), {}
    while i and j:
        if cost[i][j] == cost[i - 1][j - 1] + abs(calls[i - 1] - presses[j - 1] - lag):
            i, j = i - 1, j - 1
            pairs[j] = i
        elif cost[i][j] == cost[i - 1][j] + _SKIP_COST_S:
            i -= 1
        else:
            j -= 1
    return pairs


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
        self._cancelled = threading.Event()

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
        self._cancelled.clear()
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
        pieces = find_speech(wav, self.gap_s)
        # Fresh directory per run: an older result can never be read by mistake.
        with tempfile.TemporaryDirectory(prefix="hof-asr-",
                                         ignore_cleanup_errors=True) as tmp:
            clips = write_clips(wav, pieces, Path(tmp))
            if self._cancelled.is_set():
                return err("cancelled")
            if clips:
                error = self.runner.run(
                    build_command(self.whisper_cli, self.model, clips), self.timeout_s)
                if error is not None:
                    return err(error)
            try:
                texts = [read_text(clip) for clip in clips]
            except (OSError, ValueError, TypeError, KeyError):
                return err("unreadable whisper output")
        # The raw record, for checking what was heard against the recording.
        wav.with_name("asr.json").write_text(json.dumps(
            [{"start_s": round(start, 2), "end_s": round(end, 2), "text": text}
             for (start, end), text in zip(pieces, texts)],
            ensure_ascii=False, indent=1), encoding="utf-8")
        utterances = [Utterance(value, start)
                      for (start, _end), text in zip(pieces, texts)
                      for value in numbers_in(text)]
        offset = race["audio_t0_offset_s"]
        if offset is not None:
            # Audio second s is gun time s + offset; below zero is pre-gun chatter.
            utterances = [u for u in utterances if u.start_s + offset >= 0]
        # In press order: a clone has a late sequence but its parent's press. A
        # crossing recorded after a restart has no audio.
        captures = sorted((c for c in self.storage.captures_for_race(race_id)
                           if not c["t0_reconstructed"]),
                          key=lambda c: (c["t_press"], c["sequence"]))
        press_s = None
        if offset is not None and not race["t0_reconstructed"]:
            press_s = [c["t_press"] - race["t0_monotonic"] - offset for c in captures]
        mapping = assign(utterances, [c["id"] for c in captures], press_s)
        self.storage.set_bow_suggestions(race_id, mapping)
        count = sum(v is not None for v in mapping.values())
        return TranscribeResult(race_id, count, utterances, None)

    def cancel(self) -> None:
        self._cancelled.set()
        self.runner.cancel()
