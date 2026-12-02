"""Project creation flow (ledger: ``carrier.projects``).

``create_project`` runs the checklist: workspace dir, language/env, tool
preset, and whether to adopt the evidence MCP. When adopted, it scaffolds
``.mcp.json`` + ``.evidence/`` + an empty ``corpus/`` so design decisions in
that project can be recorded in a local evidence ledger.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.config import save_yaml
from .manager import ProjectConfig, all_projects, new_project_id, register


@dataclass
class CreateProjectSpec:
    name: str
    workspace: str
    language: str = "python"            # python | nodejs | web | hardware
    mode_default: str = "semi-auto"
    allowed_apis: list[str] = None     # type: ignore[assignment]
    model: str = ""
    device_id: str | None = None
    evidence_mcp: bool = False
    allow_sandbox_exec: bool = True
    device_constraints: dict[str, Any] = None  # type: ignore[assignment]
    declared_surface: dict[str, Any] = None  # type: ignore[assignment]
    remote: dict[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.allowed_apis is None:
            self.allowed_apis = ["pypi"] if self.language == "python" else ["npm"]
        if self.device_constraints is None:
            self.device_constraints = {}
        if self.declared_surface is None:
            self.declared_surface = {"devices": [], "mounts": [], "network": "allowlist"}


def scaffold_evidence_mcp(ws: Path) -> None:
    """Create the evidence-MCP workspace pieces (mirrors this carrier repo)."""
    (ws / "corpus").mkdir(exist_ok=True)
    (ws / ".evidence").mkdir(exist_ok=True)
    mcp = {
        "$schema": "https://raw.githubusercontent.com/microsoft/vscode/main/extensions/mcp/types/mcpConfig.schema.json",
        "servers": {
            "evidence": {
                "type": "stdio",
                "command": "evidence-mcp",
                "args": ["--config", str(ws / ".evidence" / "config.yaml")],
            }
        },
    }
    (ws / ".mcp.json").write_text(json.dumps(mcp, indent=2) + "\n")
    save_yaml(ws / ".evidence" / "config.yaml", {
        "ledger": {"enabled": True},
        "corpus_dir": "./corpus",
        "data_dir": "./.evidence",
        "sufficiency": {"threshold": 70, "min_evidence_items": 3},
    })
    (ws / ".gitignore").write_text(".evidence/\ncorpus/\n")


class ProjectNameTaken(ValueError):
    """Raised when a project with this name is already registered."""


def create_project(spec: CreateProjectSpec) -> ProjectConfig:
    # Expand "~" first — Path.resolve() does NOT expand a literal tilde, so
    # "~/proj" would otherwise create a real (empty) dir named "~" in the cwd.
    ws = Path(spec.workspace).expanduser().resolve()
    ws.mkdir(parents=True, exist_ok=True)

    # Project *ids* are the unique lookup key (name-based, e.g. ``demo``,
    # ``demo-1``). Names may repeat — two projects can both be called "demo"
    # and are told apart by their id. ``get()`` by exact name returns the first
    # match; use the id to be unambiguous.
    cfg = ProjectConfig(
        id=new_project_id(spec.name),
        name=spec.name,
        workspace=str(ws),
        mode_default=spec.mode_default,
        declared_surface=spec.declared_surface,
        allowed_apis=spec.allowed_apis,
        model=spec.model,
        device_id=spec.device_id,
        device_constraints=spec.device_constraints,
        evidence_mcp=spec.evidence_mcp,
        allow_sandbox_exec=spec.allow_sandbox_exec,
        remote=dict(spec.remote or {}),
    )
    if spec.evidence_mcp:
        scaffold_evidence_mcp(ws)

    register(cfg)
    return cfg
