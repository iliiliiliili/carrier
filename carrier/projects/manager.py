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
    mode_default: str = "semi-auto"
    declared_surface: dict[str, Any] = field(default_factory=lambda: {
        "devices": [],                      # ["/dev/ttyACM0", ...]
        "mounts": [],                       # extra host paths mounted in sandbox
        "network": "allowlist",             # off | allowlist | host
    })
    allowed_apis: list[str] = field(default_factory=lambda: ["pypi"])
    model: str = ""                         # pinned model name (empty = carrier default)
    device_id: str | None = None            # preferred device
    # Device constraints: a device must satisfy these to serve this project's
    # model. See carrier.core.devices.device_matches_constraints for the keys.
    device_constraints: dict[str, Any] = field(default_factory=dict)
    sandbox_image: str = "python:3.12-slim"
    evidence_mcp: bool = False
    strict: dict[str, list[str]] = field(default_factory=dict)
    # Allow sandboxed exec (compute / web / web_scratch / build) without a per-
    # scope grant. ``device`` (hardware) and ``local-exec`` (unsandboxed host
    # run) are NOT covered by this flag — they always require an explicit grant.
    allow_sandbox_exec: bool = True
    # Self-development mode: when True, this project exposes the carrier
    # self-dev tool surface (service restart/status, live-run inspection,
    # chat inspection, etc.). Off by default — a normal project never sees
    # these tools. See carrier.tools.selfdev.
    self_dev: bool = False
    # Remote (SSH) endpoint. When enabled, the agent's file + command tools
    # operate on the remote host instead of the local workspace. See
    # carrier.core.remote. Stored as a dict (RemoteConfig.to_dict()) so it
    # round-trips through projects.yaml without importing the dataclass.
    remote: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    # Set once the one-time id migration (uuid ids -> name-based ids) has run
    # for this project. Lets the migration stay idempotent across restarts.
    migrated: bool = False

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

    @property
    def remote_config(self):
        """The project's RemoteConfig, or None if remote is not enabled."""
        from ..core.remote import RemoteConfig
        rc = RemoteConfig.from_dict(self.remote)
        return rc if rc.enabled and rc.host else None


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


def _slug(name: str) -> str:
    """Turn a project name into a filesystem/id-safe slug.

    Lowercases, replaces runs of non-alphanumerics with ``-``, and trims
    leading/trailing ``-``. e.g. ``"My Demo!"`` -> ``"my-demo"``.
    """
    import re
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s or "project"


def new_project_id(name: str) -> str:
    """Build a name-based project id.

    The id is the name slug (``demo``). If that id is already taken by another
    project, a numeric suffix is appended (``demo-1``, ``demo-2``, ...) so ids
    stay unique even when two projects share a name.
    """
    base = _slug(name)
    existing = {p.id for p in all_projects()}
    if base not in existing:
        return base
    n = 1
    while f"{base}-{n}" in existing:
        n += 1
    return f"{base}-{n}"


def _is_legacy_id(pid: str) -> bool:
    """True for the old uuid-format id: ``p-<slug>-<6 hex chars>``.

    e.g. ``p-demo-602d1e``. Name-based ids (``demo``, ``demo-1``) and any
    other id (test fixtures, hand-made) are NOT legacy and are left alone.
    """
    import re
    return bool(re.fullmatch(r"p-.+-[0-9a-f]{6}", pid))


def migrate_project_ids() -> list[dict[str, str]]:
    """One-time migration: rename legacy uuid project ids to name-based ids.

    Legacy ids look like ``p-<name>-<hex>`` (e.g. ``p-demo-602d1e``). This
    rewrites each to the name-based form (``demo``, ``demo-1``, ...) and moves
    the on-disk state dirs keyed by the old id (``state/``, ``changes/``,
    ``quarantine/``) to the new id.

    Only projects whose id matches the legacy uuid pattern are touched — so
    already name-based ids, test fixtures, and hand-made ids are left alone.
    Idempotent: each project is migrated once (flagged ``migrated`` in
    ``projects.yaml``), and each dir move is a no-op if the source is missing
    or the destination already exists. Returns a list of
    ``{"old": ..., "new": ...}`` for projects that were actually renamed.
    """
    from ..core.config import carrier_home

    projects = _load()
    changed: list[dict[str, str]] = []
    # Ids already taken (legacy or not) + ids assigned earlier in this pass,
    # so two same-named projects don't both claim ``demo``.
    taken = {p.id for p in projects}
    for p in projects:
        if p.migrated or not _is_legacy_id(p.id):
            continue
        old_id = p.id
        base = _slug(p.name)
        new_id = base if base not in taken else None
        if new_id is None:
            n = 1
            while f"{base}-{n}" in taken:
                n += 1
            new_id = f"{base}-{n}"
        taken.add(new_id)
        if new_id != old_id:
            _migrate_state_dirs(carrier_home(), old_id, new_id)
            p.id = new_id
            changed.append({"old": old_id, "new": new_id})
        p.migrated = True
    if changed:
        _save(projects)
    # Remap any config-file references that still point at a legacy id which
    # is no longer a registered project (e.g. whatsapp.project_id left behind
    # by an earlier migration). Runs every startup and is idempotent, so it
    # also catches projects that were already renamed in a prior run.
    _remap_config_stale_refs()
    # Merge any state/changes/quarantine dirs still keyed by a legacy id into
    # their registered name-based id (e.g. a WhatsApp chat created under
    # p-Carrier-8d15a6 after the project was already renamed to carrier).
    _merge_orphan_state_dirs()
    return changed


def _remap_config_stale_refs() -> None:
    """Fix config-file references to legacy project ids that no longer exist.

    The registry rename (``migrate_project_ids``) does not touch
    ``config.yaml`` / ``whatsapp_sender_project.yaml``. If those still name a
    legacy id (``p-<name>-<hex>``) that is no longer a registered project,
    WhatsApp would route to a ghost id and the chat would appear "unassigned".

    For each such stale id we derive the name-based id it should have become
    (``p-Carrier-8d15a6`` -> ``carrier``) and, if that id IS a registered
    project, rewrite the reference to it. Idempotent and best-effort: a
    missing file, or a stale id whose target is not registered (ambiguous),
    is left alone.
    """
    from ..core.config import carrier_home, load_yaml, save_yaml

    home = carrier_home()
    registered = {p.id for p in _load()}

    def _target(legacy_id: str) -> str | None:
        """The registered name-based id a legacy id should map to, or None."""
        if legacy_id in registered:
            return None  # still valid, nothing to do
        if not _is_legacy_id(legacy_id):
            return None  # not a legacy id; don't guess
        # Legacy id is ``p-<slug>-<6hex>``; the slug itself may contain
        # dashes (``p-evidence-mcp-375575``), so strip only the trailing
        # ``-<6hex>`` to recover the slug.
        import re
        slug = re.sub(r"^[pP]-", "", legacy_id)
        slug = re.sub(r"-[0-9a-f]{6}$", "", slug)
        base = _slug(slug)
        # Only remap when the exact base is registered (unambiguous). A
        # numbered target we can't be sure of is left for the user.
        return base if base in registered else None

    # config.yaml -> whatsapp.project_id
    cfg_path = home / "config.yaml"
    if cfg_path.exists():
        data = load_yaml(cfg_path, {})
        wa = data.get("whatsapp")
        if isinstance(wa, dict):
            t = _target(str(wa.get("project_id") or ""))
            if t:
                wa["project_id"] = t
                save_yaml(cfg_path, data)

    # whatsapp_sender_project.yaml -> senders (JID -> project_id)
    sp_path = home / "whatsapp_sender_project.yaml"
    if sp_path.exists():
        data = load_yaml(sp_path, {"senders": {}})
        senders = data.get("senders")
        if isinstance(senders, dict):
            touched = False
            for k, v in list(senders.items()):
                t = _target(str(v or ""))
                if t:
                    senders[k] = t
                    touched = True
            if touched:
                save_yaml(sp_path, data)


def _migrate_state_dirs(home: Path, old_id: str, new_id: str) -> None:
    """Move per-project state dirs from ``old_id`` to ``new_id`` (best-effort).

    If the destination already exists (e.g. the project was renamed in a prior
    run but a state dir was created under the old id afterwards), MERGE the
    contents instead of skipping — otherwise files created under the old id
    (like a WhatsApp chat) would be stranded and appear "unassigned".
    """
    for sub in ("state", "changes", "quarantine"):
        src = home / sub / old_id
        dst = home / sub / new_id
        if not src.exists():
            continue
        if not dst.exists():
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                src.rename(dst)
            except OSError:
                pass  # best-effort; a failed move leaves the old dir in place
        else:
            _merge_dir(src, dst)


def _merge_dir(src: Path, dst: Path) -> None:
    """Move every file/dir under ``src`` into ``dst`` (best-effort).

    Existing entries in ``dst`` win (not overwritten). When both sides are
    directories, recurses so files inside are still merged (e.g. two ``chats/``
    dirs). Removes ``src`` if it ends up empty.
    """
    for entry in src.iterdir():
        target = dst / entry.name
        if target.exists():
            if entry.is_dir() and target.is_dir():
                _merge_dir(entry, target)  # recurse: merge contents
            # else: destination wins; leave the source copy in place
            continue
        try:
            entry.rename(target)
        except OSError:
            pass
    # Clean up the now-empty source dir (and any empty subdirs).
    try:
        for sub in sorted(src.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            if sub.is_dir() and not any(sub.iterdir()):
                sub.rmdir()
        if not any(src.iterdir()):
            src.rmdir()
    except OSError:
        pass


def _merge_orphan_state_dirs() -> None:
    """Merge state dirs keyed by a legacy id into their registered name-based id.

    Catches the case where a project was already renamed (flagged
    ``migrated``) but a state dir was created under the old id afterwards —
    e.g. a WhatsApp chat routed to ``p-Carrier-8d15a6`` after the project
    became ``carrier``. Runs every startup; idempotent (a missing source or
    an ambiguous target is a no-op).
    """
    from ..core.config import carrier_home

    home = carrier_home()
    registered = {p.id for p in _load()}
    for sub in ("state", "changes", "quarantine"):
        base_dir = home / sub
        if not base_dir.exists():
            continue
        for entry in base_dir.iterdir():
            if not entry.is_dir() or not _is_legacy_id(entry.name):
                continue
            if entry.name in registered:
                continue  # still a valid registered id
            import re
            slug = re.sub(r"^[pP]-", "", entry.name)
            slug = re.sub(r"-[0-9a-f]{6}$", "", slug)
            target = _slug(slug)
            if target not in registered:
                continue  # ambiguous / unknown; leave for the user
            dst = base_dir / target
            if not dst.exists():
                dst.mkdir(parents=True, exist_ok=True)
            _merge_dir(entry, dst)
