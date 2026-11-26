"""Project registry + per-project configuration (ledger: ``carrier``, ``carrier.exec``, ``carrier.permissions``).

Each project declares:
- its workspace dir (which carrier git-inits on creation)
- its run mode default
- its **declared surface**: devices, mounts, and network the project may
  touch — the boundary for sandboxed/local exec and file operations
- its API allowlist (drawn from the carrier catalog)
- its backend/model pin and device preference
- whether it adopted the evidence MCP (``.evidence/`` + ``.mcp.json``)
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.config import carrier_home, load_yaml, save_yaml


@dataclass
class ProjectConfig:
    id: str
    name: str
    workspace: str                          # absolute dir of the project
    mode_default: str = "directed"
    declared_surface: dict[str, Any] = field(default_factory=lambda: {
        "devices": [],                      # ["/dev/ttyACM0", ...]
        "mounts": [],                       # extra host paths mounted in sandbox
        "network": "allowlist",             # off | allowlist | host
    })
    allowed_apis: list[str] = field(default_factory=lambda: ["pypi"])
    model: str = ""                         # pinned model name (empty = carrier default)
    device_id: str | None = None            # preferred device
    sandbox_image: str = "python:3.12-slim"
    evidence_mcp: bool = False
    strict: dict[str, list[str]] = field(default_factory=dict)
    # Allow sandboxed exec (compute / web / web_scratch / build) without a per-
    # scope grant. ``device`` (hardware) and ``local-exec`` (unsandboxed host
    # run) are NOT covered by this flag — they always require an explicit grant.
    allow_sandbox_exec: bool = True
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ProjectConfig":
        return cls(**{k: d[k] for k in d if k in cls.__dataclass_fields__})

    @property
    def surface_paths(self) -> list[str]:
        """Filesystem targets the project may touch outside its workspace."""
        return list(self.declared_surface.get("devices", [])) + \
               list(self.declared_surface.get("mounts", []))


def _path():
    return carrier_home() / "projects.yaml"


def _load() -> list[ProjectConfig]:
    data = load_yaml(_path(), {"projects": []})
    return [ProjectConfig.from_dict(d) for d in data.get("projects", [])]


def _save(projects: list[ProjectConfig]) -> None:
    save_yaml(_path(), {"projects": [p.to_dict() for p in projects]})


def register(cfg: ProjectConfig) -> ProjectConfig:
    projects = _load()
    for i, p in enumerate(projects):
        if p.id == cfg.id:
            projects[i] = cfg
            break
    else:
        projects.append(cfg)
    _save(projects)
    return cfg


def get(project_id: str) -> ProjectConfig:
    """Resolve a project by id, name, or a unique id prefix.

    e.g. ``evidence-mcp`` (name), ``p-evidence-mcp-375575`` (full id), or
    ``p-evid`` (unique prefix) all resolve to the same project.
    """
    projects = _load()
    # exact id, then exact name
    for p in projects:
        if p.id == project_id:
            return p
    for p in projects:
        if p.name == project_id:
            return p
    # unique id prefix
    prefixed = [p for p in projects if p.id.startswith(project_id)]
    if len(prefixed) == 1:
        return prefixed[0]
    if len(prefixed) > 1:
        ids = ", ".join(p.id for p in prefixed)
        raise KeyError(f"ambiguous project prefix {project_id!r}: {ids}")
    # unique name prefix
    named = [p for p in projects if p.name.startswith(project_id)]
    if len(named) == 1:
        return named[0]
    raise KeyError(f"unknown project: {project_id}")


def all_projects() -> list[ProjectConfig]:
    return _load()


def new_project_id(name: str) -> str:
    return f"p-{name.replace(' ', '-')}-{uuid.uuid4().hex[:6]}"
