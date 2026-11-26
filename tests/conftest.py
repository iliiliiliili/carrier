"""Shared fixtures: an isolated CARRIER_HOME so tests never touch real state."""

from __future__ import annotations

import os
import pathlib
import tempfile

import pytest


@pytest.fixture()
def home(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    home = tmp_path / "carrier-home"
    home.mkdir()
    monkeypatch.setenv("CARRIER_HOME", str(home))
    # reset the bus singleton so each test gets a fresh one
    from carrier.core import busmod
    busmod.reset_bus()
    return home
