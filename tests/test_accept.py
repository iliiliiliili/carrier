"""Tests for the git-based accept flow (ledger: carrier.accept)."""

from __future__ import annotations

import pathlib

import pytest

from carrier.projects.accept import GitAccept


@pytest.fixture()
def proj(tmp_path: pathlib.Path, home: pathlib.Path) -> GitAccept:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("hello\n")
    accept = GitAccept(str(ws), "p-test")
    accept.init()
    return accept


def test_pending_tracks_changes(proj: GitAccept, tmp_path):
    (tmp_path / "ws" / "b.txt").write_text("new\n")
    pending = proj.pending()
    assert any(p.path == "b.txt" for p in pending)


def test_accept_commits(proj: GitAccept, tmp_path):
    (tmp_path / "ws" / "c.txt").write_text("data\n")
    sha = proj.accept("test change")
    assert sha
    assert all(p.path != "c.txt" for p in proj.pending())


def test_reject_restores(proj: GitAccept, tmp_path):
    (tmp_path / "ws" / "a.txt").write_text("changed\n")
    proj.reject()
    assert (tmp_path / "ws" / "a.txt").read_text() == "hello\n"


def test_deleted_file_quarantined_until_accept(proj: GitAccept, tmp_path):
    # modify + delete, then accept; the deleted file must be restorable
    (tmp_path / "ws" / "a.txt").write_text("v2\n")
    proj.accept("v2")
    (tmp_path / "ws" / "a.txt").unlink()
    proj.accept("delete a")
    assert proj.restore("a.txt")
    assert (tmp_path / "ws" / "a.txt").read_text() == "v2\n"


def test_undo_last_accept(proj: GitAccept, tmp_path):
    (tmp_path / "ws" / "a.txt").write_text("v2\n")
    proj.accept("v2")
    before = (tmp_path / "ws" / "a.txt").read_text()
    proj.undo_last_accept()
    assert (tmp_path / "ws" / "a.txt").read_text() == "hello\n"
    assert before == "v2\n"


def test_history_lists_commits(proj: GitAccept, tmp_path):
    (tmp_path / "ws" / "a.txt").write_text("v2\n")
    proj.accept("v2 commit")
    hist = proj.history()
    assert any(c.subject == "v2 commit" for c in hist)
