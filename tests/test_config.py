"""Config loading (spec §8)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from hallofframe.config import Config, ConfigError, load_config, write_atomic


def test_data_root_expands_tilde_and_env(tmp_path, monkeypatch):
    monkeypatch.setenv("REGA_HOME", str(tmp_path))
    cfg = Config(data={"paths": {"data_root": "$REGA_HOME/data"}},
                 path=tmp_path / "config.toml")
    assert cfg.data_root == (tmp_path / "data").resolve()


def test_data_root_expands_tilde(monkeypatch):
    cfg = Config(data={"paths": {"data_root": "~/rega"}},
                 path=Path("/tmp/config.toml"))
    assert cfg.data_root == (Path.home() / "rega").resolve()


def test_section_merges_overrides(config):
    cfg = config(voice={"input": "plughw:1,0"})
    cfg.overrides = {"voice": {"input": "hw:2,0", "gain_db": 6.0}}
    s = cfg.section("voice")
    assert s["input"] == "hw:2,0"
    assert s["gain_db"] == 6.0
    assert s["output"] == "default"


def test_write_then_load_overrides(config):
    cfg = config()
    p = cfg.write_overrides("voice", {"input": "hw:2,0", "mixer": ["Capture 60%"]})
    cfg.write_overrides("voice", {"gain_db": 3.0})
    fresh = Config(data={}, path=p.parent / "config.toml")
    fresh.data["paths"] = {"data_root": str(p.parent)}
    fresh.load_overrides()
    assert p == cfg.data_root / "settings.json"
    assert json.loads(p.read_text()) == {
        "voice": {"gain_db": 3.0, "input": "hw:2,0", "mixer": ["Capture 60%"]}}
    assert fresh.section("voice")["input"] == "hw:2,0"


def test_load_overrides_tolerates_garbage(config):
    cfg = config()
    p = cfg.settings_path
    p.write_text("{nope")
    cfg.load_overrides()
    assert cfg.overrides == {}
    p.write_text("[1]")
    cfg.load_overrides()
    assert cfg.overrides == {}
    p.write_text('{"voice": 5, "web": {"port": 9}}')
    cfg.load_overrides()
    assert cfg.overrides == {"web": {"port": 9}}
    assert cfg.section("web")["port"] == 9


def test_write_overrides_unknown_section(config):
    with pytest.raises(ValueError):
        config().write_overrides("nope", {})


def test_load_config_reads_settings(tmp_path):
    (tmp_path / "config.toml").write_text(f'[paths]\ndata_root = "{tmp_path.as_posix()}"\n')
    (tmp_path / "settings.json").write_text('{"voice": {"input": "hw:9,0"}}')
    cfg = load_config(tmp_path / "config.toml")
    assert cfg.section("voice")["input"] == "hw:9,0"


@pytest.mark.parametrize("body", [b"[timing\n", b"x = \n", b"name = '\xe9'\n"])
def test_unparseable_toml_is_a_config_error(tmp_path, body):
    p = tmp_path / "config.toml"
    p.write_bytes(body)
    with pytest.raises(ConfigError, match="config.toml"):
        load_config(p)


def _load_with_settings(tmp_path, settings):
    (tmp_path / "config.toml").write_text(
        f'[paths]\ndata_root = "{tmp_path.as_posix()}"\n'
        '[timing]\nviewing_mode = "screen"\n')
    (tmp_path / "settings.json").write_text(settings)
    return load_config(tmp_path / "config.toml")


def test_bad_overrides_are_dropped_with_a_warning(tmp_path):
    cfg = _load_with_settings(tmp_path, json.dumps({
        "timing": {"viewing_mode": "wter", "debounce_ms": 15},
        "voice": {"gain_db": "loud", "enabled": 1, "mixer": "Capture 60%",
                  "highpass_hz": 150, "input": "hw:1,0"},
        "web": 5}))
    assert cfg.overrides == {"timing": {"debounce_ms": 15},
                             "voice": {"highpass_hz": 150, "input": "hw:1,0"}}
    assert cfg.section("timing")["viewing_mode"] == "screen"  # config.toml value
    assert len(cfg.warnings) == 5
    for name in ("viewing_mode", "gain_db", "enabled", "mixer", "web"):
        assert any(name in w for w in cfg.warnings), name


def test_good_or_missing_settings_give_no_warning(tmp_path):
    assert _load_with_settings(tmp_path, '{"voice": {"gain_db": 3}}').warnings == []
    (tmp_path / "settings.json").unlink()
    assert load_config(tmp_path / "config.toml").warnings == []


def test_corrupt_settings_warns_and_starts(tmp_path):
    cfg = _load_with_settings(tmp_path, "{nope")
    assert cfg.overrides == {}
    assert len(cfg.warnings) == 1


def test_write_atomic_failure_keeps_the_old_file(tmp_path, monkeypatch):
    p = tmp_path / "x.json"
    write_atomic(p, "old\n")
    monkeypatch.setattr("hallofframe.config.os.replace",
                        lambda *a: (_ for _ in ()).throw(OSError("full")))
    with pytest.raises(OSError):
        write_atomic(p, "new\n")
    assert p.read_text() == "old\n"
    assert [f.name for f in tmp_path.iterdir()] == ["x.json"]  # no temp left


def test_machine_written_files_are_written_atomically(config, data_root, monkeypatch):
    from hallofframe import calibration

    replaced = []
    real = os.replace
    monkeypatch.setattr("hallofframe.config.os.replace",
                        lambda a, b: (replaced.append(Path(b).name), real(a, b)))
    config().write_overrides("voice", {"gain_db": 1.0})
    calibration.write_calibration(data_root, 50.0, 1.0, [50.0], "water",
                                  "10x10", 30, "wide", 100)
    calibration.update_reaction(
        data_root, "visual",
        {"median_ms": 200.0, "iqr_ms": 1.0, "mean_ms": 200.0, "n": 6},
        [200.0] * 6, "qt")
    assert replaced == ["settings.json", "calibration.json", "calibration.json"]
    assert calibration.Calibration.load(data_root).latency_median_ms == 50.0


def test_voice_defaults_include_asr_keys(config):
    voice = config().section("voice")
    assert voice["whisper_cli"] == "whisper-cli"
    assert voice["utterance_gap_s"] == 0.6
    assert voice["transcribe_timeout_s"] == 1800


@pytest.mark.parametrize("line", ["utterance_gap_s = 0", "transcribe_timeout_s = -1",
                                  'utterance_gap_s = "x"'])
def test_voice_asr_numbers_must_be_positive(tmp_path, line):
    path = tmp_path / "config.toml"
    path.write_text(f"[voice]\n{line}\n")
    with pytest.raises(ConfigError):
        load_config(path)
