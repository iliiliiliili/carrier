"""External API catalog + per-project allowlists (ledger: ``carrier.apicatalog``).

The catalog is a shared vocabulary of external endpoints; each project
allowlists a subset (e.g. ``["git:github.com", "pypi", "custom:10.134.47.0/24"]``).
Enforcement is dual: the permission node checks net-class tools, and the
sandbox network policy enforces the same list at the machine layer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .config import carrier_home, load_yaml, save_yaml


@dataclass(frozen=True)
class ApiEntry:
    name: str            # "pypi", "git:github.com", "custom:10.134.47.0/24"
    description: str
    hosts: tuple[str, ...] = ()   # host patterns, "*" = wildcard suffix

    def matches(self, host: str) -> bool:
        for h in self.hosts:
            if h == "*":
                return True
            if h.startswith("*."):
                if host.endswith(h[1:]) or host == h[2:]:
                    return True
            elif host == h or host.endswith("." + h):
                return True
        return False


# v1 seed catalog (ledger: ``carrier.apicatalog.seed``)
DEFAULT_CATALOG: list[ApiEntry] = [
    ApiEntry("git:github.com", "GitHub git remote", ("github.com", "codeload.github.com")),
    ApiEntry("pypi", "Python package index", ("pypi.org", "files.pythonhosted.org")),
    ApiEntry("npm", "npm registry", ("registry.npmjs.org",)),
    ApiEntry("dockerhub", "Docker Hub", ("registry-1.docker.io", "auth.docker.io")),
    ApiEntry("ollama", "Ollama server (custom host at runtime)", ("*",)),
    ApiEntry("llama-server", "llama.cpp server (custom host at runtime)", ("*",)),
    ApiEntry("openai", "OpenAI API", ("api.openai.com",)),
    ApiEntry("huggingface", "Hugging Face hub", ("huggingface.co", "cdn-lfs.huggingface.co")),
    # web targets are added per-domain: web:<domain>
]


def catalog_path() -> Path:
    return carrier_home() / "catalog.yaml"


def load_catalog() -> dict[str, ApiEntry]:
    """Catalog entries by name (defaults merged with any user additions)."""
    entries = {e.name: e for e in DEFAULT_CATALOG}
    data = load_yaml(catalog_path(), {})
    for name, spec in data.get("extra", {}).items():
        entries[name] = ApiEntry(
            name=name, description=spec.get("description", ""),
            hosts=tuple(spec.get("hosts", [])),
        )
    return entries


def add_catalog_entry(name: str, description: str, hosts: list[str]) -> None:
    data = load_yaml(catalog_path(), {"extra": {}})
    data.setdefault("extra", {})[name] = {"description": description, "hosts": hosts}
    save_yaml(catalog_path(), data)


def host_allowed(host: str, allowlist: list[str], catalog: dict[str, ApiEntry]) -> bool:
    """True if ``host`` matches any allowlisted entry (incl. ``web:<domain>``)."""
    for entry_name in allowlist:
        if entry_name.startswith("web:"):
            domain = entry_name[4:]
            if host == domain or host.endswith("." + domain):
                return True
            continue
        entry = catalog.get(entry_name)
        if entry is not None and entry.matches(host):
            return True
    return False
