"""Structured logging (spec §6.9)."""
import json

from hallofframe import log


def test_timestamps_are_taken_at_emit_not_at_write(tmp_path, monkeypatch):
    clock = {"wall": 1000.0, "mono": 10.0}
    monkeypatch.setattr(log, "_NOW", lambda: clock["wall"])
    monkeypatch.setattr(log, "_MONO", lambda: clock["mono"])
    logger = log.HallOfFrameLogger(tmp_path / "x.jsonl")
    logger.info("controller", "capture", sequence=1)
    clock.update(wall=1005.0, mono=15.0)  # the listener only gets to it later
    logger.start()
    logger.stop()
    line = (tmp_path / "x.jsonl").read_text(encoding="utf-8")
    assert list(json.loads(line).items()) == [
        ("t_wall", 1000.0), ("t_mono", 10.0), ("level", "info"),
        ("component", "controller"), ("event", "capture"), ("sequence", 1)]
