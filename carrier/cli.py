"""Carrier CLI (Typer).

Commands:
- ``carrier serve``           run the REST server + channels
- ``carrier chat <project>``  interactive console session
- ``carrier project new``     create a project
- ``carrier project list``
- ``carrier project accept|reject|undo|pending <project>``
- ``carrier device register`` register this host as an LLM/device host
- ``carrier token <device|project> <owner>``
- ``carrier doctor``          connectivity/health checks
"""

from __future__ import annotations

import asyncio
import json
import time

import typer

app = typer.Typer(help="carrier — LLM orchestrator for your work projects")
project_app = typer.Typer(help="project management")
device_app = typer.Typer(help="device management")
whatsapp_app = typer.Typer(help="WhatsApp channel — status, login, send, configure")
setup_app = typer.Typer(help="carrier setup — bare runs the interactive wizard; "
                            "subcommands configure specific parts (e.g. 'web')")
app.add_typer(project_app, name="project")
app.add_typer(device_app, name="device")
app.add_typer(whatsapp_app, name="whatsapp")
app.add_typer(setup_app, name="setup")


@app.callback()
def _main() -> None:
    """carrier — LLM orchestrator for your work projects."""
    # One-time migration of legacy uuid project ids to name-based ids
    # (demo, demo-1, ...). Idempotent — a no-op once every project is flagged.
    try:
        from .projects.manager import migrate_project_ids
        migrate_project_ids()
    except Exception:
        pass  # best-effort; never block the CLI on a migration hiccup


def _load_state():
    from .api import CreateApp
    return CreateApp().state


# ── interactive helpers ─────────────────────────────────────────────────
def _probe_models(base: str) -> list[str]:
    """Return available model names from an Ollama / OpenAI-compat host."""
    import httpx
    base = base.rstrip("/")
    # OpenAI-compat endpoint: base already ends in /v1 -> GET base/models
    for url in (base + "/models", base.rstrip("/v1") + "/api/tags"):
        try:
            r = httpx.get(url, timeout=8.0)
            if r.status_code != 200:
                continue
            data = r.json()
            if "data" in data:                      # /v1/models
                return [m.get("id") for m in data.get("data", []) if m.get("id")]
            if "models" in data:                     # ollama /api/tags
                return [m.get("name") or m.get("model")
                        for m in data.get("models", []) if (m.get("name") or m.get("model"))]
        except httpx.HTTPError:
            continue
    return []


@setup_app.callback(invoke_without_command=True)
def setup(ctx: typer.Context, skip_project: bool = False):
    """Interactive first-run setup: LLM host, model, device, optional project.

    Run bare for the full wizard, or use a subcommand for a specific piece:

      carrier setup            # interactive first-run wizard (this callback)
      carrier setup web        # install/start the always-on web UI (systemd)
    """
    if ctx.invoked_subcommand is not None:
        return
    import os
    from .core import devices as device_mod
    from .core import tokens as token_mod
    from .agent.backend import LLMBackend, BackendError

    typer.secho("carrier — interactive setup", bold=True)
    typer.echo("Press <enter> to accept a suggested default in [brackets].\n")

    # ── 1. LLM host ──────────────────────────────────────────────────────
    default_host = os.environ.get("CARRIER_LLM_BASE_URL", "")
    host = typer.prompt("LLM host base URL", default=default_host or "").strip()
    if not host:
        host = typer.prompt("Ollama / llama-server / OpenAI base URL",
                            default="http://localhost:11434/v1").strip()
    if not host.startswith("http"):
        host = "http://" + host
    host = host.rstrip("/")
    if host.endswith("/v1"):
        probe_base = host          # /v1 host: GET host/models
    else:
        probe_base = host + "/v1"
    typer.echo(f"  probing {probe_base} ...")
    models = _probe_models(probe_base)
    if models:
        typer.secho(f"  found models: {', '.join(models)}", fg=typer.colors.GREEN)
    else:
        typer.secho("  no models detected (host unreachable or non-OpenAI-compat).",
                    fg=typer.colors.YELLOW)

    # ── 2. model ─────────────────────────────────────────────────────────
    default_model = models[0] if models else "qwen3.8:27b"
    model = typer.prompt("Model to use", default=default_model).strip()
    endpoint = host if host.endswith("/v1") else host + "/v1"

    # ── 3. device id ─────────────────────────────────────────────────────
    dev_id = typer.prompt("Device id", default="llm-host").strip()

    # ── 4. register + verify ─────────────────────────────────────────────
    endpoints = {model: endpoint}
    if models:
        for m in models:
            endpoints[m] = endpoint
    kv = typer.prompt("KV backend (none|llama-server|context-snapshot)", default="none").strip()
    dev = device_mod.Device(id=dev_id, label=endpoint, models=list(endpoints),
                            endpoints=endpoints, kv_backend=kv)
    device_mod.upsert_device(dev)
    token = token_mod.issue_token("device", dev_id, "device")
    typer.secho(f"  registered device '{dev_id}' -> {endpoint}", fg=typer.colors.GREEN)
    typer.echo(f"  device token: {token}")

    try:
        b = LLMBackend(base_url=endpoint, model=model)
        typer.echo(f"  health: {b.health()}")
        if typer.confirm("Send a 1-token test prompt to the model?", default=False):
            msg = b.chat([{"role": "user", "content": "Reply with exactly: CARRIER-OK"}])
            typer.echo(f"  model reply: {(msg.get('content') or '')[:120]}")
    except BackendError as e:
        typer.secho(f"  verification failed: {e}", fg=typer.colors.RED)

    # ── 5. optional project ──────────────────────────────────────────────
    if not skip_project and typer.confirm("\nCreate a project now?", default=True):
        name = typer.prompt("Project name", default="myapp").strip()
        # Default workspace is the CURRENT directory (you're usually already in
        # the project you want to operate). The name is independent — it may
        # differ from the directory name.
        pwd = os.path.abspath(os.getcwd())
        ws = typer.prompt("Workspace directory", default=pwd).strip()
        ws = os.path.abspath(os.path.expanduser(ws))
        typer.echo(f"  → project '{name}' → workspace {ws}")
        lang = typer.prompt("Language (python|nodejs|web|hardware)", default="python").strip()
        mode = typer.prompt("Default mode (directed|semi-auto|autonomous|proactive|auto-propose)",
                            default="semi-auto").strip()
        evidence = typer.confirm("Adopt the evidence MCP for this project?", default=True)
        apis = typer.prompt("Allowed APIs (comma-sep)",
                            default="pypi" if lang == "python" else "npm").strip()
        from .api import CreateApp
        from .projects.changes import ChangeTracker
        from .projects.create import CreateProjectSpec, ProjectNameTaken, create_project
        CreateApp()  # ensures state dirs exist
        try:
            cfg = create_project(CreateProjectSpec(
                name=name, workspace=ws, language=lang, mode_default=mode,
                evidence_mcp=evidence, allowed_apis=apis.split(","),
                model=model, device_id=dev_id))
        except ProjectNameTaken as e:
            typer.secho(str(e), fg=typer.colors.RED, err=True)
            raise typer.Exit(1)
        ChangeTracker.get(cfg.id)
        typer.secho(f"  created project {cfg.id} at {cfg.workspace}", fg=typer.colors.GREEN)
    else:
        typer.echo("\n(skipped project creation)")

    # ── 6. optional always-on web UI ─────────────────────────────────────
    if typer.confirm("\nSet up the always-on web UI (systemd user service)?",
                     default=True):
        w_host = typer.prompt("Web host", default="127.0.0.1").strip()
        w_port = int(typer.prompt("Web port", default="8321").strip())
        _do_web_install(w_host, w_port)
        typer.echo(f"  (open http://{w_host}:{w_port}, or re-run: carrier setup web)")
    else:
        typer.echo("\n(skipped web UI — you can add it later with "
                   f"{typer.style('carrier setup web', bold=True)})")

    typer.secho("\nSetup complete. Next:", bold=True)
    typer.echo(f"  carrier chat {typer.style('<project-id>', bold=True)} "
               f"\"your task\" --mode directed")
    typer.echo("  carrier doctor")


@setup_app.command("web")
def setup_web(host: str = typer.Option("127.0.0.1", "--host", help="bind host"),
              port: int = typer.Option(8321, "--port", help="bind port"),
              restart: bool = typer.Option(False, "--restart",
                                          help="restart the service instead of starting it if active"),
              uninstall: bool = typer.Option(False, "--uninstall",
                                             help="stop + disable + remove the service"),
              status: bool = typer.Option(False, "--status",
                                          help="show service status and exit")):
    """Install / start / manage the always-on web UI (systemd user service).

    Keeps the web interface running at all times (survives logout via linger,
    reconnects after reboot). Run again any time to reinstall or re-point it:

      carrier setup web                 # install + start on :8321
      carrier setup web --port 9000     # install + start on :9000
      carrier setup web --status        # show status
      carrier setup web --uninstall     # remove the service
    """
    from . import setup as setup_mod

    if status:
        active, detail = setup_mod.status()
        typer.secho(f"  carrier-web: {'ACTIVE' if active else 'inactive'} — {detail}",
                    fg=typer.colors.GREEN if active else typer.colors.RED)
        return
    if uninstall:
        setup_mod.uninstall()
        typer.secho("\n  carrier-web service removed.", fg=typer.colors.GREEN)
        return

    _do_web_install(host, port, restart=restart)


def _do_web_install(host: str, port: int, restart: bool = False) -> bool:
    """Install + start the always-on web service. Returns True if active."""
    from . import setup as setup_mod
    if setup_mod.port_in_use(host, port):
        typer.secho(
            f"  ! port {host}:{port} is already in use — another carrier web "
            f"(or server) is running there.",
            fg=typer.colors.YELLOW)
        typer.echo("    stop it first (e.g.  pkill -f 'carrier web'), then re-run.")
    p = setup_mod.install(host, port)
    typer.echo(f"  wrote unit → {p}")
    if restart:
        setup_mod.stop()
    setup_mod.start_now(host, port)
    active, _ = setup_mod.status()
    setup_mod.print_hints(host, port)
    if active:
        typer.secho("  ✓ carrier-web is running", fg=typer.colors.GREEN)
    else:
        typer.secho("  ! service started; check: journalctl --user -u carrier-web",
                    fg=typer.colors.YELLOW)
    return active


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8321):
    """Run the carrier REST server and channels."""
    import uvicorn
    from .api import CreateApp
    create = CreateApp()
    create.cfg.listen_host, create.cfg.listen_port = host, port
    uvicorn.run(create.build(), host=host, port=port, log_level="info")


@app.command()
def web(host: str = "127.0.0.1", port: int = 8321):
    """Run the carrier web UI (project picker, chats, live progress, DWW)."""
    import uvicorn
    from .webapp import create_web_app
    from .core.spinwatch import install as _install_spinwatch
    typer.secho(f"carrier web → http://{host}:{port}", fg=typer.colors.CYAN)
    # Install the CPU-spin watchdog + faulthandler SIGUSR1 hook so a future
    # starved event loop self-dumps its Python stack (no sudo / no py-spy).
    _install_spinwatch()
    uvicorn.run(create_web_app(), host=host, port=port, log_level="info")


def _chat_picker(store, proj) -> str | None:
    """Interactive arrow-style list of chats; returns the chosen id."""
    chats = store.list(proj.id)
    if not chats:
        return None
    typer.secho(f"chats for {proj.name}:  (pick one, or 'n' for new)",
                fg=typer.colors.BRIGHT_BLACK)
    for i, c in enumerate(chats[:10], 1):
        title = c.get("title") or "(untitled)"
        typer.echo(f"  {i:>2}. {c.get('n_turns', 0)} turns  "
                   f"{time.strftime('%m-%d %H:%M', time.localtime(c.get('updated_at', 0)))}  {title}")
    sel = typer.prompt("chat # or id", default="1").strip()
    if sel.lower() in ("n", "new"):
        return None
    if sel.isdigit() and 1 <= int(sel) <= min(len(chats), 10):
        return chats[int(sel) - 1]["id"]
    try:
        return store.resolve(proj.id, sel)
    except (KeyError, ValueError) as e:
        typer.secho(str(e), fg=typer.colors.RED)
        return chats[0]["id"]


@app.command()
def chat(project_id: str,
         text: str = typer.Argument("",
                                   help="Optional first prompt (omit to pick a chat / start fresh)"),
         mode: str = "semi-auto",
         resume: str = typer.Option("latest", "--resume", "-r",
                                   help="Chat to continue: id, unique prefix, 'latest' (default), or 'new'"),
         one_shot: bool = typer.Option(False, "--one-shot",
                                      help="Run the prompt, print the answer, exit (no REPL)")):
    """Chat with a project. Multiple chats per project; continue or start fresh.

    ``carrier chat <project> "question"``            one-shot answer (REPL after)
    ``carrier chat <project> "q" --one-shot``        answer and exit
    ``carrier chat <project> --resume latest "q"``   continue the most recent chat
    ``carrier chat <project> --resume c-abc "q"``    continue a specific chat
    ``carrier chat <project> --resume new "q"``      start a brand-new chat
    ``carrier chat <project>``                       pick from existing chats

    In-REPL: ``/chats`` list, ``/new`` fresh chat, ``/switch <id>`` change chat,
    ``/history [n]`` show this chat, ``/all`` show all chats,
    ``/title <text>``, ``/quit``, ``/help``. Ctrl-D also exits.
    """
    from .api import CreateApp
    from .channels.console import ConsoleChannel
    from .core.chats import ChatStore
    from .core.permissions import Mode
    from .projects.manager import get as get_project
    from .ui import ProgressView, render_markdown

    create = CreateApp()
    state = create.state
    runner = state.runner or _init_runner(state)
    # attach the puppeteer worker for DWW / web tools (deterministic port:
    # the worker survives CLI exit as an orphan, and the next CLI session
    # reconnects to the same port — supporting long-lived walks)
    from .api import _register_workers
    _register_workers(state.workers, state.cfg)
    runner.workers = state.workers
    ch = ConsoleChannel()
    state.channels.add(ch)
    store = ChatStore()

    async def _go():
        proj = get_project(project_id)
        try:
            chat_id = store.resolve(proj.id, resume)
        except (KeyError, ValueError) as e:
            typer.secho(str(e), fg=typer.colors.RED, err=True)
            raise typer.Exit(1)
        # decide if this is a "continuation" (show tail) vs brand new
        is_continuation = store.get(proj.id, chat_id).get("turns")
        if is_continuation:
            typer.secho(f"chat: {chat_id}  ({len(is_continuation)} messages)",
                        fg=typer.colors.BRIGHT_BLACK)
            typer.echo(store.tail(proj.id, chat_id, n=4))
            typer.echo()
        else:
            typer.secho(f"chat: {chat_id}  (new)", fg=typer.colors.BRIGHT_BLACK)

        descriptions: dict[str, str] = {}
        reg = getattr(runner, "registry", None)
        if reg is not None:
            try:
                for tname in reg.names():
                    d = (reg.get(tname).description or "").strip()
                    descriptions[tname] = d.split(".")[0][:60]
            except Exception:
                pass
        progress = ProgressView(base=proj.workspace, descriptions=descriptions)

        class _Done(Exception):
            pass

        async def _turn(prompt_text: str) -> None:
            nonlocal chat_id
            t0 = time.time()
            history = store.to_history(proj.id, chat_id)
            progress("thinking")
            sid = await runner.start_task(
                proj, prompt_text, Mode(mode), "console",
                history=history, on_progress=progress)
            rr = await runner.result(sid)
            progress.finish()
            typer.secho("\n" + "=" * 60, bold=True)
            render_markdown(rr.final or "(no output)")
            typer.echo("=" * 60)
            typer.echo(f"tools={rr.tool_calls}  interrupts={rr.interrupts}  "
                       f"{rr.duration:.1f}s  ({time.time() - t0:.1f}s total)")
            await _print_pending(runner, proj)
            store.add_pair(proj.id, chat_id, prompt_text, rr.final or "")
            if one_shot:
                raise _Done

        def _show_chats() -> None:
            for i, c in enumerate(store.list(proj.id), 1):
                mark = "*" if c["id"] == chat_id else " "
                typer.echo(f" {mark}{i:>2}. {c['id']}  {c['n_turns']} turns  "
                           f"{time.strftime('%m-%d %H:%M', time.localtime(c.get('updated_at', 0)))}  "
                           f"{c.get('title') or '(untitled)'}")

        if text:
            await _turn(text)
            if one_shot:
                return

        typer.echo("commands: /chats /new /switch <id> /history [n] /all "
                   "/title <t> /web /quit  (Ctrl-D to exit)\n")
        try:
            while True:
                typer.secho(f"you[{chat_id[-4:]}]> ",
                            fg=typer.colors.BRIGHT_CYAN, bold=True, nl=False)
                try:
                    prompt_text = typer.prompt("", hide_input=False)
                except (EOFError, KeyboardInterrupt):
                    typer.echo("\nbye")
                    return
                prompt_text = prompt_text.strip()
                if not prompt_text:
                    continue
                low = prompt_text.lower()
                if low in (".quit", ".exit", "/quit", "/q", "quit", "exit"):
                    typer.echo("bye")
                    return
                if low in (".help", "/help", "help"):
                    typer.echo("  /chats         list chats for this project")
                    typer.echo("  /new           start a fresh chat")
                    typer.echo("  /switch <id>   continue a different chat")
                    typer.echo("  /history [n]   show this chat (last n, default all)")
                    typer.echo("  /all           show all chats + tails")
                    typer.echo("  /title <text>  set this chat's title")
                    typer.echo("  /web [walk_id] show live DWW walk status")
                    typer.echo("  /web close     close the active walk")
                    typer.echo("  /web close-all close all walks")
                    typer.echo("  /quit          exit (or Ctrl-D)")
                    continue
                if low in (".chats", "/chats", "chats"):
                    _show_chats()
                    continue
                if low in (".new", "/new"):
                    chat_id = store.new(proj.id)
                    typer.secho(f"new chat: {chat_id}", fg=typer.colors.GREEN)
                    continue
                if low.startswith(("/switch", ".switch", "switch ")):
                    parts = prompt_text.split(" ", 1)
                    ref = parts[1] if len(parts) > 1 else ""
                    try:
                        chat_id = store.resolve(proj.id, ref or "latest")
                    except (KeyError, ValueError) as e:
                        typer.secho(str(e), fg=typer.colors.RED)
                        continue
                    typer.secho(f"switched: {chat_id}", fg=typer.colors.GREEN)
                    typer.echo(store.tail(proj.id, chat_id, n=4))
                    continue
                if low.startswith(("/history", ".history")) or low == "history":
                    parts = prompt_text.split()
                    n = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
                    chat = store.get(proj.id, chat_id)
                    turns = chat["turns"] if n <= 0 else chat["turns"][-n:]
                    for t in turns:
                        who = "you" if t["role"] == "user" else "carrier"
                        typer.secho(who, fg=typer.colors.BRIGHT_CYAN if who == "you"
                                    else typer.colors.GREEN, nl=False)
                        typer.echo(": " + t["content"])
                    continue
                if low in (".all", "/all"):
                    _show_chats()
                    for c in store.list(proj.id)[:5]:
                        typer.secho(f"── {c['id']}  {c.get('title','')}",
                                    fg=typer.cRIGHT_BLACK)
                        typer.echo(store.tail(proj.id, c["id"], n=3))
                    continue
                if low.startswith(("/title", ".title")):
                    parts = prompt_text.split(" ", 1)
                    if len(parts) > 1:
                        store.set_title(proj.id, chat_id, parts[1])
                        typer.secho(f"title: {parts[1]}", fg=typer.colors.GREEN)
                    continue
                if low in (".web", "/web", "web") or low.startswith(("/web ", ".web ")):
                    # remainder = anything after the "/web" token
                    first_tok = prompt_text.split()[0]
                    _web_status(state, prompt_text[len(first_tok):].strip())
                    continue
                await _turn(prompt_text)
        except _Done:
            typer.echo("bye")

    asyncio.run(_go())


def _init_runner(state):
    from .agent.runner import AgentRunner
    from .core.config import GlobalConfig
    runner = AgentRunner(state.cfg, state.channels, state.registry)
    state.runner = runner
    return runner


def _web_status(state, walk_id: str = "") -> None:
    """Show live DWW walk status (or close it) in the REPL."""
    import json as _json
    if state.workers is None:
        typer.secho("no worker attached", fg=typer.colors.RED)
        return
    if walk_id in ("close", "close-all", "all"):
        try:
            if walk_id == "all":
                out = state.workers.call("puppeteer", "dww_close_all", {})
            else:
                out = state.workers.call("puppeteer", "dww_exit", {"walk_id": walk_id})
            typer.secho(f"closed: {_json.dumps(out)}", fg=typer.colors.GREEN)
        except Exception as e:
            typer.secho(str(e), fg=typer.colors.RED)
        return
    try:
        out = state.workers.call("puppeteer", "dww_status", {"walk_id": walk_id or None})
    except Exception as e:
        # fall back to the session list if no walk is active
        try:
            sess = state.workers.call("puppeteer", "dww_sessions", {})
            typer.secho(f"no active walk (active: {sess.get('walks') or 'none'})",
                        fg=typer.colors.BRIGHT_BLACK)
        except Exception as e2:
            typer.secho(str(e2), fg=typer.colors.RED)
        return
    _render_walk(out)


def _render_walk(s: dict) -> None:
    import json as _json
    typer.secho(f"walk {s.get('walk_id')}   status={s.get('status')}",
                bold=True, fg=typer.colors.BRIGHT_CYAN)
    p = s.get("page") or {}
    typer.echo(f"  page   {p.get('title') or '?'}")
    typer.echo(f"          {p.get('url') or ''}")
    if s.get("waiting_for"):
        w = s.get("watch") or {}
        typer.secho(f"  waiting {s.get('waiting_for')}",
                    fg=typer.colors.YELLOW, bold=True)
        if w.get("elapsed_ms"):
            typer.echo(f"          {w.get('elapsed_ms') / 1000:.1f}s elapsed")
    for sc in (s.get("schedules") or []):
        typer.echo(f"  schedule {sc.get('kind')} {sc.get('action')} "
                   f"fired={sc.get('fired')} next={sc.get('next_in_ms', 0) / 1000:.1f}s")
    c = s.get("counts") or {}
    typer.echo(f"  logs   req={c.get('requests',0)} resp={c.get('responses',0)} "
               f"console={c.get('console',0)} nav={c.get('navigations',0)} "
               f"captures={c.get('captures',0)}")
    if s.get("idle_for_ms"):
        typer.echo(f"  idle   {s.get('idle_for_ms') / 1000:.1f}s since last activity")


async def _print_pending(runner, proj):
    from .projects.changes import ChangeTracker
    pending = ChangeTracker.get(proj.id).pending()
    if pending:
        typer.echo("\nPending changes (review, then `carrier project accept`)")
        for p in pending:
            typer.echo(f"  {p['op']}  {p['path']}")


# ── chat management (list / show / delete / title) ──────────────────────────

def _print_chat(c: dict, full: bool = False, tail: int = 0) -> None:
    typer.secho(f"{c['id']}   {time.strftime('%Y-%m-%d %H:%M', time.localtime(c.get('updated_at', 0)))}"
                f"   {len(c.get('turns', []))} turns", bold=True)
    if c.get("title"):
        typer.echo(f"  title: {c['title']}")
    turns = c.get("turns", [])
    if tail and not full:
        turns = turns[-tail:]
    for t in turns:
        who = "you    " if t["role"] == "user" else "carrier"
        typer.echo(f"  {who}  {t['content']}")


@app.command("chats")
def chats_cmd(project_id: str,
              chat: str = typer.Argument("", help="chat id / unique prefix to show (omit to list)"),
              tail: int = typer.Option(0, "--tail", "-t", help="show only the last N messages (with a chat arg)"),
              full: bool = typer.Option(False, "--full", "-f", help="show the complete history (default when a chat is given)"),
              delete: bool = typer.Option(False, "--delete", "-d", help="delete the chat (with a chat arg)"),
              title: str = typer.Option("", "--title", help="set the chat title (with a chat arg)")):
    """Manage a project's chats: list, read history, rename, delete.

    Examples:
      carrier chats <project>                     list all chats
      carrier chats <project> <chat>              full history of one chat
      carrier chats <project> <chat> -t 6         last 6 messages only
      carrier chats <project> <chat> --title "x"  rename
      carrier chats <project> <chat> --delete     delete
    """
    from .core.chats import ChatStore
    from .projects.manager import get as get_project
    proj = get_project(project_id)
    store = ChatStore()
    try:
        if not chat:
            allc = store.list(proj.id)
            if not allc:
                typer.echo(f"no chats yet for {proj.name}")
                return
            for i, c in enumerate(allc, 1):
                typer.echo(f"{i:>2}. {c['n_turns']} turns  "
                           f"{time.strftime('%m-%d %H:%M', time.localtime(c.get('updated_at', 0)))}  "
                           f"{c.get('title') or '(untitled)'}")
            return
        cid = store.resolve(proj.id, chat)
        c = store.get(proj.id, cid)
        if delete:
            store.delete(proj.id, cid)
            typer.echo(f"deleted {cid}")
            return
        if title:
            store.set_title(proj.id, cid, title)
            typer.echo(f"title set: {title}")
            return
        _print_chat(c, full=full, tail=tail)
    except (KeyError, ValueError) as e:
        typer.secho(str(e), fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


@project_app.command("new")
def project_new(name: str, workspace: str, language: str = "python",
                evidence: bool = False, apis: str = "pypi"):
    from .projects.changes import ChangeTracker
    from .projects.create import CreateProjectSpec, ProjectNameTaken, create_project
    try:
        cfg = create_project(CreateProjectSpec(
            name=name, workspace=workspace, language=language,
            evidence_mcp=evidence, allowed_apis=apis.split(",")))
    except ProjectNameTaken as e:
        typer.secho(str(e), fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    ChangeTracker.get(cfg.id)
    typer.echo(json.dumps(cfg.to_dict(), indent=2))


@project_app.command("list")
def project_list():
    from .projects.manager import all_projects
    for p in all_projects():
        typer.echo(f"{p.id}  {p.name}  {p.workspace}  (evidence={p.evidence_mcp})")


@project_app.command("pending")
def project_pending(project_id: str):
    from .projects.changes import ChangeTracker
    from .projects.manager import get as get_project
    get_project(project_id)
    for p in ChangeTracker.get(project_id).pending():
        typer.echo(f"{p['op']}  {p['path']}")


@project_app.command("accept")
def project_accept(project_id: str, message: str = "carrier: accept changes"):
    from .projects.changes import ChangeTracker
    from .projects.manager import get as get_project
    get_project(project_id)
    kid = ChangeTracker.get(project_id).keep(message)
    typer.echo(f"accepted {kid or ''}")


@project_app.command("reject")
def project_reject(project_id: str):
    from .projects.changes import ChangeTracker
    from .projects.manager import get as get_project
    get_project(project_id)
    n = ChangeTracker.get(project_id).reject()
    typer.echo(f"rejected ({n} file(s) restored)")


@project_app.command("undo")
def project_undo(project_id: str):
    from .projects.changes import ChangeTracker
    from .projects.manager import get as get_project
    get_project(project_id)
    kid = ChangeTracker.get(project_id).undo_last_keep()
    typer.echo(f"undone -> {kid or ''}")


@project_app.command("history")
def project_history(project_id: str, limit: int = 20):
    from .projects.changes import ChangeTracker
    from .projects.manager import get as get_project
    get_project(project_id)
    for c in ChangeTracker.get(project_id).history(limit):
        typer.echo(f"{c['id']}  {time.strftime('%Y-%m-%d %H:%M', time.localtime(c['timestamp']))}  {c['message']}")


@device_app.command("register")
def device_register(owner: str = "device-1", models: str = "",
                    endpoints: str = "", kv_backend: str = "none"):
    from .core import tokens as token_mod
    from .core import devices as device_mod
    eps = json.loads(endpoints) if endpoints else {}
    dev = device_mod.Device(id=owner, models=models.split(",") if models else [],
                            endpoints=eps, kv_backend=kv_backend)
    device_mod.upsert_device(dev)
    token = token_mod.issue_token("device", owner, "device")
    typer.echo(json.dumps({"device": owner, "token": token}, indent=2))


@app.command()
def token(kind: str, owner: str):
    from .core import tokens as token_mod
    typer.echo(token_mod.issue_token(kind, owner))


@app.command()
def doctor():
    from .core import devices as device_mod
    from .projects.manager import all_projects
    typer.echo(f"projects: {len(all_projects())}")
    for d in device_mod.all_devices():
        typer.echo(f"device {d.id}: status={d.status} models={d.models} kv={d.kv_backend}")


# ── WhatsApp channel ─────────────────────────────────────────────────────────
def _wa_supervisor():
    """A WorkerSupervisor with the whatsapp worker registered (CLI one-shot)."""
    import os
    from .workers.supervisor import WorkerSpec, WorkerSupervisor
    from .core.config import GlobalConfig
    cfg = GlobalConfig.load()
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    node = os.environ.get("NODE", "node")
    workers = WorkerSupervisor()
    workers.register(WorkerSpec(
        kind="whatsapp",
        command=[node, f"{base}/workers/whatsapp/worker.js"],
        lifecycle="long-lived",
        env={"CARRIER_CORE_URL": f"http://{cfg.listen_host}:{cfg.listen_port}"}))
    return workers, cfg


@whatsapp_app.command("status")
def wa_status():
    """Show whether the WhatsApp worker is logged in (and which number)."""
    import json as _json
    workers, _ = _wa_supervisor()
    try:
        out = workers.call("whatsapp", "status", {})
        typer.echo(_json.dumps(out, indent=2))
    except Exception as e:
        typer.secho(str(e), fg=typer.colors.RED)


@whatsapp_app.command("login")
def wa_login():
    """Start a QR login. Scan the printed QR with your (spare) phone."""
    workers, _ = _wa_supervisor()
    try:
        out = workers.call("whatsapp", "login", {})
        typer.secho(out.get("note", "login started"), fg=typer.colors.CYAN)
        if out.get("qr"):
            typer.echo("\nScan this QR with WhatsApp (Linked Devices):\n")
            typer.echo(out["qr"])
        typer.echo("\nWaiting for scan… (the worker keeps running; check `carrier whatsapp status`)")
    except Exception as e:
        typer.secho(str(e), fg=typer.colors.RED)


@whatsapp_app.command("send")
def wa_send(to: str, text: str):
    """Send a WhatsApp message to a number (e.g. +15551234567)."""
    workers, _ = _wa_supervisor()
    try:
        out = workers.call("whatsapp", "send", {"to": to, "text": text})
        typer.secho(f"sent to {to}", fg=typer.colors.GREEN)
    except Exception as e:
        typer.secho(str(e), fg=typer.colors.RED)


@whatsapp_app.command("logout")
def wa_logout():
    """Log out and wipe the stored WhatsApp session."""
    workers, _ = _wa_supervisor()
    try:
        workers.call("whatsapp", "logout", {})
        typer.secho("logged out; auth state cleared", fg=typer.colors.GREEN)
    except Exception as e:
        typer.secho(str(e), fg=typer.colors.RED)


@whatsapp_app.command("configure")
def wa_configure(
        enabled: bool = typer.Option(True, "--enabled/--disabled"),
        target: str = typer.Option("", "--target", "-t",
                                   help="your (spare) WhatsApp number, e.g. +15551234567"),
        project_id: str = typer.Option("", "--project", "-p",
                                       help="project id that inbound messages become tasks for"),
        password: str = typer.Option("", "--password",
                                     help="access password unknown senders must include to talk to carrier")):
    """Write the whatsapp block to ~/.carrier/config.yaml (preserves other keys)."""
    import yaml
    from .core.config import carrier_home
    home = carrier_home()
    path = home / "config.yaml"
    data = yaml.safe_load(path.read_text()) if path.exists() else {}
    data["whatsapp"] = {
        "enabled": enabled,
        "target": target,
        "project_id": project_id or None,
        "password": password or None,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    typer.secho(f"wrote {path}", fg=typer.colors.GREEN)
    typer.echo("  whatsapp:")
    typer.echo(f"    enabled: {enabled}")
    typer.echo(f"    target: {target or '(unset)'}")
    typer.echo(f"    project_id: {project_id or '(unset)'}")
    typer.echo(f"    password: {'(set)' if password else '(unset)'}")
    typer.echo("\nRestart the web app / `carrier serve` to apply, then `carrier whatsapp login`.")


if __name__ == "__main__":
    app()
