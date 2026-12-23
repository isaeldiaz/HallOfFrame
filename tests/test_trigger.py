"""Trigger dispatch tests (Phase 0, step 0.6).

These feed synthetic key events straight into ``TriggerListener._dispatch`` so
no /dev/input device (and no evdev install) is required. The kernel-timestamp
semantics are exercised directly: the timestamp passed in is used verbatim.
"""
from __future__ import annotations

import sys
import threading
import time
import types

import pytest

from hallofframe.trigger import TriggerError, TriggerListener


def make_listener(debounce_ms: float = 20.0,
                  keycodes: tuple[int, ...] = (57,)) -> TriggerListener:
    listener = TriggerListener.__new__(TriggerListener)
    listener.handlers = {}
    listener.keycodes = set(keycodes)
    listener.debounce_s = debounce_ms / 1000.0
    listener._last_trigger_mono = 0.0
    listener.debounce_suspect_count = 0
    listener.calls = []
    for code in keycodes:
        listener.handlers[code] = (
            lambda ts, c, suspect, _l=listener:
                _l.calls.append((ts, c, suspect))
        )
    return listener


class _LoopDevice:
    """An opened evdev device: yields *events*, then fails like an unplug."""

    fd = 0

    def __init__(self, events=(), error=None):
        self._events = list(events)
        self._error = error

    def read_loop(self):
        yield from self._events
        if self._error is not None:
            raise self._error

    def grab(self):
        pass

    def ungrab(self):
        pass

    def close(self):
        pass


@pytest.fixture
def open_listener(monkeypatch):
    """Factory: a real TriggerListener on a stub evdev device (no hardware)."""
    def _open(device, handlers=None, **kw):
        monkeypatch.setitem(sys.modules, "evdev", types.SimpleNamespace(
            InputDevice=lambda path: device,
            UInputError=type("UInputError", (Exception,), {}),
            ecodes=types.SimpleNamespace(EV_KEY=1)))
        monkeypatch.setattr(TriggerListener, "_verify_clock_domain",
                            lambda self: None)
        return TriggerListener("/dev/input/event7", handlers or {},
                               clock_monotonic=False, **kw)
    return _open


def test_does_not_shadow_thread_stop(open_listener):
    # threading.Thread owns ``_stop`` up to Python 3.12; an Event there breaks
    # join()/is_alive() once the thread has finished.
    listener = open_listener(_LoopDevice())
    assert not isinstance(getattr(listener, "_stop", None), threading.Event)
    listener.start()
    listener.join(5.0)
    assert not listener.is_alive()
    listener.stop()


def _unplugged():
    return OSError(19, "No such device")


def test_device_loss_is_reported(open_listener):
    lost = []
    event = types.SimpleNamespace(type=1, code=57, value=1,
                                  timestamp=lambda: 1000.0)
    calls = []
    listener = open_listener(_LoopDevice([event], _unplugged()),
                             {57: lambda *a: calls.append(a)},
                             on_lost=lost.append)
    listener.run()
    assert calls == [(1000.0, 57, False)]
    assert len(lost) == 1
    assert "/dev/input/event7" in lost[0] and "No such device" in lost[0]


def test_device_error_while_stopping_is_not_a_loss(open_listener):
    lost = []
    device = _LoopDevice(error=_unplugged())
    listener = open_listener(device, on_lost=lost.append)
    real_loop = device.read_loop

    def read_loop():
        listener.stop()  # stop() arrives while the loop is blocked reading
        yield from real_loop()

    device.read_loop = read_loop
    listener.run()
    assert lost == []


def test_on_lost_failure_does_not_escape(open_listener):
    def _boom(message):
        raise RuntimeError("window is gone")

    open_listener(_LoopDevice(error=_unplugged()), on_lost=_boom).run()
    open_listener(_LoopDevice(error=_unplugged())).run()  # no callback at all


def test_build_trigger_names_the_lost_device(open_listener, config, monkeypatch):
    pytest.importorskip("PySide6")
    from hallofframe.main import build_trigger

    open_listener(_LoopDevice(error=_unplugged()))  # installs the evdev stub
    monkeypatch.setattr(TriggerListener, "_apply_clock_domain", lambda self: None)
    cfg = config(trigger={"device_path": "/dev/button",
                          "end_device_path": "/dev/keyboard"})
    lost = []
    noop = lambda *a: None
    primary, fallback, extras = build_trigger(cfg, noop, noop, noop,
                                              on_lost=lost.append)
    for listener in [primary] + extras:
        listener.join(5.0)
    assert fallback is False
    assert len(lost) == 2
    button = next(m for m in lost if "/dev/button" in m)
    keyboard = next(m for m in lost if "/dev/keyboard" in m)
    assert "timing" in button.lower()
    assert "end-race" in keyboard.lower()


def test_key_up_is_ignored():
    listener = make_listener()
    listener._dispatch(57, 0, 1000.0)
    assert listener.calls == []
    assert listener._last_trigger_mono == 0.0


def test_auto_repeat_is_ignored():
    listener = make_listener()
    listener._dispatch(57, 2, 1000.0)
    assert listener.calls == []
    assert listener._last_trigger_mono == 0.0


def test_second_press_inside_debounce_is_delivered_suspect():
    listener = make_listener(debounce_ms=20.0)
    listener._dispatch(57, 1, 1000.0)
    listener._dispatch(57, 1, 1000.01)  # 10 ms later, inside the window
    assert listener.calls == [(1000.0, 57, False), (1000.01, 57, True)]
    assert listener.debounce_suspect_count == 1


def test_press_after_debounce_is_not_suspect():
    listener = make_listener(debounce_ms=20.0)
    listener._dispatch(57, 1, 1000.0)
    listener._dispatch(57, 1, 1000.05)  # 50 ms later, outside the window
    assert listener.calls == [(1000.0, 57, False), (1000.05, 57, False)]
    assert listener.debounce_suspect_count == 0


def test_unknown_keycode_is_ignored():
    listener = make_listener(keycodes=(57,))
    listener._dispatch(99, 1, 1000.0)
    assert listener.calls == []
    assert listener._last_trigger_mono == 0.0


class _FakeDevice:
    fd = 0

    def __init__(self, event):
        self._event = event

    def read_one(self):
        return self._event


def _clock_check_listener(event, monkeypatch):
    import select
    listener = TriggerListener.__new__(TriggerListener)
    listener._device = _FakeDevice(event)
    monkeypatch.setattr(select, "select", lambda *a, **k: ([0], [], []))
    return listener


def test_clock_domain_mismatch_raises(monkeypatch):
    class Event:
        def timestamp(self):
            return 1000.0  # CLOCK_REALTIME-ish, far from monotonic

    with pytest.raises(TriggerError):
        _clock_check_listener(Event(), monkeypatch)._verify_clock_domain()


def test_clock_domain_match_passes(monkeypatch):
    class Event:
        def timestamp(self):
            return time.monotonic()

    # No exception.
    _clock_check_listener(Event(), monkeypatch)._verify_clock_domain()


def test_timestamp_is_used_verbatim():
    listener = make_listener()
    listener._dispatch(57, 1, 12345.678)
    assert listener.calls == [(12345.678, 57, False)]
    assert listener._last_trigger_mono == 12345.678


from hallofframe.trigger import device_identity, is_internal_keyboard

_NAMES = {}


class _Dev:
    def __init__(self, path):
        self.name, self.phys = _NAMES["name"], _NAMES["phys"]

    def close(self):
        pass


def _fake_evdev(monkeypatch, name, phys):
    _NAMES["name"], _NAMES["phys"] = name, phys
    monkeypatch.setitem(sys.modules, "evdev",
                        types.SimpleNamespace(InputDevice=_Dev))


def test_internal_keyboard_by_name(monkeypatch):
    _fake_evdev(monkeypatch, "AT Translated Set 2 keyboard",
                "isa0060/serio0/input0")
    assert is_internal_keyboard("/dev/input/event3") is True


def test_internal_keyboard_by_phys_only(monkeypatch):
    _fake_evdev(monkeypatch, "Other", "isa0060/serio0/input0")
    assert is_internal_keyboard("/dev/input/event3") is True


def test_internal_keyboard_handles_none_phys(monkeypatch):
    _fake_evdev(monkeypatch, "Other", None)
    assert is_internal_keyboard("/dev/input/event3") is False


def test_external_button(monkeypatch):
    _fake_evdev(monkeypatch, "SayoDevice", "usb-0000:00:14.0-1/input0")
    assert is_internal_keyboard("/dev/input/event3") is False


def test_no_evdev_is_false(monkeypatch):
    monkeypatch.setitem(sys.modules, "evdev", None)
    assert device_identity("/dev/input/event3") == ("", "")
    assert is_internal_keyboard("/dev/input/event3") is False


def test_unopenable_is_false(monkeypatch):
    def _raise(path):
        raise OSError("cannot open")

    monkeypatch.setitem(sys.modules, "evdev",
                        types.SimpleNamespace(InputDevice=_raise))
    assert is_internal_keyboard("/dev/input/event3") is False


def test_empty_path():
    assert device_identity("") == ("", "")
    assert is_internal_keyboard("") is False
