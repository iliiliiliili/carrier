"""spinwatch: the CPU-spin watchdog + SIGUSR1 stack dump.

Locks in:
  - install() is idempotent and registers a SIGUSR1 handler that dumps.
  - a manual ``kill -USR1`` writes a timestamped dump file.
  - the watchdog auto-fires during a real main-thread CPU spin.
  - uninstall() restores SIGUSR1 to its default and stops the thread.
"""

from __future__ import annotations

import glob
import os
import signal
import time

from carrier.core import spinwatch


def _dumps() -> set:
    home = os.environ.get("CARRIER_HOME") or os.path.expanduser("~/.carrier")
    return set(glob.glob(os.path.join(home, "spindump-*.txt")))


def test_install_idempotent_and_handler_registered():
    spinwatch.install()
    spinwatch.install()
    assert spinwatch._installed is True
    assert signal.getsignal(signal.SIGUSR1) is spinwatch._dump_stack
    spinwatch.uninstall()


def test_manual_sigusr1_dump_writes_file(home, monkeypatch):
    monkeypatch.setenv("CARRIER_HOME", str(home))
    spinwatch.install()
    try:
        before = _dumps()
        os.kill(os.getpid(), signal.SIGUSR1)
        deadline = time.time() + 3
        while time.time() < deadline:
            if _dumps() - before:
                break
            time.sleep(0.05)
        new = _dumps() - before
        assert new, "SIGUSR1 did not produce a dump file"
        txt = open(sorted(new)[-1], encoding="utf-8").read()
        assert "most recent call first" in txt
        assert "Thread" in txt
    finally:
        spinwatch.uninstall()


def test_watchdog_autofire_on_spin(home, monkeypatch):
    monkeypatch.setenv("CARRIER_HOME", str(home))
    # Fast thresholds so the test runs in seconds.
    spinwatch.SAMPLE_S = 0.8
    spinwatch.CPU_THRESHOLD_FRACTION = 0.5
    spinwatch.MIN_REFIRE_S = 3.0
    spinwatch.install()
    try:
        before = _dumps()
        # Busy-spin the MAIN thread (the one that receives SIGUSR1).
        t0 = time.time()
        x = 0
        while time.time() - t0 < 2.5:
            x += (x * x) % 7
        # Give the watchdog a beat to write the dump.
        deadline = time.time() + 3
        while time.time() < deadline:
            if _dumps() - before:
                break
            time.sleep(0.05)
        assert _dumps() - before, "watchdog did not auto-fire on a real spin"
    finally:
        spinwatch.uninstall()
        # Reset module-level thresholds for other tests.
        spinwatch.SAMPLE_S = 3.0
        spinwatch.CPU_THRESHOLD_FRACTION = 0.85
        spinwatch.MIN_REFIRE_S = 30.0


def test_uninstall_restores_signal():
    spinwatch.install()
    spinwatch.uninstall()
    assert spinwatch._installed is False
    assert signal.getsignal(signal.SIGUSR1) == signal.SIG_DFL
