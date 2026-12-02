# Evidence Ledger

_26 decision record(s), generated 2026-12-01T20:22:03Z._

**Status:** fresh: 26

## `carrier.agent.backend.LLMBackend`

- **Decision:** One LLMBackend facade with a common OpenAI-wire /chat interface, resolved per model+device against the device registry so the agent code never branches on the concrete server.
- **Status:** fresh
- **Rationale:** The three backends (ollama, llama-server, openai) all expose an OpenAI-compatible endpoint, so a single HTTP client covers them; per-model device routing lets different models live on different machines/devices.
- **Depends on:** `carrier.agent.graph.build_graph`, `carrier.agent.runner.AgentRunner`, `carrier.devices`
- **Evidence:** _none_
- **Alternatives:**
  - Separate client class per backend — Duplicated request/auth/streaming logic for endpoints that already share a wire format.
- **Code fingerprint:** `f3cd9966db8e8167b6476f6e21687ae6ffc6dfe3f47e3a6d0d8176b31fe4df1c`

## `carrier.agent.graph.LoopGuard`

- **Decision:** Degeneration guard with SAME-MODEL auto-avoid: when the model loops (repeated near-identical output detected on a rolling window), carrier re-prompts the SAME model at most once (_MAX_RETRIES=1) with a break-loop prompt describing the cycled text; no fallback/escalation to a different model ever. The loop_autoavoid event records {attempts, model, prompt} and is surfaced in the UI. On 3 consecutive degenerate runs the cycle resets with a firm give-up message. On auto-avoid success the run steers back with the same model.
- **Status:** fresh
- **Rationale:** User requirement: "Do not retry with a different model. Use the same model always. Prompt the model to try and get out of the loop when you auto avoid it and show what was the prompt on expand." Model escalation breaks KV-cache reuse and hides the actual degeneration; a one-shot explicit nudge to the same model preserves context, is cheaper, and the prompt is shown to the user for transparency.
- **Cited works (model-proposed):**
  - Reflexion: Language Agents with Verbal Reinforcement Learning — Shunyu Yao et al. [`10.48550/arXiv.2303.11366`]
  - ReAct: Synergizing Reasoning and Acting in Language Models — Shunyu Yao et al. [`10.48550/arXiv.2210.03629`]
- **Depends on:** `carrier.agent.backend.LLMBackend`, `carrier.agent.graph.build_graph`
- **Evidence:**
  - 10.21203/rs.3.rs-9096283/v1
  - ReAct: Synergizing Reasoning and Acting in Language Models
  - Reflexion: Language Agents with Verbal Reinforcement Learning
  - 10.65553/als.260113
  - 10.7554/elife.41925.014
  - Gemini: A Family of Highly Capable Multimodal Models
  - Gemini: A Family of Highly Capable Multimodal Models
  - Gemini: A Family of Highly Capable Multimodal Models
  - Gemini: A Family of Highly Capable Multimodal Models
- **Alternatives:**
  - Escalate to a fallback model on loop — User explicitly forbids; loses KV-cache continuity and masks the failure mode
  - Unbounded same-model retries — Can spin on a genuinely stuck prompt; capped at 1 retry + 3-strike give-up
  - Hard-stop immediately on first loop — Many loops are transient (streaming artifacts); one nudge recovers most of them at near-zero cost
- **Code fingerprint:** `9f0bed3245ca56e7ec44e59f889cd03c4a29c2df5107e58ba172ab7fe2d8d9b0`

## `carrier.agent.graph.build_graph`

- **Decision:** Carrier core is Python, with the agent loop built on LangGraph (checkpointer-backed state; interrupt() for confirmations; resume via Command(resume=answer)) and the REST/SSE layer on FastAPI + asyncio as a single long-running server process that owns all sessions, the signal bus, and the ledger.
- **Status:** fresh
- **Rationale:** User chose Python + LangGraph. LangGraph supplies durable pause/resume (interrupt/checkpoint) needed for channel-routed confirmations and steering at super-step boundaries; a single server process keeps session ownership unambiguous across channels.
- **Depends on:** `carrier.agent.runner.AgentRunner`
- **Evidence:** _none_
- **Alternatives:**
  - Raw asyncio agent loop (no LangGraph) — Durable interrupt/resume across restarts must be hand-rolled; no standard super-step boundary for steering
  - Node.js core to match the puppeteer/whatsapp stack — User explicitly chose Python + LangGraph; Node remains available via sidecar workers
  - Multi-process workers (one per channel) — Fragments session state; conflicts on shared project worktrees
- **Code fingerprint:** `cf6fa7add515a34efc4ff8932b4f66be1543adf9cc93d000104ad8ace229f3af`

## `carrier.agent.runner.AgentRunner`

- **Decision:** Carrier is a central orchestrator for the user's work projects, performing LLM tasks in three modes (autonomous, semi-autonomous, directed). Topology: a SINGLE logical agent serves MULTIPLE projects; sessions are per-project and independently resumable. Input surfaces: console, web UI, WhatsApp, project reporters (SDKs), and OS events.
- **Status:** fresh
- **Rationale:** User requirement 2026-11-22. Single-agent/multi-project topology makes per-project KV-cache switching meaningful (the stated goal of the cache feature). Channels are sources of Signals, not first-class actors.
- **Cited works (model-proposed):**
  - LangGraph (LangChain) — LangChain, Inc. [unresolved]
- **Evidence:** _none_
- **Alternatives:**
  - One agent instance per project — Duplicates context state and defeats cross-project KV cache reuse; heavier memory footprint
  - Per-channel isolated workers — Fragments session ownership; conflicting concurrent edits to the same project
- **Code fingerprint:** `b7de44e75cd9b51662c8bd5a9eeab3e95443d5c38c440a0f30ce6fe5db0d13fa`

## `carrier.channels.base.Channel`

- **Decision:** Channels are pluggable adapters (console, web UI, WhatsApp, project reporters, OS events) that translate to/from Signals. WhatsApp ships with two implementations behind the same Channel interface: Baileys (unofficial, Node-based QR login; groups, proactive, free; small BAN risk) first, and Meta Cloud API (official; business account required; no groups; first-contact restriction) added later without core changes.
- **Status:** fresh
- **Rationale:** User chose both behind the Channel interface. Baileys gives same-day personal use; Cloud API removes ToS risk. The interface makes them interchangeable.
- **Depends on:** `carrier.core.signals.Signal`
- **Evidence:** _none_
- **Alternatives:**
  - Cloud API only — Business verification friction, no group chats, first-contact restriction; slower to first use
  - Baileys hardcoded, no abstraction — Cannot migrate to Cloud API without touching core signal routing
- **Code fingerprint:** `2990531b20f85f23ecaa6d696a02ba6a27512bd4d47b3bf94f3c85447c61a71d`

## `carrier.core.apicatalog.host_allowed`

- **Decision:** External network access is governed by an API catalog maintained by carrier (git remotes, pypi, npm, dockerhub, LLM endpoints, whatsapp, and custom host:port/CIDR entries) from which each project picks an allowlist (e.g. allowed_apis: ["git:github.com", "pypi", "custom:10.134.47.0/24"]). The allowlist is enforced twice: in the permission node for net-class tools AND in the sandbox network policy, so out-of-allowlist traffic fails at the machine layer, not just the model layer.
- **Status:** fresh
- **Rationale:** User requirement: a list of external APIs where the user allows some per project. Dual enforcement means a misbehaving or misprompted tool cannot exfiltrate via the network even if the model layer is bypassed.
- **Depends on:** `carrier.core.permissions.Mode`, `carrier.exec.runner.ExecutionRunner`
- **Evidence:** _none_
- **Alternatives:**
  - Model-layer-only gating (tool refuses off-allowlist hosts) — LLM output is not a security boundary; direct shell curls in exec would bypass it
  - Global allowlist for all projects — Cannot express project-specific lab networks or private registries
- **Code fingerprint:** `884f8d4bcaee046074c66cd140a2d56be845fd9b4c115705004f285280e166d2`

## `carrier.core.apicatalog.load_catalog`

- **Decision:** The v1 API catalog seeds: git:<remote-host> (github.com, self-hosted Gitea via custom entry), pypi, npm, dockerhub, ollama, llama-server, openai, huggingface, and custom:<host:port|CIDR> for lab/hardware networks; puppeteer web targets are per-domain entries. Projects allowlist a subset; enforcement stays dual (permission node + sandbox network policy).
- **Status:** fresh
- **Rationale:** User approved (C: ok) the proposed seed catalog, which the per-project allowlists draw from.
- **Depends on:** `carrier.core.apicatalog.host_allowed`
- **Evidence:** _none_
- **Alternatives:**
  - Free-form per-project host lists, no catalog — No shared vocabulary; typos and drift across projects; harder to audit
- **Code fingerprint:** `643cb07fd397a58087966191fc68c632fa31e2536bea443455232055f50fe738`

## `carrier.core.permissions.Mode`

- **Decision:** Run modes (autonomous, semi-autonomous, directed) are implemented as a per-run permission set enforced by a permission node before every tool node. Risk classes: read (always allowed), write (auto inside the project dir in all modes; confirm outside), exec (directed: confirm each; semi: allowlisted auto; autonomous: auto within sandbox policy), net/external (always gated by the project API allowlist).
- **Status:** fresh
- **Rationale:** User requirement: three modes; writes allowed inside the project directory without confirmation. A single enforcement point (permission node) keeps policy in one place independent of which channel started the run.
- **Depends on:** `carrier.agent.graph.build_graph`, `carrier.tools.base.ToolGate`
- **Evidence:** _none_
- **Alternatives:**
  - Per-tool hardcoded permission checks — Policy scattered across tools; mode changes require touching every tool
  - Coarse all-or-nothing sandbox per mode — Cannot express 'writes free inside project, network gated by allowlist'
- **Code fingerprint:** `06bbce79a97ee19039f5f86de298e773cb66adc246b3ba45bb9fb1a53ff02270`

## `carrier.core.permissions.PermissionRegistry`

- **Decision:** A unified path-scope permission registry (carrier.permissions) governs file writes, deletes, and unsandboxed exec targets. Default: the project directory is fully writable/deletable without confirmation (delete inside project keeps files recoverable via the accept flow). Any target OUTSIDE the declared surface (a /tmp/<scope>, another directory, a device) requires a request_allow grant: the agent calls ask_user in request-allow mode describing the exact path/device and purpose; the user's yes registers a scoped permission (path or device, optionally time-bound) in the permission registry, and the registry entry records which run requested it. Users can also set stricter per-project or per-subtree overrides (e.g. forbid deletion of a data dir), and every allow/grant/override call is registered and auditable. The same model applies to local (unsandboxed) exec: within the declared surface it runs with a post-hoc notification; outside it, it is blocked until a request_allow grant exists.
- **Status:** fresh
- **Rationale:** User refined delete/exec policy: no confirmation inside the project folder or user-allowed folders; a tool must exist to ask-and-allow specific scopes (e.g. /tmp/<proj>); strictness can be set per project/subtree; tool calls must register it; unsandboxed exec follows the same idea; accept must keep deleted files until the user accepts.
- **Depends on:** `carrier.core.permissions.Mode`, `carrier.exec.runner.ExecutionRunner`, `carrier.projects.accept.GitAccept`, `carrier.tools.meta_tools.ask_user`
- **Evidence:** _none_
- **Alternatives:**
  - Per-operation hardcoded confirmations (each delete/exec outside project asks) — Re-asks for every operation in the same scope; user explicitly wants ask-once-then-allow with registered scopes
  - Binary per-project 'allow outside' flag — Cannot express scoped (/tmp/<proj>) or strictness overrides for sensitive subtrees
- **Code fingerprint:** `1ad8193cad19963f648072f396f9579b68c310c31c859753f751888d00223842`

## `carrier.core.runlog.append`

- **Decision:** Run progress events (tool_start/tool_done/thinking/assistant_text/loop_autoavoid/…) are mirrored to an append-only JSONL log at ~/.carrier/runs/<sid>.jsonl AS they happen (runner's run_events is a list subclass whose .append mirrors each event to disk), alongside a <sid>.meta.json recording {project_id, chat_id}. The log is best-effort (disk failure never breaks the run), size-capped (~1.5MB, truncating to the most recent half of lines), and deleted once the steps are safely written into the chat transcript. At startup, runs whose log is still present (in flight when the service died) have their steps reconstructed and persisted to the chat as a partial assistant turn ("recovered" note), then finalized. run_snapshot() falls back to the log when the in-memory buffer is gone.
- **Status:** fresh
- **Rationale:** User requirement: "make all steps persistent as long as they are available" — steps must survive a service restart mid-run and a page reload. Mirroring events to disk at append-time (WAL / event-sourcing style) is the only way the in-memory run state (wiped on process death) can be recovered; the meta file is what lets orphan recovery route steps back to the correct project+chat after the in-memory session map is gone.
- **Cited works (model-proposed):**
  - The Design of the Postgres Write-Ahead Log — Heikki Linnakangas [unresolved]
  - Event sourcing: patterns and principles for scalable, evolvable systems — Greg Young [unresolved]
- **Depends on:** `carrier.agent.graph.build_graph`, `carrier.core.state.StateStore`
- **Evidence:**
  - The Design of the Postgres Write-Ahead Log
  - 10.5270/esa-fg9m086
  - 10.5270/esa-nn9onk1
  - 10.5270/esa-zl819mv
  - Event sourcing: patterns and principles for scalable, evolvable systems
- **Alternatives:**
  - In-memory only, persist only on clean completion — A mid-run restart (common — carrier self-restarts on its own deploys) loses every in-flight step
  - SQLite per-run event table — Heavier than needed for append-mostly, read-once-recovery data; JSONL gives crash-tolerant appends with no schema migration
  - Keep logs indefinitely — Unbounded disk growth; steps are already in the chat transcript once finalized, so the log is purely a crash-recovery artifact
- **Code fingerprint:** `8124541c460fbd12606a4e3fa22b78f6afc3d23d97fa4a43d5ff846c795a7692`

## `carrier.core.scheduler.Scheduler`

- **Decision:** Run triggers come in three types, all producing task Signals: event (a reporter/project event passes triage), schedule (cron-like definitions evaluated by the core scheduler), and chain (a project run's completion emits a trigger for one or more other projects, with the completion summary as context). Triggers respect per-project mode defaults and the same permission gating as human-initiated runs.
- **Status:** fresh
- **Rationale:** User chose "all three" trigger types; "autonomous" mode needs non-human initiators, and chains are how multi-project work flows (e.g. build A's artifact, then test B against it).
- **Depends on:** `carrier.core.signals.Signal`, `carrier.core.state.StateStore`
- **Evidence:** _none_
- **Alternatives:**
  - Event triggers only — Cannot do periodic autonomous maintenance or dependency workflows the user asked for
  - External cron invoking the REST API — Bypasses triage/policy and duplicates scheduling state outside the ledger
- **Code fingerprint:** `30038ccb1b965bb599a58ba265fa22cf53160246b0c5c6e5875c1ca4629950b9`

## `carrier.core.signals.Signal`

- **Decision:** All inputs are Signals: {source, project_id, kind: task|steer|query|event|cancel, payload, blocking}. A steer is applied at the next super-step (tool-step) boundary of the running graph, never mid-tool-call. A project event is first triaged (act-now vs log) so unrelated events do not interrupt a running task. Queries are non-disruptive status reads.
- **Status:** fresh
- **Rationale:** User requirement: every input is a reason to act or to stay idle; new inputs steer or wait based on input type. Boundaries align with LangGraph super-steps, so steering requires no custom interrupt plumbing.
- **Depends on:** `carrier.agent.runner.AgentRunner`
- **Evidence:** _none_
- **Alternatives:**
  - Immediate preemption on new input — Can corrupt in-flight tool calls (half-written files, mid-command state); no clean resume point
  - Queue-only (FIFO), no steering — User must wait for full completion; contradicts the steer requirement
- **Code fingerprint:** `7282260bb113d54da026aabd66a5ac8820185567948e710d6ba19c32d420944c`

## `carrier.core.state.StateStore`

- **Decision:** Durable state uses a SQLite LangGraph checkpointer per project at ~/.carrier/state/<project>/. It holds graph checkpoints (so interrupt()/ask_user survives carrier restarts), the session list, the signal log, and pending questions. Postgres is deferred until multi-user is needed.
- **Status:** fresh
- **Rationale:** User approved (A: ok) the SQLite checkpointer default: durable pause/resume is a hard requirement for channel-routed confirmations and session resume across restarts; SQLite keeps the single-server deployment dependency-free.
- **Depends on:** `carrier.agent.graph.build_graph`, `carrier.tools.meta_tools.ask_user`
- **Evidence:** _none_
- **Alternatives:**
  - Postgres checkpointer — Operational weight not justified for single-user multi-device today; langgraph-checkpoint-postgres remains a drop-in later
  - In-memory checkpoints only — Loses pending questions and in-flight runs on restart — breaks the confirm-and-wait UX
- **Code fingerprint:** `6cd1611d92473c98a81b71dd2757fa9010bcce65c1ed6f26f1f607b1d445063f`

## `carrier.core.tokens.issue_token`

- **Decision:** Authentication for the carrier REST API is token-based: one device token per registered device (carrier-device sidecars, channels) and one project token per project (reporter SDKs via .carrier.json). No mTLS, no per-user accounts in v1.
- **Status:** fresh
- **Rationale:** User chose option 1 (token-per-device + token-per-project): simplest scheme that still separates the two client classes (devices vs project reporters) and revocable per unit.
- **Depends on:** `carrier.agent.graph.build_graph`, `sdk.python.carrier_report.Carrier`, `sidecar.carrier_device.KvStore`
- **Evidence:** _none_
- **Alternatives:**
  - mTLS between core and devices — Certificate lifecycle overhead for a trusted-LAN/VPN personal deployment
  - Shared single API token — Cannot revoke or attribute a single bad project/device; no per-project scoping
- **Code fingerprint:** `3ffd14cbfed1975e2d9cd4b096c45f8541dfa3fd4ffb73c6ca1f6ed97b622262`

## `carrier.exec.runner.ExecutionRunner`

- **Decision:** ExecutionRunner runs commands inside a per-project declared sandbox (docker with declared mounts/network) for isolation, with a local fallback; EXEC_LOCAL actions within a declared surface are allowed but MUST emit a post-hoc user notification; conda/venv/node envs are resolved at invocation.
- **Status:** fresh
- **Rationale:** Isolating arbitrary agent-spawned processes in a sandbox bounds blast radius; a mandatory local-action notification preserves the 'agent must never lie or act silently' guarantee when the local path is used.
- **Depends on:** `carrier.agent.backend.LLMBackend`, `carrier.tools.base.ToolGate`
- **Evidence:** _none_
- **Alternatives:**
  - Always run locally — Unbounded blast radius — a bad agent command could damage the host.
  - No local notification — Violates the hard requirement that local actions are always reported to the user.
- **Code fingerprint:** `b6c43ef1cb6b5a88afe49f506567c5513c4e84d8d79700f415965be97c217635`

## `carrier.projects.accept.GitAccept`

- **Decision:** Change acceptance is git-based with recovery: carrier git-inits each project dir on create_project (or imports an existing repo). Agent writes land in the worktree; pending_changes = git diff HEAD (including staged deletions, which remain in the worktree index and are restorable); accept = git add -A && git commit; reject = git restore/checkout to HEAD; undo_last_accept = git reset --hard HEAD~1; deleted files are KEPT (via git's index/tree and a carrier-side quarantine copy) and restorable until the user accepts or explicitly purges. Agent git tools: branch/commit auto per mode; push policy defaults to branch-push auto + main/master push and PR always confirm, with a user-requested override that allows all (registered via the permission registry).
- **Status:** fresh
- **Rationale:** User: accept keeps a copy of deleted files until acceptance (so nothing is irreversibly lost before a human approves); git push/PR default to option 1 (branch auto, main+PR confirm) but all-allowed if the user requests it.
- **Depends on:** `carrier.core.permissions.Mode`, `carrier.core.permissions.PermissionRegistry`, `carrier.tools.base.ToolGate`
- **Evidence:** _none_
- **Alternatives:**
  - Immediate hard delete of files the agent removes — Irreversible before human acceptance; user explicitly wants recoverability until accept
  - All pushes auto when remote is allowlisted — Main-branch and PR pushes are publication events; user chose confirm-by-default with explicit override
- **Code fingerprint:** `b00f935c744034cfc558df3f7be2859678a6b7f3d37d24a9d0516482160cee7a`

## `carrier.projects.create.create_project`

- **Decision:** create_project runs a checklist (language/env, tool preset, evidence-MCP adoption; when adopted it scaffolds .mcp.json + .evidence/ + corpus/). Project *name* is the user-facing lookup key (get() resolves by id, name, or unique prefix), so create_project raises ProjectNameTaken when a name is already registered regardless of workspace; the CLI surfaces a clean red error with a hint to pick another name or delete the existing registration.
- **Status:** fresh
- **Rationale:** User requirement: when creating a project, opt-in per-project evidence MCP (not global). And when name != directory, the name must stay a stable, unambiguous key — a duplicate name would silently shadow the first registration in every name-based lookup (chat/accept/list); fail-fast at creation beats a confusing 'unknown project' later.
- **Depends on:** `carrier.tools.base.ToolGate`
- **Evidence:** _none_
- **Alternatives:**
  - Always adopt evidence MCP — Forces retrieval/ledger overhead on throwaway projects; user wants it per-project
  - Silent last-write-wins on name collision — Second registration silently shadows the first in get()-by-name; user thinks the new one is active
- **Code fingerprint:** `3a7fe7313cbae4540ab6283d472c648786e51413aa4655bf785fc8579c552e9d`

## `carrier.tools.base.ToolGate`

- **Decision:** All tools implement one Tool protocol in a registry; an explicit Risk (READ/WRITE/DELETE/EXEC/EXEC_LOCAL/NET/META) and a gate (decide() over mode+grants+allowlist) run BEFORE dispatch; the gate returns an interruptible Decision (ask the user), not an exception.
- **Status:** fresh
- **Rationale:** Centralising the policy in one gate with a declarative risk per tool makes modes/grants/allowlists enforceable uniformly and auditable; a blocking Decision (rather than a throw) lets the run pause and resume via LangGraph interrupt/Command.
- **Depends on:** `carrier.agent.backend.LLMBackend`, `carrier.agent.graph.build_graph`, `carrier.core.permissions.Mode`, `carrier.core.permissions.PermissionRegistry`
- **Evidence:** _none_
- **Alternatives:**
  - Let the LLM decide safety — Non-deterministic and un-auditable; the gate must be a hard, testable policy.
  - Exceptions for blocked tools — Breaks the cooperative interrupt/resume loop the runner relies on.
- **Code fingerprint:** `c62e24796b11a7350918e79e8ff26b50ca955acecffd631468e12ff81aaed7c9`

## `carrier.tools.meta_tools.ask_user`

- **Decision:** ask_user is a LangGraph interrupt(): the graph pauses at a checkpoint with payload {kind: single|multi|freeform, options, header, question}; the question is routed to the channel the run originated from (unless the user specifies another); each channel renders natively (CLI select, WhatsApp numbered options, Web UI buttons); the answer resumes the graph via Command(resume=answer). Same mechanism serves confirmations (yes/no) and multiple-choice questions, so all "may I?" prompts return to the originating conversation.
- **Status:** fresh
- **Rationale:** User confirmed: discussions/questions come back to the channel unless specified otherwise, with multiple-choice and vscode-like question tools. LangGraph interrupt() makes the pause durable across carrier restarts for free.
- **Depends on:** `carrier.agent.graph.build_graph`, `carrier.channels.base.Channel`
- **Evidence:** _none_
- **Alternatives:**
  - Blocking in-memory lock waiting for the answer — Lost on restart; deadlocks if the originating channel is offline
  - Always echo questions to all channels — Noisy; user explicitly wants the originating channel by default
- **Code fingerprint:** `57200146af6a41bd30a49f353d84144bdf17d362178a8eb884057b0fbbf604c3`

## `carrier.tools.web_tools.web_open`

- **Decision:** Web toolset (web_open/click/fill/screenshot/eval/wait) runs headless by default in v1, one Node puppeteer worker per session via internal RPC. Vision-backed screenshot consumption (feeding web_screenshot into a vision model) is a later extension: v1 records no vision-capable backend; when added, backends are marked vision-capable in the device registry. Non-allowlisted hosts remain gated by the API allowlist.
- **Status:** fresh
- **Rationale:** User chose headless-by-default for v1 and did not select any vision-capable backend, so screenshots are for the user/verification, not model vision, until a backend is marked vision-capable later.
- **Depends on:** `carrier.core.apicatalog.host_allowed`, `carrier.tools.base.ToolGate`
- **Evidence:** _none_
- **Alternatives:**
  - Headed browsers by default — Needs a display on the worker host; unnecessary for v1 automation; can be added per-session later
  - Vision-in-the-loop from v1 — No vision-capable backend selected; adds cost and latency to every web step
- **Code fingerprint:** `c0967aa45a9c511a36a121c3aa7589aae55e77bc91dcd7794a55a1a19109697c`

## `carrier.webapp.build_web_app`

- **Decision:** GET /api/projects/{id}/state?chat_id=X resolves the live run strictly for THAT chat: the session is looked up in the in-memory session map (project_id, chat_id) -> sid, and the response reflects only that chat's run. A chat with no live run returns null even if a sibling chat in the same project has an active run — it never borrows another chat's run. Fallback to the project's newest active run only occurs when chat_id is absent (legacy callers). The runner's chat_stream holds an endpoint semaphore (parallel=1) for the whole stream, so a second chat queues behind the first without cancelling it; /state scoping is what lets each chat's UI re-attach to its own in-flight run after a chat switch.
- **Status:** fresh
- **Rationale:** User report: "When I wrote to a second chat, the first chat stopped processing and all its toolcalls/intermediate steps disappeared." Diagnosed as a UI tracking bug (single-slot _active_session pointed at the newest chat) NOT a real stop — the backend gate is blocking and cannot be cancelled. Scoping /state to the chat makes each chat's live-run lookup unambiguous so the UI can restore the correct in-flight steps per chat.
- **Cited works (model-proposed):**
  - FastAPI documentation — request-scoped application state — Sebastian Ramirez et al. [unresolved]
- **Depends on:** `carrier.agent.graph.build_graph`, `carrier.core.state.StateStore`
- **Evidence:**
  - 10.1377/forefront.20141217.043451
  - 10.32614/cran.package.qualitranslate
  - 10.7554/elife.01326.003
  - FastAPI documentation — request-scoped application state
  - Gemini: A Family of Highly Capable Multimodal Models
  - Gemini: A Family of Highly Capable Multimodal Models
  - Gemini: A Family of Highly Capable Multimodal Models
  - Gemini: A Family of Highly Capable Multimodal Models
- **Code fingerprint:** `9e6e6ef66d8aa670d71d9bc6a00ee2c4db6cbbb359c6c34c2c08040741072cf5`

## `carrier/static/app.js`

- **Decision:** Loop events are rendered as an expandable block in the web UI: the cycled/repeated assistant text, the carrier-injected break-loop prompt (shown verbatim in a <pre class="loop-prompt"> so the user sees exactly what carrier sent to break the loop), and the resolution outcome (recovered vs degenerate give-up). Deduped against the degenerate assistant_text event so the message isn't shown twice. Activity entries for loop_autoavoid / loop_degenerate / loop_recover are also emitted.
- **Status:** fresh
- **Rationale:** User requirement: "...and show what was the prompt on expand" — transparency about the auto-avoid nudge. Showing the cycled text + the break-loop prompt + the resolution gives the user full evidence of WHY the run paused and HOW it recovered (or why it gave up), without a generic "done" message masking a degeneration.
- **Depends on:** `carrier.agent.graph.LoopGuard`
- **Evidence:**
  - 10.1201/9781482273168-25
  - 10.7554/elife.22195.032
  - 10.7554/elife.28069.002
  - Gemini: A Family of Highly Capable Multimodal Models
  - Gemini: A Family of Highly Capable Multimodal Models
  - Gemini: A Family of Highly Capable Multimodal Models
  - Gemini: A Family of Highly Capable Multimodal Models
- **Code fingerprint:** `1d546e35f6f9a8b669e64dfb9b7704f12abe50d2ebf91d24b51f8aa176ad7141`

## `corpus_ingest_long_context_pdf`

- **Decision:** Ingested the local PDF "You don't need long context" (arXiv 2611.05306v1, NVIDIA, 31 pp.) into the evidence index: 62 chunks, paper_id 2611.05306v1_2iBK__53b553bbe5f1. Store now 18 papers / 198 chunks.
- **Status:** fresh
- **Rationale:** The stock evidence.ingestion.ingest_item rebuilds BM25 over ONLY the new chunks, which would clobber the existing 136-chunk index. Built tools/ingest_pdf.py which upserts the paper+chunks then rebuilds BM25 over the FULL store (all_chunk_ids). Ran with the evidence-mcp venv (has pymupdf; carrier venv lacks it). FAISS dense index skipped (no embeddings server, 501) — BM25-only, consistent with prior state.
- **Evidence:**
  - (local evidence)
  - (local evidence)
  - (local evidence)

## `folder-level-permissions`

- **Decision:** request_allow accepts a `risks` list and a folder scope; one approval grants every requested risk on the whole folder; denials are prefix-aware (folder-consistent).
- **Status:** fresh
- **Rationale:** Lets a project analyze another project with a single folder-scoped request (read/write/exec) instead of per-file prompts.
- **Evidence:**
  - (local evidence)
  - (local evidence)
  - (local evidence)
  - (local evidence)

## `sdk.python.carrier_report.Carrier`

- **Decision:** carrier-report is a tiny client SDK shipped in Python and Node (first targets): carrier.report(event, level, context) is one REST call (POST /projects/{id}/events) that becomes a Signal on the bus; long-lived watchers/test runners instead open an SSE/streaming connection. Projects configure it via .carrier.json. It is the "something happened" reporting path for projects the carrier operates.
- **Status:** fresh
- **Rationale:** User requirement: an installable package (nodejs and python first) that reports to the carrier REST API so the carrier knows when something happened in a project.
- **Depends on:** `carrier.agent.graph.build_graph`, `carrier.core.signals.Signal`
- **Evidence:** _none_
- **Alternatives:**
  - Projects poll a /status endpoint — Push is the requirement; polling adds latency and load for no benefit
  - Shared filesystem inbox — Breaks the multi-device model; no ordering or ack semantics
- **Code fingerprint:** `61358ec407b176888aef5c71b58469bd27c842cab543ea83dfd833997eb003d6`

## `sidecar.carrier_device.KvStore`

- **Decision:** carrier-device is a sidecar package installed on the machine hosting the LLM server. It registers the device + its model endpoints with carrier core over REST, and on core's request performs KV-cache save/load for a (project, session): real KV via llama-server GET /save-cache-req and POST /load-cache-req, or a context-snapshot fallback when the backend has no KV API (e.g. ollama). It owns local disk LRU eviction under the storage cap; core holds the global policy and the per-project cache index.
- **Status:** fresh
- **Rationale:** User requirement: KV cache storage happens on the machine where the LLM server lives, via a supporting package that communicates with carrier. Co-locating the cache with the server makes llama-server's cache endpoints local calls; the LRU cap prevents unbounded disk growth.
- **Depends on:** `carrier.agent.backend.LLMBackend`, `carrier.agent.runner.AgentRunner`
- **Evidence:** _none_
- **Alternatives:**
  - Carrier core proxies save/load to llama-server — Core would need per-backend KV plumbing and the cache would live away from the server
  - Always context-snapshot (no real KV) — Re-tokenization cost on every switch — the feature exists to avoid re-reading context
- **Code fingerprint:** `15e9043e54a8ba2b710cd28c1e5ee7bfdf78207f86a9e87184d32991c4c6d32a`
