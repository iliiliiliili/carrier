"""Project creation: name-based ids (demo, demo-1, ...) and duplicate names."""

from __future__ import annotations

import pathlib

from carrier.projects.create import (
    CreateProjectSpec,
    create_project,
)
from carrier.projects.manager import all_projects, get, new_project_id


def test_create_project_name_based_id(home, tmp_path: pathlib.Path):
    cfg = create_project(CreateProjectSpec(
        name="myapp", workspace=str(tmp_path / "myapp")))
    assert cfg.id == "myapp"
    assert cfg.workspace == str((tmp_path / "myapp").resolve())


def test_duplicate_name_allowed_with_numbered_id(home, tmp_path: pathlib.Path):
    a = create_project(CreateProjectSpec(name="dup", workspace=str(tmp_path / "a")))
    b = create_project(CreateProjectSpec(name="dup", workspace=str(tmp_path / "b")))
    assert a.id == "dup"
    assert b.id == "dup-1"
    # both are reachable by their (unique) id
    assert get("dup").id == "dup"
    assert get("dup-1").id == "dup-1"
    # name lookup resolves to the first match
    assert get("dup").workspace == a.workspace


def test_new_project_id_numbers_on_collision(home, tmp_path: pathlib.Path):
    create_project(CreateProjectSpec(name="demo", workspace=str(tmp_path / "1")))
    create_project(CreateProjectSpec(name="demo", workspace=str(tmp_path / "2")))
    assert new_project_id("demo") == "demo-2"


def test_slug_normalizes_name(home, tmp_path: pathlib.Path):
    cfg = create_project(CreateProjectSpec(
        name="My Cool App!", workspace=str(tmp_path / "x")))
    assert cfg.id == "my-cool-app"
