"""One-time migration of legacy uuid project ids to name-based ids."""

from __future__ import annotations

import pathlib

import yaml

from carrier.projects.manager import (
    all_projects,
    get,
    migrate_project_ids,
)


def _seed(home: pathlib.Path, projects: list[dict]) -> None:
    (home / "projects.yaml").write_text(
        yaml.safe_dump({"projects": projects}))


def test_migrate_renames_and_moves_state(home: pathlib.Path):
    _seed(home, [
        {"id": "p-demo-602d1e", "name": "demo", "workspace": "/tmp/demo"},
        {"id": "p-Carrier-8d15a6", "name": "Carrier", "workspace": "/tmp/c"},
    ])
    # state dirs keyed by the old ids
    (home / "state" / "p-demo-602d1e" / "chats").mkdir(parents=True)
    (home / "state" / "p-demo-602d1e" / "chats" / "c-1.json").write_text("{}")
    (home / "changes" / "p-Carrier-8d15a6").mkdir(parents=True)

    changed = migrate_project_ids()
    assert {c["old"]: c["new"] for c in changed} == {
        "p-demo-602d1e": "demo", "p-Carrier-8d15a6": "carrier"}

    # state dirs moved to the new ids
    assert (home / "state" / "demo" / "chats" / "c-1.json").exists()
    assert not (home / "state" / "p-demo-602d1e").exists()
    assert (home / "changes" / "carrier").exists()

    # resolvable by the new id (slug is lowercased)
    assert get("demo").id == "demo"
    assert get("carrier").id == "carrier"


def test_migrate_is_idempotent(home: pathlib.Path):
    _seed(home, [
        {"id": "p-demo-602d1e", "name": "demo", "workspace": "/tmp/demo"},
    ])
    migrate_project_ids()
    # second run: nothing to do
    assert migrate_project_ids() == []
    assert get("demo").id == "demo"


def test_migrate_numbers_duplicate_names(home: pathlib.Path):
    _seed(home, [
        {"id": "p-demo-aaaaaa", "name": "demo", "workspace": "/tmp/a"},
        {"id": "p-demo-bbbbbb", "name": "demo", "workspace": "/tmp/b"},
    ])
    migrate_project_ids()
    ids = sorted(p.id for p in all_projects())
    assert ids == ["demo", "demo-1"]


def test_migrate_remaps_stale_whatsapp_config(home: pathlib.Path):
    """A whatsapp.project_id left pointing at a legacy id is remapped to the
    name-based id, so WhatsApp doesn't route to a ghost project."""
    _seed(home, [
        {"id": "p-Carrier-8d15a6", "name": "Carrier", "workspace": "/tmp/c"},
    ])
    (home / "config.yaml").write_text(
        yaml.safe_dump({"whatsapp": {"project_id": "p-Carrier-8d15a6"}}))
    migrate_project_ids()
    data = yaml.safe_load((home / "config.yaml").read_text())
    assert data["whatsapp"]["project_id"] == "carrier"


def test_migrate_remaps_sender_project_map(home: pathlib.Path):
    """Per-sender WhatsApp overrides pointing at a legacy id are remapped too."""
    _seed(home, [
        {"id": "p-Carrier-8d15a6", "name": "Carrier", "workspace": "/tmp/c"},
    ])
    (home / "whatsapp_sender_project.yaml").write_text(
        yaml.safe_dump({"senders": {"+4591811339": "p-Carrier-8d15a6"}}))
    migrate_project_ids()
    data = yaml.safe_load((home / "whatsapp_sender_project.yaml").read_text())
    assert data["senders"]["+4591811339"] == "carrier"


def test_migrate_merges_orphan_state_dir(home: pathlib.Path):
    """A state dir created under a legacy id AFTER the project was already
    renamed (e.g. a WhatsApp chat) is merged into the registered id — not
    stranded. This is the 'wapp chat unassigned' bug."""
    # Project already migrated (flagged), so the in-loop rename won't run.
    _seed(home, [
        {"id": "carrier", "name": "Carrier", "workspace": "/tmp/c",
         "migrated": True},
    ])
    # A chat created under the old id, and one already under the new id.
    (home / "state" / "carrier" / "chats").mkdir(parents=True)
    (home / "state" / "carrier" / "chats" / "c-existing.json").write_text("{}")
    (home / "state" / "p-Carrier-8d15a6" / "chats").mkdir(parents=True)
    (home / "state" / "p-Carrier-8d15a6" / "chats" / "c-wapp.json").write_text("{}")

    migrate_project_ids()

    # Both chats now live under the registered id; orphan dir is gone.
    assert (home / "state" / "carrier" / "chats" / "c-existing.json").exists()
    assert (home / "state" / "carrier" / "chats" / "c-wapp.json").exists()
    assert not (home / "state" / "p-Carrier-8d15a6").exists()


def test_migrate_orphan_merge_is_idempotent(home: pathlib.Path):
    _seed(home, [
        {"id": "carrier", "name": "Carrier", "workspace": "/tmp/c",
         "migrated": True},
    ])
    (home / "state" / "p-Carrier-8d15a6" / "chats").mkdir(parents=True)
    (home / "state" / "p-Carrier-8d15a6" / "chats" / "c-wapp.json").write_text("{}")
    migrate_project_ids()
    # Second run: nothing to do, no error.
    assert migrate_project_ids() == []
    assert (home / "state" / "carrier" / "chats" / "c-wapp.json").exists()
