"""Device + project token registry (ledger: ``carrier.auth``).

Token-per-device (sidecars, channel bridges) and token-per-project (reporter
SDKs). Tokens are random hex, stored in ``~/.carrier/tokens.yaml``.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass

from .config import carrier_home, load_yaml, save_yaml


def _path():
    return carrier_home() / "tokens.yaml"


@dataclass
class TokenRecord:
    token: str
    kind: str            # "device" | "project"
    owner: str           # device_id or project_id
    label: str = ""
    created_at: float = 0.0


def _load() -> list[TokenRecord]:
    data = load_yaml(_path(), {"tokens": []})
    return [TokenRecord(**t) for t in data.get("tokens", [])]


def _save(records: list[TokenRecord]) -> None:
    save_yaml(_path(), {"tokens": [
        {"token": r.token, "kind": r.kind, "owner": r.owner,
         "label": r.label, "created_at": r.created_at}
        for r in records
    ]})


def issue_token(kind: str, owner: str, label: str = "") -> str:
    records = _load()
    rec = TokenRecord(token="ct_" + secrets.token_hex(16), kind=kind,
                      owner=owner, label=label, created_at=time.time())
    records.append(rec)
    _save(records)
    return rec.token


def verify_token(token: str) -> TokenRecord | None:
    for rec in _load():
        if secrets.compare_digest(rec.token, token):
            return rec
    return None


def revoke_token(token: str) -> bool:
    records = _load()
    kept = [r for r in records if r.token != token]
    if len(kept) == len(records):
        return False
    _save(kept)
    return True
