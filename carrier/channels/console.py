"""Console channel: interactive stdin/stdout (the primary v1 surface).

Renders permission prompts and questions with colour and helpful context so a
non-developer can answer them (number, yes/no, or free text). ``ask()`` blocks
on real stdin, which works in both interactive mode and the one-shot
``carrier chat <proj> "task"`` path.
"""

from __future__ import annotations

import asyncio
import os
import re

from .base import Channel


class _C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"


def _colorize(s: str) -> str:
    """Strip ANSI codes when stdout is not a tty (clean logs/tests)."""
    if not os.isatty(1):
        return re.sub(r"\033\[[0-9;]*m", "", s)
    return s


def _risk_color(risk: str) -> str:
    return {
        "exec": _C.YELLOW, "exec_local": _C.RED,
        "write": _C.CYAN, "delete": _C.RED,
        "net": _C.BLUE,
    }.get(risk, _C.MAGENTA)


def _render(question: dict) -> str:
    """Coloured, human-readable rendering of a permission/ask prompt (typed)."""
    lines = _header_lines(question)
    opts = question.get("options") or []
    if opts:
        for i, o in enumerate(opts, 1):
            mark = _C.GREEN if i == 1 else _C.DIM
            lines.append(f"{mark}   [{i}] {o}{_C.RESET}")
        lines.append(f"{_C.DIM}   (or just type yes / no){_C.RESET}")
    lines.append(f"{_C.CYAN}{'─' * 62}{_C.RESET}")
    return _colorize("\n".join(lines))


def _parse_answer(text: str, question: dict) -> str:
    """Map a raw answer (number, yes/no, or free text) to the chosen option.

    Matching is content-aware: "yes" picks the option that reads like a
    one-off allow, "no" the option that reads like a refusal — so it stays
    correct even when an "Always allow" option is present in between.
    """
    opts = question.get("options") or []
    t = text.strip()
    low = t.lower()
    if t.isdigit() and 1 <= int(t) <= len(opts):
        return opts[int(t) - 1]

    def _find(prefixes):
        for o in opts:
            if o.strip().lower().startswith(prefixes):
                return o
        return None

    if low in ("y", "yes"):
        return _find(("yes", "allow this", "allow ")) or (opts[0] if opts else "Yes")
    if low in ("n", "no"):
        return _find(("no", "refuse", "deny")) or (opts[-1] if opts else "No")
    if low in ("a", "always", "all"):
        return _find(("always", "all ")) or t
    return t


# ── arrow-key menu (small option sets, interactive tty only) ─────────────
_MENU_MAX_OPTIONS = 10   # larger lists stay typed (scrolling a raw menu is fiddly)
_UP = "\x1b[A"
_DOWN = "\x1b[B"


def _menu_available(question: dict) -> bool:
    """Arrow selection needs a real interactive terminal and a small list."""
    import sys
    if not (os.isatty(0) and os.isatty(1)):
        return False
    if len(question.get("options") or []) >= _MENU_MAX_OPTIONS:
        return False
    if sys.platform.startswith("win"):
        return False
    try:
        import termios  # noqa: F401  (unix only)
    except ImportError:
        return False
    return True


def _read_key(fd: int) -> str:
    """Read one keypress in cbreak mode; returns 'up','down','enter','q',
    'esc', or the literal character (e.g. a digit)."""
    import select
    ch = os.read(fd, 1)
    c = ch.decode("utf-8", "replace")
    if c == "\x1b":
        # possibly an arrow escape sequence (ESC [ A / ESC O A / bare ESC)
        r, _, _ = select.select([fd], [], [], 0.03)
        if not r:
            return "esc"
        c1 = os.read(fd, 1).decode("utf-8", "replace")
        if c1 in ("[", "O"):
            c2 = os.read(fd, 1).decode("utf-8", "replace")
            return {"A": "up", "B": "down", "C": "right", "D": "left"}.get(c2, "esc")
        return "esc"
    if c in ("\r", "\n"):
        return "enter"
    if c in ("\x03",):        # Ctrl-C
        raise KeyboardInterrupt
    return c


def _menu_select(question: dict) -> str:
    """Arrow-key selection: ↑/↓ to move, Enter to pick, 1-9 to jump,
    q/Esc to cancel (maps to the refusal option). Redraws the option block
    in place each keypress."""
    import sys
    import termios
    import tty

    opts = question.get("options") or []
    n = len(opts)
    out = sys.stdout
    # static header (printed once; the option block below is redrawn live)
    out.write(_colorize("\n".join(_header_lines(question)) + "\n"))
    out.write(_colorize(
        f"{_C.DIM}   ↑/↓ select · enter confirm · 1-{n} jump · q cancel{_C.RESET}\n"))
    out.flush()
    n_block = n + 1                      # option lines + final bar

    def draw(sel: int) -> None:
        for i, o in enumerate(opts):
            if i == sel:
                out.write(_colorize(f"{_C.GREEN}{_C.BOLD}   ▸ {o}{_C.RESET}\n"))
            else:
                out.write(_colorize(f"{_C.DIM}   {o}{_C.RESET}\n"))
        out.write(_colorize(f"{_C.CYAN}{'─' * 62}{_C.RESET}\n"))
        out.flush()

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    sel = 0
    try:
        tty.setcbreak(fd)
        draw(sel)
        while True:
            key = _read_key(fd)
            if key == "up":
                sel = (sel - 1) % n
            elif key == "down":
                sel = (sel + 1) % n
            elif key == "enter":
                return opts[sel]
            elif key.isdigit() and 1 <= int(key) <= n:
                return opts[int(key) - 1]
            elif key in ("q", "esc", "n"):
                for o in opts:
                    if o.strip().lower().startswith(("no", "refuse", "deny")):
                        return o
                return opts[-1]
            else:
                continue                  # ignore other keys (e.g. typed text)
            # wipe previous block, then redraw with the new selection
            out.write(f"\x1b[{n_block}A\x1b[J")
            out.flush()
            draw(sel)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def _header_lines(question: dict) -> list:
    """The non-option part of a prompt (shared by the menu and typed render)."""
    bar = f"{_C.CYAN}{'─' * 62}{_C.RESET}"
    lines = [bar, f"{_C.BOLD}{_C.MAGENTA}{question.get('header', 'question').upper()}{_C.RESET}"]
    if question.get("action"):
        lines.append(f"{_C.BOLD}{question['action']}{_C.RESET}")
    if question.get("description"):
        lines.append(f"{_C.DIM}{question['description']}{_C.RESET}")
    if question.get("detail"):
        d = question["detail"]
        if len(d) > 160:
            d = d[:160] + "…"
        lines.append(f"   {_C.YELLOW}{d}{_C.RESET}")
    if question.get("risk"):
        lines.append(f"{_risk_color(question['risk'])}   risk: {question['risk'].upper()}{_C.RESET}")
    lines.append("")
    return lines


class ConsoleChannel(Channel):
    name = "console"

    def __init__(self, prompt: str = "you> ") -> None:
        super().__init__()
        self.prompt = prompt
        self._running = False

    async def start(self) -> None:
        self._running = True
        asyncio.get_event_loop().create_task(self._read_loop())

    async def _read_loop(self) -> None:
        loop = asyncio.get_event_loop()
        while self._running:
            try:
                line = await loop.run_in_executor(None, input, self.prompt)
            except EOFError:
                break
            except (KeyboardInterrupt, asyncio.CancelledError):
                break
            line = line.strip()
            if line:
                await self.on_message(line)
        self._running = False

    async def send(self, text: str, meta: dict | None = None) -> None:
        print(_colorize(f"\n{_C.CYAN}[carrier]{_C.RESET} {text}"), flush=True)

    async def ask(self, question: dict, qid: str) -> str:
        """Present a coloured prompt and block until the user answers.

        For small option sets (< 10) on a real terminal it offers an
        arrow-key menu (↑/↓ + Enter); otherwise it falls back to typed input
        (number / yes-no / free text). Works in both interactive mode and the
        one-shot ``carrier chat`` path, so the user can always reply.
        """
        loop = asyncio.get_event_loop()
        if question.get("options") and _menu_available(question):
            try:
                return await loop.run_in_executor(None, _menu_select, question)
            except (KeyboardInterrupt, asyncio.CancelledError):
                raise
            except Exception:
                pass                          # any menu failure -> typed fallback

        # typed fallback
        print(_render(question), flush=True)
        while True:
            try:
                raw = await loop.run_in_executor(
                    None, input, f"{_C.CYAN}answer>{_C.RESET} ")
            except EOFError:
                return "No"
            except (KeyboardInterrupt, asyncio.CancelledError):
                raise
            raw = (raw or "").strip()
            if not raw:
                print(f"{_C.YELLOW}  (please enter an answer){_C.RESET}")
                continue
            return _parse_answer(raw, question)

    async def stop(self) -> None:
        self._running = False
        await super().stop()
