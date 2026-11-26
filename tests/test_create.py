"""Project creation guards: name collisions are rejected clearly."""

from __future__ import annotations

import pathlib

from carrier.projects.create import (
    CreateProjectSpec,
    ProjectNameTaken,
    create_project,
)


def test_create_project_registers(home, tmp_path: pathlib.Path):
    cfg = create_project(CreateProjectSpec(
        name="myapp", workspace=str(tmp_path / "myapp")))
    assert cfg.id.startswith("p-myapp-")
    assert cfg.workspace == str((tmp_path / "myapp").resolve())


def test_duplicate_name_rejected(home, tmp_path: pathlib.Path):
    create_project(CreateProjectSpec(name="dup", workspace=str(tmp_path / "a")))
    try:
        create_project(CreateProjectSpec(name="dup", workspace=str(tmp_path / "b")))
    except ProjectNameTaken as e:
        assert "dup" in str(e)
    else:
        raise AssertionError("expected ProjectNameTaken")


def test_same_name_different_workspace_rejected(home, tmp_path: pathlib.Path):
    # name is the lookup key, so a second project with the same name must fail
    # even when the directory is different
    create_project(CreateProjectSpec(name="dup", workspace=str(tmp_path / "x")))
    try:
        create_project(CreateProjectSpec(name="dup", workspace=str(tmp_path / "y")))
    except ProjectNameTaken:
        pass
    else:
        raise AssertionError("expected ProjectNameTaken")
