"""Environment tools: detect python/node envs and install dependencies (gated).

Env-aware execution is the point: run code from specific conda envs or other
python envs, and support nodejs (ledger: ``carrier.tools``, ``carrier.exec``).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from ..core.permissions import Risk
from .base import Tool, ToolContext, ToolResult


def list_envs(args: dict, ctx: ToolContext) -> ToolResult:
    envs: dict = {"conda": [], "venv": [], "node": None}
    if shutil.which("conda"):
        try:
            out = subprocess.run(["conda", "env", "list"], capture_output=True,
                                 text=True, timeout=20).stdout
            for line in out.splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" not in line:
                    name = line.split("*")[0].strip()
                    if name:
                        envs["conda"].append(name)
        except Exception:
            pass
    for marker in ("venv", ".venv", "env"):
        p = Path(ctx.project.workspace) / marker
        if (p / "bin" / "activate").exists():
            envs["venv"].append(str(p))
    if shutil.which("node"):
        try:
            envs["node"] = subprocess.run(["node", "--version"], capture_output=True,
                                          text=True, timeout=10).stdout.strip()
        except Exception:
            envs["node"] = "present"
    return ToolResult.success(envs)


def install_deps(args: dict, ctx: ToolContext) -> ToolResult:
    """Install dependencies into the chosen env (gated as a write/net action)."""
    env = args.get("env")                      # conda name or venv path
    packages = args.get("packages", [])
    pkg_mgr = args.get("package_manager")      # pip | npm
    ws = ctx.project.workspace
    if pkg_mgr == "npm" or (not pkg_mgr and (Path(ws) / "package.json").exists()):
        cmd = ["npm", "install", *packages] if packages else ["npm", "install"]
        r = subprocess.run(cmd, cwd=ws, capture_output=True, text=True, timeout=600)
    else:
        base = ["pip", "install", *packages]
        if env:
            if os.path.exists(f"{env}/bin/pip"):
                base = [f"{env}/bin/pip", "install", *packages]
            else:
                base = ["conda", "run", "-n", env, "pip", "install", *packages]
        r = subprocess.run(base, cwd=ws, capture_output=True, text=True, timeout=600)
    return ToolResult.success({
        "ok": r.returncode == 0,
        "stdout": r.stdout[-10000:], "stderr": r.stderr[-10000:]})


def tools() -> list[Tool]:
    return [
        Tool("list_envs", "Detect available conda envs, venvs, and node in/for the project.",
             {"type": "object", "properties": {}}, list_envs, Risk.READ),
        Tool("install_deps", "Install dependencies (pip or npm) into the chosen env.",
             {"type": "object", "properties": {
                 "packages": {"type": "array", "items": {"type": "string"}},
                 "env": {"type": "string"},
                 "package_manager": {"type": "string", "enum": ["pip", "npm"]}},
              "required": ["packages"]},
             install_deps, Risk.NET),
    ]
