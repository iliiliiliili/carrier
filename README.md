# Carrier

A central orchestrator that performs **LLM tasks for multiple work projects** in three
modes — **autonomous**, **semi-autonomous**, and **directed**. It takes input from
many surfaces (console, web UI, WhatsApp, the projects it operates, or the OS),
drives a single logical agent across many projects, and gives you git-style
accept/reject control over every change.


## Repository layout

| Path | What it is |
|---|---|
| `carrier/core/` | signals, bus, durable SQLite state, permissions & modes, API catalog, tokens, devices, scheduler |
| `carrier/tools/` | the tool registry + tool families (fs, search, exec, git, env, meta, web) and the single permission gate |
| `carrier/exec/` | dual sandbox/local, env-aware execution runner (audited + notified) |
| `carrier/projects/` | project registry, git accept/reject/undo flow, creation flow |
| `carrier/agent/` | backend adapter, LangGraph agent graph, run runner (interrupt/question loop) |
| `carrier/channels/` | pluggable channels (console shipped; WhatsApp via worker) |
| `carrier/workers/` | uniform worker supervisor + JSON-RPC protocol |
| `carrier/api.py` | the FastAPI REST app |
| `carrier/cli.py` | the `carrier` command |
| `workers/puppeteer/` | Node headless-browser worker |
| `workers/whatsapp/` | Node Baileys WhatsApp worker |
| `sdk/python/` | `carrier-report` (Python) |
| `sdk/node/` | `carrier-report` (Node) |
| `sidecar/` | `carrier-device` — KV-cache + device sidecar for the LLM host |
| `tests/` | pytest suite (29 tests) |

## Install

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
# Node workers (optional, for web + WhatsApp):
(cd workers/puppeteer && npm install)
(cd workers/whatsapp && npm install)
```

## Quickstart

```bash
# create a project (optionally adopting the evidence MCP)
carrier project new myapp /path/to/myapp --evidence

# start a task
carrier chat p-myapp-xxxx "add a /health endpoint" --mode directed

# review, then accept / reject / undo (git-based)
carrier project pending p-myapp-xxxx
carrier project accept  p-myapp-xxxx --message "add /health"
carrier project reject  p-myapp-xxxx
carrier project undo    p-myapp-xxxx
carrier project history p-myapp-xxxx

# run the REST server + channels
carrier serve --port 8321

# health / diagnostics
carrier doctor
```

## Reporting from your projects

**Python** (`sdk/python`):

```python
from carrier_report import Carrier
carrier = Carrier.from_env()   # CARRIER_URL / CARRIER_PROJECT / CARRIER_TOKEN
carrier.report("build finished", level="info", context={"tests": 42})
```

**Node** (`sdk/node`):

```js
const { Carrier } = require("carrier-report");
const carrier = Carrier.fromEnv();
await carrier.report("build finished", { level: "info", context: { tests: 42 } });
```

Configure via env vars or a `.carrier.json` file:

```json
{ "url": "http://host:8321", "project": "p-myapp-abc", "token": "ct_..." }
```

## KV cache on the LLM host

`carrier-device` (in `sidecar/`) runs **on the machine hosting the LLM server**.
It registers the device with the core and serves KV save/load — real KV via
llama-server's `/save-cache-req` + `/load-cache-req`, or a context-snapshot
fallback otherwise — under a disk-LRU size cap:

```bash
pip install -e sidecar/
carrier-device serve --core-url http://core:8321 --llama-base-url http://llm:8080 \
                     --models qwen3.8:27b --cap-gib 8
```

## Configuration & security model

- All state lives under `~/.carrier` (override with `CARRIER_HOME`):
  `config.yaml`, `projects.yaml`, `tokens.yaml`, `grants.yaml`, `state/<project>/`.
- **Auth:** token-per-device and token-per-project (`carrier token device <id>`).
- **Permissions:** the single `decide()` gate (in `carrier/core/permissions.py`)
  checks every tool call. Writes are free inside the project dir; anything
  outside the declared surface needs a grant (`request_allow` — ask
  once, then allowed, registered and audited). Autonomous mode **blocks**
  ungranted external writes instead of confirming them. Network is always
  gated by the per-project API allowlist, enforced at both the model layer and
  the sandbox network layer.
- **Execution:** sandboxed by default (per-project Docker policy: devices,
  mounts, network); `local` for real hardware — always audited and always
  notified.

## Tests

```bash
pytest -q
```
