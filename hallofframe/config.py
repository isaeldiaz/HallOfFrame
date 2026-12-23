"""Configuration load for HallOfFrame.

config.toml is HAND-EDITED and never written by the application (spec v1.2
§6.7, §8). Everything machine-produced — the latency calibration result — lives
in the calibration file; the application derives ``delta`` from that plus
``reaction_offset_ms`` out of config.toml at race start (spec §5.4, §8).
``settings.json`` (calibration-dialog output) overrides config.toml per
section/key at load time; the app never writes config.toml.
"""
from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


SETTINGS_FILENAME = "settings.json"   # machine-written overrides: {"<section>": {"<key>": value}}


class ConfigError(Exception):
    """Raised when configuration is missing or malformed."""


DEFAULTS: dict[str, Any] = {
    "paths": {"data_root": "~/regatta-data", "event_name": "event"},
    "transport": {
        # False skips UsbTransport entirely (no iproxy, no device check), so
        # [stream] url can point at a network source such as the fake camera
        # (plan step 7.4). True is the normal phone-over-USB path.
        "enabled": True,
        "local_port": 8081,
        "device_port": 8081,
        "udid": "",
        "iproxy_path": "iproxy",
        "max_restarts_idle": 3,
        "max_restarts_racing": 0,  # 0 = unlimited with backoff (§6.5)
    },
    "stream": {
        # Path verified on IP Camera Lite (2026-08-22): /video, not /live.
        # App- and version-dependent per spec §8, §9.2.
        "url": "http://127.0.0.1:8081/video",
        "username": "admin",
        "password": "admin",
        "buffer_seconds": 10.0,
        "assumed_fps": 30,
        "require_content_length": True,
    },
    "timing": {
        "viewing_mode": "water",
        "reaction_offset_ms": 0.0,
        "debounce_ms": 20,
        "start_mode": "direct",
        "radio_delay_ms": 0.0,
        "image_mode": "auto",  # "auto" | "off" — off = timing-only, no camera
    },
    "capture": {
        "window_before_ms": 500,
        "window_after_ms": 500,
    },
    "trigger": {
        "device_path": "/dev/input/event3",  # internal keyboard
        # Optional second evdev device that handles ONLY the end keycodes and is
        # NEVER grabbed, so Qt keeps receiving keys (e.g. future boat-number
        # entry) while the timing device is grabbed during a race. Empty string =
        # single-device behaviour (end handled on device_path too).
        "end_device_path": "",
        "crossing_keycodes": [57],  # KEY_SPACE — operator choice (see §6.4)
        "start_keycodes": [28],  # KEY_ENTER
        "end_keycodes": [88],  # KEY_F12 — finish the race (see §6.4)
        "grab_device": True,
    },
    "races": {
        "csv_path": "{event_name}_races.csv",
    },
    "ui": {
        "finish_line_x": 0.5,
        "preview_fps": 10,
    },
    "web": {
        "enabled": True,
        "host": "127.0.0.1",
        "port": 8080,
        "copy_heading": True,  # include the Race ID/Heat/Category/Gun-start block when copying a race table
        # Deferred-photo thumbnails (spec §13.3): the web process makes and
        # caches ≤ thumb_width-px thumbnails itself under <cache_dir>/thumbs/.
        "thumb_width": 480,
        "thumb_quality": 75,
        "cache_dir": "web-cache",  # relative to data_root; absolute allowed
    },
    # Booth audio (§13.3.4). R2 reads enabled/input/play_before_s/play_after_s;
    # transcribe/model/whisper_cli/utterance_gap_s/transcribe_timeout_s are the ASR
    # suggestions (asr.py).
    "voice": {
        "enabled": False,
        "input": "default",  # ALSA PCM for arecord -D
        "output": "default",  # ALSA PCM for aplay -D
        "mixer_card": "",      # amixer -c <card>; "" = default card ("amixer -c 0 scontrols" lists controls)
        "mixer": [],           # ["Capture 60%", "Mic Boost 0%"]: amixer sset entries applied at app start
        "gain_db": 0.0,        # playback make-up gain (dB); clipped to int16 after gain
        "highpass_hz": 0.0,    # playback one-pole high-pass; 0 disables (150 cuts hum/thumps)
        "press_mute_ms": 0,    # playback: mute ±press_mute_ms/2 around t_press (button click); 0 disables
        "play_before_s": 3.0,
        "play_after_s": 5.0,
        "transcribe": False,
        "model": "base",       # NB-Whisper ggml name tiny|base|small, or a path to a .bin
        "whisper_cli": "whisper-cli",  # name on PATH or absolute path
        "utterance_gap_s": 0.4,        # a longer silence starts the next bow number
        "transcribe_timeout_s": 600,
        "transcribe_before_s": 1.0,    # unused since §13.3.4 (whole-race transcription)
        "transcribe_after_s": 4.0,     # unused, as above
    },
    "scratchpad": {"enabled": False},  # §13.3: live bow-number scratchpad (two-operator booth)
}


@dataclass
class Config:
    data: dict[str, Any]
    path: Path
    overrides: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)  # overrides dropped at load

    @property
    def settings_path(self) -> Path:
        return self.data_root / SETTINGS_FILENAME

    @property
    def data_root(self) -> Path:
        raw = self.data.get("paths", {}).get("data_root", "~/regatta-data")
        # Expand both `~` and `$HOME`/`$VAR` (README documents `$HOME/...`).
        return Path(os.path.expanduser(os.path.expandvars(raw))).resolve()

    @property
    def event_name(self) -> str:
        """Competition/event name carried by generated data (DB, logs, CSV)."""
        raw = self.data.get("paths", {}).get("event_name", "event")
        return str(raw).strip() or "event"

    def section(self, name: str) -> dict[str, Any]:
        user = self.data.get(name, {})
        merged = dict(DEFAULTS[name])
        merged.update(user)
        merged.update(self.overrides.get(name, {}))
        for key, value in merged.items():
            if isinstance(value, str) and "{event_name}" in value:
                merged[key] = value.replace("{event_name}", self.event_name)
        return merged

    def load_overrides(self) -> None:
        """Read settings.json into ``self.overrides``. A bad file or value is
        dropped and noted in ``self.warnings``; it never blocks start-up."""
        overrides: dict[str, Any] = {}
        self.warnings = []
        path = self.settings_path
        try:
            raw = json.loads(path.read_text())
            if not isinstance(raw, dict):
                raise ValueError("not a JSON object")
        except FileNotFoundError:
            raw = {}
        except (OSError, ValueError) as exc:
            self.warnings.append(f"{path}: ignored ({exc})")
            raw = {}
        for section, values in raw.items():
            if not isinstance(values, dict):
                self.warnings.append(f"{path}: [{section}] ignored (not an object)")
                continue
            good = {}
            for key, value in values.items():
                try:
                    _check_type(section, key, value, path)
                    _validate({section: {key: value}}, path)
                except ConfigError as exc:
                    self.warnings.append(f"{exc} — setting ignored")
                else:
                    good[key] = value
            overrides[section] = good
        self.overrides = overrides

    def write_overrides(self, section: str, values: dict[str, Any]) -> Path:
        """Merge *values* into the section and write the whole file as JSON."""
        if section not in DEFAULTS:
            raise ValueError(section)
        self.overrides.setdefault(section, {}).update(values)
        path = self.settings_path
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, json.dumps(self.overrides, indent=2, sort_keys=True) + "\n")
        return path


def write_atomic(path: Path, text: str) -> None:
    """Write *text* via a temp file and ``os.replace``, so a crash or a full
    disk leaves the previous file intact."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _check_type(section: str, key: str, value: Any, path: Path) -> None:
    """Raise when *value* is not the JSON type of the key's default. An unknown
    section or key passes: nothing reads it."""
    default = DEFAULTS.get(section, {}).get(key)
    if default is None:
        return
    # bool is an int in Python, so it is compared separately from numbers.
    if isinstance(default, (int, float)) and not isinstance(default, bool):
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    else:
        ok = isinstance(value, type(default))
    if not ok:
        raise ConfigError(f"{path}: [{section}] {key} has the wrong type ({value!r})")


def _validate(raw: dict[str, Any], path: Path) -> None:
    timing = raw.get("timing", {})
    if timing.get("viewing_mode", "water") not in ("water", "screen"):
        raise ConfigError(
            f"{path}: [timing] viewing_mode must be 'water' or 'screen'")
    if timing.get("start_mode", "direct") not in ("direct", "radio", "external"):
        raise ConfigError(
            f"{path}: [timing] start_mode must be direct|radio|external")
    if timing.get("image_mode", "auto") not in ("auto", "off"):
        raise ConfigError(
            f"{path}: [timing] image_mode must be 'auto' or 'off'")
    voice = raw.get("voice", {})
    for key in ("utterance_gap_s", "transcribe_timeout_s"):
        value = voice.get(key, 1)
        if not isinstance(value, (int, float)) or value <= 0:
            raise ConfigError(f"{path}: [voice] {key} must be a number > 0")


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    """Load config.toml. If *path* is None, look in the default data root."""
    if path is None:
        data_root = Path(os.path.expanduser("~/regatta-data"))
        path = data_root / "config.toml"
    cfg_path = Path(path)
    if not cfg_path.exists():
        raise ConfigError(f"config file not found: {cfg_path}")
    with open(cfg_path, "rb") as fh:
        try:
            raw = tomllib.load(fh)
        except ValueError as exc:  # TOMLDecodeError or a non-UTF-8 file
            raise ConfigError(f"{cfg_path}: {exc}") from exc
    _validate(raw, cfg_path)
    cfg = Config(data=raw, path=cfg_path)
    # settings.json (calibration dialog output) overrides config.toml; the app never writes config.toml
    cfg.load_overrides()
    return cfg
