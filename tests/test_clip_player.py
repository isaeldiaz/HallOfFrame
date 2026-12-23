"""ClipPlayer lifecycle with an injected player process."""
from __future__ import annotations

import io
from unittest import mock

import pytest

pytest.importorskip("PySide6")

from hallofframe.ui.clip_player import ClipPlayer

pytestmark = pytest.mark.qt


def _proc(returncode=None, stderr=b""):
    return mock.Mock(returncode=returncode, stdin=None, stderr=io.BytesIO(stderr),
                     poll=mock.Mock(return_value=returncode))


def _player(play):
    player = ClipPlayer(100, play=play)
    seen = []
    player.error.connect(seen.append)
    player.stopped.connect(lambda: seen.append("stopped"))
    return player, seen


def test_play_replaces_the_running_clip_and_stop_is_idempotent(qapp):
    first, second = _proc(), _proc()
    play = mock.Mock(side_effect=[first, second])
    player, seen = _player(play)
    player.stop()
    assert seen == []
    assert player.play(b"a", "dev1")
    assert player.play(b"b", "dev2")
    assert play.call_args_list == [mock.call(b"a", device="dev1"),
                                   mock.call(b"b", device="dev2")]
    first.kill.assert_called_once()
    second.kill.assert_not_called()
    player.stop()
    player.stop()
    second.kill.assert_called_once()
    assert second.stderr.closed
    assert seen == ["stopped", "stopped"]
    assert not player._timer.isActive()


def test_missing_player_reports_and_returns_false(qapp):
    player, seen = _player(lambda pcm, device: None)
    assert player.play(b"a", "default") is False
    assert seen == ["aplay not available — install alsa-utils"]
    assert not player._timer.isActive()


def test_failed_exit_reports_the_last_stderr_line(qapp):
    proc = _proc(returncode=1, stderr=b"warning\nno such device\n")
    player, seen = _player(lambda pcm, device: proc)
    player.play(b"a", "default")
    player._poll()
    assert seen == ["stopped", "aplay failed: no such device"]
    proc.kill.assert_not_called()
    assert proc.stderr.closed


def test_clean_exit_only_reports_stopped(qapp):
    player, seen = _player(lambda pcm, device: _proc(returncode=0))
    player.play(b"a", "default")
    player._poll()
    assert seen == ["stopped"]
