"""UI helper tests: markdown rendering falls back to plain text off-TTY."""

from __future__ import annotations

import os

from carrier import ui


def test_markdown_to_ansi_renders():
    s = ui.markdown_to_ansi("# Title\n\n- a\n- b\n", width=60)
    # rich bolds the heading and uses the bullet glyph
    assert "Title" in s
    assert "a" in s and "b" in s
    # ANSI escapes present (force_terminal=True)
    assert "\033[" in s


def test_markdown_to_ansi_pure_no_stdout(monkeypatch, capsys):
    ui.markdown_to_ansi("**bold**\n", width=40)
    assert capsys.readouterr().out == ""


def test_render_markdown_plain_when_not_tty(monkeypatch, capsys):
    monkeypatch.setattr(os, "isatty", lambda fd: False)
    ui.render_markdown("**bold** text")
    out = capsys.readouterr().out
    assert "bold" in out and "**" in out          # raw markdown, no rich


def test_render_markdown_ansi_when_tty(monkeypatch, capsys):
    monkeypatch.setattr(os, "isatty", lambda fd: True)
    ui.render_markdown("**bold** text")
    out = capsys.readouterr().out
    assert "\033[" in out                          # rich ANSI output
