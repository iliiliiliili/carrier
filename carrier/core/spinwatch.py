"""CPU-spin watchdog for the carrier web process (no sudo, no py-spy).

When the asyncio event loop gets starved by a tight non-yielding Python loop
—the "UI stuck / healthz times out / 100% CPU, state R" failure—the process is
otherwise un-dumpable without ``sudo``/``py-spy`` (ptrace). This module makes
the *next* occurrence self-diagnosing:

1. Registers a ``faulthandler`` hook for ``SIGUSR1`` on the main thread:
   ``kill -USR1 <pid>`` prints every thread's Python stack to stderr (→
   journal) AND to a timestamped file under the carrier home — the exact line
   that is spinning.
2. Runs a lightweight **daemon thread** that watches the main thread's CPU
   time (``/proc/<pid>/task/<main_tid>/stat``). If it burns more than a
   threshold over a short window, the loop is monopolized by a non-yielding
   spin — the thread re-raises that SIGUSR1 so the stack dump fires on its
   own.

The handler only *dumps*; it never terminates the process, so a misfire is
harmless and the service stays recoverable (restart) as before.
"""

from __future__ import annotations

import atexit
import faulthandler
import os
import signal
import sys
import threading
import time
from pathlib import Path

_installed = False
_watch_thread: threading.Thread | None = None
_stop = threading.Event()
_lock = threading.Lock()

# Fire the dump if the main thread consumed more than this fraction of CPU
# time over a window of ``SAMPLE_S`` (i.e. ~ pegged at 100% for the window).
SAMPLE_S = 3.0
CPU_THRESHOLD_FRACTION = 0.85
# Do not re-dump more often than this while a stall persists.
MIN_REFIRE_S = 30.0


def _dump_path() -> Path:
    try:
        from .config import carrier_home
        base = carrier_home()
    except Exception:
        base = Path.home() / ".carrier"
    base.mkdir(parents=True, exist_ok=True)
    return base / f"spindump-{int(time.time())}.txt"


def _dump_stack(signum=None, frame=None) -> None:
    """Signal handler: dump to stderr (→ journal) and a timestamped file.

    Registered for SIGUSR1, so it is called as ``_dump_stack(signum, frame)``;
    the arguments are ignored — we only need the running frame to be present
    so faulthandler can walk the real stacks.
    """
    try:
        faulthandler.dump_traceback(all_threads=True)
    except Exception:
        pass
    try:
        with _dump_path().open("w", encoding="utf-8") as fh:
            faulthandler.dump_traceback(file=fh, all_threads=True)
    except Exception:
        pass


def _main_utime_ticks() -> int:
    """User-space CPU ticks of the process main thread (the event loop).

    ``/proc/<pid>/task/<pid>/stat`` field 14 is utime; the comm field (2)
    may contain spaces, so split off everything after the last ')' and take
    index 11 (state=0 … utime=11 in that suffix).
    """
    try:
        pid = os.getpid()
        raw = open(f"/proc/{pid}/task/{pid}/stat", encoding="ascii",
                   errors="replace").read()
        tail = raw.rsplit(")", 1)[1].split()
        return int(tail[11])
    except Exception:
        return -1


def _watch() -> None:
    """Watch the main thread's CPU; on a sustained spin, self-dump the stack.

    Bounded by the module-level ``_stop`` event so ``uninstall()`` can
    actually retire this thread (a live thread is the thing that would fire
    SIGUSR1 into a SIG_DFL handler and kill the process on teardown)."""
    last_t = time.monotonic()
    last_ticks = _main_utime_ticks()
    last_fire = 0.0
    hz = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
    while not _stop.is_set():
        if _stop.wait(SAMPLE_S):
            return
        now = time.monotonic()
        ticks = _main_utime_ticks()
        if ticks < 0 or last_ticks < 0:
            last_t, last_ticks = now, ticks
            continue
        elapsed = max(now - last_t, 1e-6)
        cpu_seconds = (ticks - last_ticks) / hz
        last_t, last_ticks = now, ticks
        if (cpu_seconds / elapsed >= CPU_THRESHOLD_FRACTION
                and now - last_fire >= MIN_REFIRE_S):
            last_fire = now
            # Re-raise SIGUSR1 → the main thread's faulthandler hook dumps
            # every Python stack (it interrupts the spin at a bytecode
            # boundary to print). Never raises out of the handler.
            try:
                os.kill(os.getpid(), signal.SIGUSR1)
            except Exception:
                pass


def install() -> None:
    """Idempotently enable SIGUSR1 stack dumps + the CPU watchdog.

    Safe to call from the CLI (before ``uvicorn.run``): it registers the
    faulthandler hook on the main thread and starts the watchdog thread.
    """
    global _installed, _watch_thread
    with _lock:
        if _installed:
            return
        _installed = True
        _stop.clear()
        try:
            faulthandler.enable(file=sys.stderr)
        except Exception:
            pass
        # Plain signal handler (NOT faulthandler.register, which would replace
        # it and drop the file write): _dump_stack does BOTH the stderr dump
        # (→ journal) and the timestamped file. Signature is (signum, frame).
        try:
            signal.signal(signal.SIGUSR1, _dump_stack)
        except (ValueError, AttributeError, OSError):
            pass  # not on main thread / unsupported; manual kill -USR1 still works
        _watch_thread = threading.Thread(
            target=_watch, daemon=True, name="carrier-spinwatch")
        _watch_thread.start()


def uninstall() -> None:
    """Stop the watchdog and restore SIGUSR1 to its default.

    Order matters: retire the `_watch` thread FIRST, then reset the handler.
    If the thread were still alive when SIGUSR1 became SIG_DFL, a stray fire
    from it would terminate the whole process.
    """
    global _installed, _watch_thread
    with _lock:
        if not _installed:
            return
        _installed = False
        _stop.set()
        thread = _watch_thread
        _watch_thread = None
    # Give the thread a bounded time to exit its current sleep and notice the
    # stop event (it re-checks every SAMPLE_S). Bounded so we never hang.
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=2.0)
    try:
        signal.signal(signal.SIGUSR1, signal.SIG_DFL)
    except (ValueError, AttributeError, OSError):
        pass


def _atexit_hook() -> None:
    uninstall()


atexit.register(_atexit_hook)
