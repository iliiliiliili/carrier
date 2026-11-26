"""Small UI helpers shared by the CLI and channels.

Currently: markdown rendering. The model often emits markdown in its final
answer (headings, lists, code blocks, bold); rendering it with rich makes
the CLI output much more readable. When ``rich`` is unavailable, or stdout
is not a TTY (piped / redirected to a log), we fall back to the raw text so
logs stay clean and greppable.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time

_SPINNER_FRAMES = "\u280b\u2819\u2839\u2838\u283c\u2874\u2866\u2867\u2847\u284f"

# ANSI SGR codes (numeric, so they compose with bold)
_C_DIM, _C_CYAN, _C_GREEN, _C_RED, _C_YELLOW = 90, 36, 32, 31, 33


def _style(line: str, tty: bool, color: int | None = None,
           bold: bool = False) -> str:
    if not tty or (color is None and not bold):
        return line
    parts = (["1"] if bold else []) + ([str(color)] if color else [])
    return f"\033[{';'.join(parts)}m{line}\033[0m"


def _rich_available() -> bool:
    try:
        import rich.console  # noqa: F401
        import rich.markdown  # noqa: F401
        return True
    except ImportError:
        return False


def render_markdown(text: str, *, width: int | None = None) -> None:
    """Print ``text`` as rich markdown when possible, else plain.

    Conditions for rich rendering (all must hold):
      - ``rich`` is importable
      - stdout is a TTY (so piped output stays plain)

    Otherwise the raw text is printed unchanged. This is a convenience for
    interactive CLI output; for tests or for callers that need the ANSI
    string back, use :func:`markdown_to_ansi`.
    """
    if not text:
        return
    if not _rich_available() or not os.isatty(1):
        print(text)
        return
    out = markdown_to_ansi(text, width=width or 100)
    print(out)


def markdown_to_ansi(text: str, width: int = 100) -> str:
    """Render markdown to an ANSI string (or plain text if rich unavailable).

    Pure function: the Console writes to an in-memory buffer, never to
    stdout, so it can be asserted in tests.
    """
    if not text or not _rich_available():
        return text
    import io
    from rich.console import Console
    from rich.markdown import Markdown
    sink = io.StringIO()
    console = Console(file=sink, width=width, force_terminal=True,
                      legacy_windows=False)
    console.print(Markdown(text))
    return sink.getvalue().rstrip("\n")


class ProgressView:
    """Live progress feed for one agent run (VS Code terminal style).

    Consumes events from the agent graph (``on_progress`` callback):

    - ``thinking``            LLM call started -> spinner "thinking…"
    - ``done ms=``            LLM call finished -> "· thought 3.2s"
    - ``tool_start tool args`` tool dispatch ->
          ⚙ list_dir — List the contents of a directory
            {"path": "evidence/graph", "depth": 2}
        + spinner while it runs
    - ``tool_done tool ms ok`` the expanded block collapses to one line:
          ✓ list_dir  evidence/graph  12ms        (✗ + reason on failure)
    - ``interrupt``           permission prompt pending -> "⏸ awaiting…"

    TTY: animated braille spinner, colored output, expand→collapse via
    cursor-up/erase. Piped (not a TTY): plain one-line events, no colors,
    so logs stay clean and greppable.

    ``base``  workspace dir; absolute paths under it are shown relative.
    ``descriptions`` tool name -> short human description (one clause).
    """

    def __init__(self, tty: bool | None = None, base: str = "",
                 descriptions: dict[str, str] | None = None) -> None:
        self.tty = os.isatty(1) if tty is None else tty
        self.base = (base or "").rstrip("/")
        self.home = os.path.expanduser("~")
        self.descs = descriptions or {}
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._label = ""
        self._t0 = 0.0
        self._cur: dict | None = None   # expanded block awaiting collapse

    # -- public API (called from the graph, on the event loop thread) ------
    def __call__(self, kind: str, **kw) -> None:
        if kind == "thinking":
            self._start_spinner("thinking")
        elif kind == "done":
            self._stop_spinner()
            self._emit(f"· thought {kw.get('ms', 0) / 1000:.1f}s", _C_DIM)
        elif kind == "tool_start":
            self._stop_spinner()
            self._begin_tool(kw.get("tool", "tool"), kw.get("args") or {})
            self._start_spinner(f"running {kw.get('tool', 'tool')}")
        elif kind == "tool_done":
            self._stop_spinner()
            self._finish_tool(kw.get("tool", "tool"), bool(kw.get("ok", True)),
                              int(kw.get("ms", 0)), str(kw.get("error") or ""))
        elif kind == "interrupt":
            self._stop_spinner()
            self._emit("⏸ awaiting your approval…", _C_YELLOW)

    def finish(self) -> None:
        """Stop the spinner; drop any dangling expanded block."""
        self._stop_spinner()
        with self._lock:
            self._cur = None

    # -- humanisation -------------------------------------------------------
    def _human(self, v):
        """Show paths relative to the workspace (or ~) for readability."""
        if isinstance(v, str):
            s = v
            if self.base:
                if s == self.base:
                    return "."
                if s.startswith(self.base + "/"):
                    return s[len(self.base) + 1:] or "."
            if self.home and s != self.home and s.startswith(self.home + "/"):
                return "~" + s[len(self.home):]
            return s
        if isinstance(v, dict):
            return {k: self._human(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [self._human(x) for x in v]
        return v

    def _format_args(self, args: Any) -> list[str]:
        """Small args -> one line; big args -> pretty multi-line block."""
        if not args:
            return []
        args = self._human(args)
        try:
            compact = json.dumps(args, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return [str(args)]
        if len(compact) <= 64:
            return [compact]
        return json.dumps(args, indent=2, ensure_ascii=False,
                          default=str).splitlines()

    def _primary_arg(self, args: Any) -> str:
        """The one arg worth keeping in the collapsed summary line."""
        if isinstance(args, dict):
            for key in ("path", "file", "file_path", "pattern", "query",
                        "command", "url"):
                if args.get(key):
                    return self._human(str(args[key]))[:60]
            for v in args.values():
                if isinstance(v, str):
                    return self._human(v)[:60]
        return ""

    # -- tool block: expand -> collapse --------------------------------------
    def _begin_tool(self, tool: str, args: Any) -> None:
        desc = self.descs.get(tool, "")
        header = f"⚙ {tool}" + (f" — {desc}" if desc else "")
        arg_lines = self._format_args(args)
        self._emit(header, _C_CYAN, bold=True)
        for ln in arg_lines:
            self._emit("   " + ln, _C_DIM)
        with self._lock:
            self._cur = {"lines": 1 + len(arg_lines),
                         "primary": self._primary_arg(args)}

    def _finish_tool(self, tool: str, ok: bool, ms: int, error: str) -> None:
        with self._lock:
            cur, self._cur = self._cur, None
        summary = tool
        if cur and cur["primary"]:
            summary += f"  {cur['primary']}"
        summary += f"  {ms}ms"
        if error:
            e = " ".join(error.split())
            if len(e) > 60:
                e = e[:59] + "…"
            summary += f"  {e}"
        mark = "✓" if ok else "✗"
        line = _style(f"{mark} {summary}", self.tty,
                      _C_GREEN if ok else _C_RED, bold=True)
        if self.tty and cur:
            # Cursor sits on the erased spinner line, one below the block.
            # Write the summary onto the block's first line, then DELETE the
            # remaining lines (line-delete escape) so no blank lines remain.
            n = cur["lines"]
            with self._lock:
                out = f"\033[{n}A\033[2K{line}"
                for _ in range(n):
                    out += "\033[1B\033[P"
                sys.stdout.write(out)
                sys.stdout.flush()
        else:
            self._emit(line)

    # -- output / spinner ----------------------------------------------------
    def _emit(self, line: str, color: int | None = None,
              bold: bool = False) -> None:
        with self._lock:
            sys.stdout.write(_style(line, self.tty, color, bold) + "\n")
            sys.stdout.flush()

    def _start_spinner(self, label: str) -> None:
        if not self.tty:
            return
        with self._lock:
            self._label = label
            self._t0 = time.time()
            self._stop.clear()
            if self._thread is not None and self._thread.is_alive():
                return  # already animating; label updated in place
            self._thread = threading.Thread(target=self._spin, daemon=True)
            self._thread.start()

    def _stop_spinner(self) -> None:
        with self._lock:
            self._stop.set()
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.0)
        if self.tty:
            with self._lock:
                sys.stdout.write("\r\033[2K")
                sys.stdout.flush()

    def _spin(self) -> None:
        i = 0
        while not self._stop.wait(0.08):
            with self._lock:
                label = self._label
                t0 = self._t0
                out = ("\r\033[2K"
                       f"  {_SPINNER_FRAMES[i % len(_SPINNER_FRAMES)]} "
                       f"{_style(label + f' {time.time() - t0:.1f}s', True, _C_DIM)}")
                sys.stdout.write(out)
                sys.stdout.flush()
            i += 1
