"""Process-wide signal bus singleton (one carrier server owns all sessions)."""

from __future__ import annotations

from .bus import SignalBus
from .signals import Signal

_bus: SignalBus | None = None


def get_bus() -> SignalBus:
    global _bus
    if _bus is None:
        _bus = SignalBus()
    return _bus


def reset_bus() -> None:
    """Test helper."""
    global _bus
    _bus = None
