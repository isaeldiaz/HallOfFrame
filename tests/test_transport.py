"""UsbTransport restart loop (spec §6.1); a sleeping child stands in for iproxy."""
from __future__ import annotations

import subprocess
import sys
import threading
import time

import pytest

from hallofframe import transport as transport_mod
from hallofframe.transport import TransportError, UsbTransport


@pytest.fixture
def spawned(monkeypatch):
    """Replace iproxy with a child that never opens the port; yields all children."""
    children = []
    real = subprocess.Popen

    def _popen(args, **kw):
        proc = real([sys.executable, "-c", "import time; time.sleep(60)"], **kw)
        children.append(proc)
        return proc

    monkeypatch.setattr(transport_mod.subprocess, "Popen", _popen)
    monkeypatch.setattr(UsbTransport, "_tcp_ready", lambda self: False)
    yield children
    for proc in children:
        if proc.poll() is None:
            proc.kill()
        proc.wait(5)


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    return predicate()


def test_stop_ends_an_unlimited_racing_retry(spawned):
    transport = UsbTransport(1, 1, udid="x")
    worker = threading.Thread(target=transport.ensure, args=(True,), daemon=True)
    worker.start()
    assert _wait_for(lambda: len(spawned) == 1)
    transport.stop()
    worker.join(5.0)
    assert not worker.is_alive()
    # Nothing was respawned behind stop()'s back.
    assert all(p.poll() is not None for p in spawned)
    count = len(spawned)
    transport.ensure(racing=True)  # a late monitor tick is a no-op too
    assert len(spawned) == count


def test_start_after_stop_works(spawned):
    transport = UsbTransport(1, 1, udid="x")
    transport.start()
    transport.stop()
    transport.start()
    assert transport.is_alive()
    transport.stop()
    assert not transport.is_alive()


def test_idle_restarts_stay_capped(spawned, monkeypatch):
    monkeypatch.setattr(UsbTransport, "wait_until_ready",
                        lambda self, timeout=10.0: False)
    transport = UsbTransport(1, 1, udid="x")
    with pytest.raises(TransportError, match="after 2 restarts"):
        transport.ensure(racing=False, max_restarts_idle=2)
    assert len(spawned) == 2
    transport.stop()


def test_the_restart_cap_starts_over_once_the_tunnel_works(spawned, monkeypatch):
    transport = UsbTransport(1, 1, udid="x")
    transport.start()
    transport.restart_count = 2
    monkeypatch.setattr(UsbTransport, "_tcp_ready", lambda self: True)
    transport.ensure(racing=False)
    assert transport.restart_count == 0
    transport.stop()
