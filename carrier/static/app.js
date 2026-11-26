/* carrier web SPA — vanilla JS, no build step.
 * Talks to the REST API (carrier/webapp.py) and the SSE /events stream.
 */
(() => {
  "use strict";

  const $ = (sel) => document.querySelector(sel);

  const state = {
    projects: [],
    project: null,        // ProjectConfig dict
    chats: [],
    chat: null,           // current chat dict
    running: false,
    session: null,        // current session_id
    es: null,
    _openToolStep: null,  // the <details> step awaiting its tool_done
  };

  // ── tiny helpers ──────────────────────────────────────────────────────────
  async function api(path, opts = {}) {
    const res = await fetch("/api" + path, {
      method: opts.method || "GET",
      headers: { "Content-Type": "application/json" },
      body: opts.body ? JSON.stringify(opts.body) : undefined,
    });
    if (!res.ok) {
      let detail;
      try { detail = (await res.json()).detail; } catch { detail = res.statusText; }
      throw new Error(detail || res.status);
    }
    return res.json();
  }

  function toast(msg, ms = 3500) {
    const el = $("#toast");
    el.textContent = msg;
    el.hidden = false;
    clearTimeout(toast._t);
    toast._t = setTimeout(() => (el.hidden = true), ms);
  }

  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  // Safe, block-aware markdown renderer (headings, tables, ordered + unordered
  // lists, blockquotes, fenced + inline code, bold/italic, links).
  function renderMarkdown(md) {
    const esc = (s) => String(s).replace(/&/g, "&amp;")
      .replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    // inline formatting on already-escaped text
    const inline = (s) => s
      .replace(/`([^`]+)`/g, (m, c) => `<code>${c}</code>`)
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>")
      .replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g,
               '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');

    const lines = String(md).split(/\r?\n/);
    const out = [];
    let i = 0;
    let para = [];
    const flushPara = () => {
      if (para.length) { out.push(`<p>${para.map(inline).join("<br>")}</p>`); para = []; }
    };
    const cells = (row) => row.replace(/^\s*\|/, "").replace(/\|\s*$/, "")
      .split("|").map((c) => c.trim());

    while (i < lines.length) {
      const line = lines[i];
      if (/^\s*$/.test(line)) { flushPara(); i++; continue; }

      // fenced code block
      if (/^\s*```/.test(line)) {
        flushPara(); i++;
        const buf = [];
        while (i < lines.length && !/^\s*```/.test(lines[i])) { buf.push(esc(lines[i])); i++; }
        i++; // skip closing fence
        out.push(`<pre><code>${buf.join("\n")}</code></pre>`);
        continue;
      }
      // heading
      const h = /^(#{1,6})\s+(.*)$/.exec(line);
      if (h) { flushPara(); const lv = h[1].length; out.push(`<h${lv}>${inline(esc(h[2]))}</h${lv}>`); i++; continue; }
      // table: header row + a |---| separator on the next line
      if (line.includes("|") && i + 1 < lines.length &&
          /^\s*\|?[\s:|-]*-[\s:|-]*$/.test(lines[i + 1]) && lines[i + 1].includes("-")) {
        flushPara();
        const head = cells(line);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].includes("|")) { rows.push(cells(lines[i])); i++; }
        let t = `<table><thead><tr>${head.map((c) => `<th>${inline(esc(c))}</th>`).join("")}</tr></thead><tbody>`;
        t += rows.map((r) => `<tr>${r.map((c) => `<td>${inline(esc(c))}</td>`).join("")}</tr>`).join("");
        out.push(t + "</tbody></table>");
        continue;
      }
      // unordered list
      if (/^\s*[-*+]\s+/.test(line)) {
        flushPara();
        const items = [];
        while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) { items.push(lines[i].replace(/^\s*[-*+]\s+/, "")); i++; }
        out.push(`<ul>${items.map((it) => `<li>${inline(esc(it))}</li>`).join("")}</ul>`);
        continue;
      }
      // ordered list
      if (/^\s*\d+[.)]\s+/.test(line)) {
        flushPara();
        const items = [];
        while (i < lines.length && /^\s*\d+[.)]\s+/.test(lines[i])) { items.push(lines[i].replace(/^\s*\d+[.)]\s+/, "")); i++; }
        out.push(`<ol>${items.map((it) => `<li>${inline(esc(it))}</li>`).join("")}</ol>`);
        continue;
      }
      // blockquote
      if (/^>\s?/.test(line)) {
        flushPara();
        const q = [];
        while (i < lines.length && /^>\s?/.test(lines[i])) { q.push(lines[i].replace(/^>\s?/, "")); i++; }
        out.push(`<blockquote>${q.map(inline).join("<br>")}</blockquote>`);
        continue;
      }
      // plain paragraph text (accumulate until a blank line / other block)
      para.push(esc(line));
      i++;
    }
    flushPara();
    return out.join("\n");
  }

  function timeStr(ts) {
    if (!ts) return "";
    const d = new Date(ts * 1000);
    return d.toLocaleTimeString();
  }

  // ── URL state (shareable / reloadable address) ────────────────────────────
  // Encodes current project+chat as the location hash, e.g.
  //   http://127.0.0.1:8321/#project=p-foo-1234&chat=c-abcde
  // so that refreshing the page (or opening the URL in another tab)
  // restores exactly that conversation.
  function syncUrl(push = true) {
    const parts = [];
    if (state.project) parts.push("project=" + encodeURIComponent(state.project.id));
    if (state.chat)    parts.push("chat=" + encodeURIComponent(state.chat.id));
    const next = "#" + parts.join("&");
    if (location.hash !== next) {
      const fn = push ? history.pushState : history.replaceState;
      fn.call(history, null, "", next || location.pathname);
    }
  }

  function readUrl() {
    const hash = location.hash.replace(/^#/, "");
    if (!hash) return { project: null, chat: null };
    const out = { project: null, chat: null };
    hash.split("&").forEach((kv) => {
      const i = kv.indexOf("=");
      if (i < 0) return;
      const k = kv.slice(0, i), v = kv.slice(i + 1);
      if (k === "project") out.project = decodeURIComponent(v);
      else if (k === "chat") out.chat = decodeURIComponent(v);
    });
    return out;
  }

  // ── SSE ───────────────────────────────────────────────────────────────────
  function openSSE() {
    if (state.es) state.es.close();
    const es = new EventSource("/events");
    state.es = es;
    es.addEventListener("ready", () => setConn(true));
    es.addEventListener("ping", () => setConn(true));
    es.addEventListener("progress", (e) => onProgress(JSON.parse(e.data)));
    es.addEventListener("question", (e) => onQuestion(JSON.parse(e.data)));
    es.addEventListener("result",   (e) => onResult(JSON.parse(e.data)));
    es.addEventListener("message",  (e) => toast(JSON.parse(e.data).text || ""));
    es.onerror = () => setConn(false);
  }

  function setConn(ok) {
    const c = $("#conn");
    c.textContent = ok ? "live" : "offline";
    c.classList.toggle("on", !!ok);
  }

  // ── SSE event handlers ────────────────────────────────────────────────────
  function onProgress(ev) {
    // Only render live progress for the chat that is ON SCREEN. Events for a
    // run in a DIFFERENT chat must not bleed into the thread you're viewing —
    // otherwise switching between chats smears chat A's live output into chat
    // B (the "output gone unless I reload" bug). When you (re)select the active
    // chat, selectChat replays its progress buffer (same gate, so it's allowed).
    const cid = ev.chat_id;
    if (cid && state.chat && cid !== state.chat.id) return;
    showProgress();
    // tool calls build a collapsible chain (VSCode style); everything else is a
    // single line in the progress panel.
    if (ev.kind === "tool_start") {
      addToolStep(ev);
    } else if (ev.kind === "tool_done") {
      finishToolStep(ev);
    } else if (ev.kind === "thinking_delta") {
      // LIVE model reasoning: append to the live thinking block (created on
      // the first delta). This replaces the old static "thinking…" wait —
      // you can watch the model think as it thinks.
      const t = ev.text || "";
      if (!t.trim()) { addActivity("🤔", "thinking…", "interrupt"); return; }
      let block = document.querySelector("#thread .thinking-block[data-live='1']");
      if (block) {
        block.querySelector(".thinking-body").textContent += t;
      } else {
        block = addThinkingBlock(t, true);
      }
      const b = block.querySelector(".thinking-body");
      _maybeScroll(b);  // only auto-scroll if user is near the bottom
      addActivity("🤔", "thinking…", "interrupt");
      updateStepCounter();
      return; // no extra activity line per delta
    } else if (ev.kind === "text_delta") {
      // LIVE model prose: append to the live assistant message and re-render
      // markdown (throttled). The user sees formatted output as it streams.
      const t = ev.text || "";
      if (!t.trim()) { addActivity("✍", "writing…", "interrupt"); return; }
      let d = _liveTextEl();
      if (d) {
        d._raw += t;
        _scheduleLiveRender();
      } else {
        d = _addLiveTextMsg(t);
      }
      // smart-scroll the thread (only if user is near the bottom)
      const m = _liveTextMsg();
      if (m) _maybeScroll(m);
      addActivity("✍", "writing…", "interrupt");
      return;
    } else if (ev.kind === "assistant_text") {
      // Final prose from the model (or the end of a streamed turn).
      if (_liveTextMsg()) { _endLiveText(ev.text); }
      else { addMessage("assistant", ev.text || ""); }
      state._lastLiveText = ev.text;
    } else if (ev.kind === "paused") {
      setPausedUI(true);
    } else if (ev.kind === "resumed") {
      setPausedUI(false);
    } else if (ev.kind === "interrupt") {
      // A question is asked next (rendered when the 'question' event arrives).
    } else if (ev.kind === "thinking") {
      // The model's reasoning (Qwen3 `reasoning`). If we already built it up
      // LIVE (thinking_delta), just close the live block — don't duplicate.
      // Otherwise (non-streaming backend) render the full block now.
      const live = document.querySelector("#thread .thinking-block[data-live='1']");
      if (live) {
        delete live.dataset.live;
        const lbl = live.querySelector(".thinking-label");
        if (lbl) lbl.textContent = "thinking";
      } else if ((ev.text || "").trim()) {
        addThinkingBlock(ev.text);
      }
    } else if (ev.kind === "done") {
      // step-completed marker; the tool row already shows its duration.
    } else if (ev.kind === "steer") {
      addProgressLine("↳ steer: " + (ev.text || ""), "steer");
    } else if (ev.kind === "tokens") {
      // Live token usage for the run → footer counter.
      setTokens(ev.total);
      // token usage is bookkeeping, not a visible "step" — skip the
      // activity/step-counter lines for it.
      return;
    } else {
      addProgressLine(progressLabel(ev), ev.kind);
    }
    const [icon, text, cls] = activityEntry(ev);
    addActivity(icon, text, cls);
    updateStepCounter();
  }

  function progressLabel(ev) {
    switch (ev.kind) {
      case "thinking":  return "🤔 thinking…";
      case "done":      return `✓ step done${ev.ms != null ? ` (${Math.round(ev.ms)}ms)` : ""}`;
      case "steer":     return `↳ steer: ${ev.text || ""}`;
      case "interrupt": return "❓ waiting for your input";
      default:          return ev.kind || "step";
    }
  }

  function fmtDur(s) {
    if (s == null) return "";
    return s < 1 ? `${Math.round(s * 1000)}ms` : `${s.toFixed(1)}s`;
  }

  function showProgress() {
    const p = $("#progress");
    if (p) p.hidden = false;
  }

  // ── smart scroll: only auto-scroll if the user is already near the bottom ──
  // If the user has scrolled UP to read, we do NOT yank them back down.
  const _NEAR_BOTTOM = 100; // px tolerance
  function _isNearBottom(container) {
    return container.scrollTop + container.clientHeight >= container.scrollHeight - _NEAR_BOTTOM;
  }
  function _maybeScroll(container) {
    if (_isNearBottom(container)) container.scrollTop = container.scrollHeight;
  }

  function appendThread(node) {
    const t = $("#thread");
    if (!t) return node;
    const wasNear = _isNearBottom(t);
    t.appendChild(node);
    if (wasNear) t.scrollTop = t.scrollHeight;
    return node;
  }

  // A thin status line (thinking / steer / done / waiting) inside the chat body.
  function addProgressLine(label, kind) {
    appendThread(el("div", "thread-line " + (kind || ""), label));
  }

  // A visible, expandable "thinking" block (the model's reasoning). Collapsed
  // by default — click to reveal the text. It sits in the chat body alongside
  // the prose and never hides it.
  function addThinkingBlock(text, live = false) {
    const det = el("details", "thinking-block run-step");
    if (live) det.dataset.live = "1";
    const sum = el("summary", "thinking-sum");
    sum.appendChild(el("span", "thinking-icon", "✦"));
    sum.appendChild(el("span", "thinking-label", live ? "thinking…" : "thinking"));
    det.appendChild(sum);
    const body = el("div", "thinking-body");
    body.textContent = text;
    det.appendChild(body);
    appendThread(det);
    return det;
  }

  // A live assistant message that streaming text_delta events keep appending
  // to (data-live marker). Renders markdown LIVE (throttled) so the user sees
  // formatted output while it's still being generated.
  function _liveTextMsg() {
    const live = document.querySelector("#thread .msg.assistant[data-live='1'] .msg-body");
    return live ? live.closest(".msg") : null;
  }
  function _liveTextEl() {
    return document.querySelector("#thread .msg.assistant[data-live='1'] .lt-text");
  }
  function _addLiveTextMsg(text) {
    const wrap = el("div", "msg assistant");
    wrap.dataset.live = "1";
    wrap.appendChild(el("div", "msg-who", "carrier"));
    const body = el("div", "msg-body");
    const d = el("div", "lt-text");
    d.innerHTML = renderMarkdown(text);
    d._raw = text;  // store the raw (unrendered) text for incremental append
    body.appendChild(d);
    wrap.appendChild(body);
    appendThread(wrap);
    return d;
  }
  // Throttled markdown re-render (~80ms) so we don't rebuild the DOM on every
  // single token but the user still sees formatted output within ~100ms.
  let _ltRenderTimer = null;
  function _scheduleLiveRender() {
    if (_ltRenderTimer) return;
    _ltRenderTimer = setTimeout(() => {
      _ltRenderTimer = null;
      const d = _liveTextEl();
      if (!d || d._raw == null) return;
      d.innerHTML = renderMarkdown(d._raw);
    }, 80);
  }
  function _endLiveText(finalText) {
    // Cancel any pending throttle; do the final render now.
    if (_ltRenderTimer) { clearTimeout(_ltRenderTimer); _ltRenderTimer = null; }
    const live = _liveTextMsg();
    if (!live) return;
    delete live.dataset.live;
    const d = live.querySelector(".lt-text");
    if (d) {
      // Prefer the authoritative final text; fall back to accumulated deltas.
      const src = (finalText != null && finalText.trim()) ? finalText : (d._raw || d.textContent);
      d.innerHTML = renderMarkdown(src);
    }
  }

  function updateStepCounter() {
    const c = $("#progress-count");
    if (!c) return;
    const n = document.querySelectorAll("#thread .run-step").length;
    c.textContent = n > 0 ? `· ${n} step${n > 1 ? "s" : ""}` : "";
  }

  // ── human-readable tool detail (args / result) ────────────────────────────
  // Render a JS value readably: short scalars → inline chip, long/multiline
  // strings → code block, objects → key/value list, arrays → list.
  function _renderValue(container, v) {
    if (v === null || v === undefined) { container.appendChild(el("span", "tv-empty", "—")); return; }
    if (typeof v === "string") {
      if (v.includes("\n") || v.length > 72) container.appendChild(_codePre(v));
      else container.appendChild(el("code", "tv-inline", v));
      return;
    }
    if (typeof v === "number" || typeof v === "boolean") {
      container.appendChild(el("code", "tv-inline", String(v))); return;
    }
    if (Array.isArray(v)) {
      const ul = el("ul", "tv-list");
      v.forEach((item) => { const li = el("li"); _renderValue(li, item); ul.appendChild(li); });
      container.appendChild(ul); return;
    }
    if (typeof v === "object") {
      const dl = el("dl", "tv-kv");
      for (const [k, val] of Object.entries(v)) {
        dl.appendChild(el("dt", (k === "stdout" || k === "stderr") ? "tv-field" : null, k));
        const dd = el("dd"); _renderValue(dd, val); dl.appendChild(dd);
      }
      container.appendChild(dl); return;
    }
    container.appendChild(el("code", "tv-inline", String(v)));
  }
  function _codePre(text) { const p = el("pre", "tv-pre"); p.textContent = text; return p; }

  // Render a tool RESULT readably. Exec-style results ({exit_code, stdout,
  // stderr, …}) get a status line + labeled stdout/stderr blocks; anything
  // else falls back to the generic value renderer. Truncated/invalid JSON is
  // shown as a code block (graceful fallback).
  function renderToolResult(container, result) {
    let obj = result;
    if (typeof result === "string") {
      const t = result.trim();
      if (t.startsWith("{") || t.startsWith("[")) { try { obj = JSON.parse(t); } catch { /* keep as text */ } }
    }
    if (obj && typeof obj === "object" && !Array.isArray(obj) && "exit_code" in obj) {
      const ok = Number(obj.exit_code) === 0;
      const head = el("div", "tv-status " + (ok ? "ok" : "bad"),
        `exit ${obj.exit_code}${obj.timed_out ? " · timed out" : ""}` +
        (obj.profile ? " · " + obj.profile : "") +
        (obj.duration != null ? " · " + fmtDur(obj.duration) : ""));
      container.appendChild(head);
      // exec_code: show the executed source as a highlighted, expandable
      // block right under the status line (before the output).
      if (obj.code) {
        container.appendChild(_codeBlock(
          (obj.language || "python") + "  ·  " + (obj.execution || "sandbox"),
          String(obj.code), obj.language || "python"));
      }
      const rest = { ...obj };
      delete rest.exit_code; delete rest.timed_out; delete rest.code;
      const dl = el("dl", "tv-kv");
      for (const [k, val] of Object.entries(rest)) {
        dl.appendChild(el("dt", (k === "stdout" || k === "stderr") ? "tv-field" : null, k));
        const dd = el("dd"); _renderValue(dd, val); dl.appendChild(dd);
      }
      if (dl.children.length) container.appendChild(dl);
      return;
    }
    _renderValue(container, obj);
  }

  // ── lightweight Python/JS syntax highlighting (no external deps) ──────────
  const _PY_KEYWORDS = new Set(("def class return if elif else for while try except " +
    "finally raise import from as with lambda pass break continue global nonlocal " +
    "async await yield in not and or is None True False del assert match case").split(" "));
  const _JS_KEYWORDS = new Set(("const let var function return if else for while " +
    "try catch finally throw new class extends import from export default typeof " +
    "of in switch case break continue this super async await yield " +
    "true false null undefined").split(" "));

  function _escapeHtml(s) {
    return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  // Tokenizer: comments, strings (incl. triple-quoted), keywords, numbers,
  // decorators, and def/class names. Returns highlighted HTML.
  function _highlightCode(code, lang) {
    const keywords = lang === "js" ? _JS_KEYWORDS : _PY_KEYWORDS;
    const isPy = lang !== "js";
    const re = isPy
      ? /("""[\s\S]*?"""|'''[\s\S]*?'''|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')|(#[^\n]*|#[^\n]*$)|(@\w+)|\b(\d[\d_]*\.?\d*(?:e[+-]?\d+)?)\b|\b([A-Za-z_]\w*)\b/g
      : /(\/\*[\s\S]*?\*\/|\/\/[^\n]*)|("(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`)|(@\w+)|\b(\d[\d_]*\.?\d*(?:e[+-]?\d+)?)\b|\b([A-Za-z_$][\w$]*)\b/g;
    let out = "", last = 0, m;
    while ((m = re.exec(code))) {
      out += _escapeHtml(code.slice(last, m.index));
      const tok = m[0];
      let cls = null;
      // group layout: py = (str)(com)(dec)(num)(ident); js = (com)(str)(dec)(num)(ident)
      if (isPy) {
        if (m[1] != null) cls = "tk-str";
        else if (m[2] != null) cls = "tk-com";
      } else {
        if (m[1] != null) cls = "tk-com";
        else if (m[2] != null) cls = "tk-str";
      }
      if (!cls && m[3] != null) cls = "tk-dec";
      if (!cls && m[4] != null) cls = "tk-num";
      if (!cls && m[5] != null) cls = keywords.has(tok) ? "tk-kw" : "tk-id";
      out += `<span class="${cls}">${_escapeHtml(tok)}</span>`;
      last = m.index + tok.length;
    }
    out += _escapeHtml(code.slice(last));
    return out;
  }

  function _codeBlock(title, code, lang) {
    const det = el("details", "code-block");
    det.open = true;
    det.appendChild(el("summary", "code-block-sum", title));
    const pre = el("pre", "code-block-pre");
    pre.innerHTML = _highlightCode(code, lang === "nodejs" ? "js" : (lang === "javascript" ? "js" : "py"));
    det.appendChild(pre);
    return det;
  }

  // Primary target/command for a tool's args — shown inline in the summary.
  // Always a single line (callers clamp with ellipsis), so compose compactly.
  function _primaryTarget(tool, args) {
    if (!args || typeof args !== "object") return null;
    // dww_capture: show WHAT is being captured (html/text/links/…) plus the
    // locator if one was given — on one line.
    if (tool === "dww_capture" || tool === "dww_js" || tool === "dww_eval") {
      const what = args.what || args.expression ? (args.what || "js") : "js";
      const loc = args.selector || args.text || args.pattern || args.expression;
      if (loc != null && String(loc).trim()) {
        const s = String(loc).replace(/\s+/g, " ").trim();
        return `${what}  ${s.length > 120 ? s.slice(0, 119) + "…" : s}`;
      }
      return args.what ? String(args.what) : (args.expression || "js");
    }
    const keys = {
      run: ["command"], terminal_start: ["command"],
      read_file: ["path"], write_file: ["path"], insert_after_line: ["path"],
      replace_string: ["path"], move_file: ["path"], delete: ["path"],
      create_dir: ["path"], list_dir: ["path"], file_info: ["path"],
      grep: ["pattern"], glob: ["pattern"], git_commit: ["message"],
      git_branch: ["branch"], git_push: ["remote"], git_pr: ["title"],
      web_open: ["url"], web_click: ["selector"], web_fill: ["selector"],
      web_search: ["query"], paper_search: ["query"], list_envs: ["env"],
      ask_user: ["question"], request_allow: ["scope"],
    };
    for (const k of (keys[tool] || ["command", "path", "url", "pattern", "query", "text", "message", "selector", "scope", "branch", "remote", "env", "target", "text"])) {
      const v = args[k];
      if (typeof v === "string" && v.trim()) return v;
    }
    return null;
  }

  // A tool-step summary: [label]  $command-or-target  [status].
  // The command is syntax-highlighted like the reference terminal card.
  function _summarize(tool, args, statusText) {
    const sum = el("summary", "tool-sum");
    sum.appendChild(el("span", "ts-tool", tool || "tool"));
    const target = _primaryTarget(tool, args);
    if (target) {
      const cmd = el("span", "ts-cmd");
      _highlightCmd(target, cmd);
      sum.appendChild(cmd);
    }
    sum.appendChild(el("span", "ts-status", statusText || "…"));
    return sum;
  }

  // Minimal command highlighting: strings, flags, numbers, operators.
  function _highlightCmd(cmd, host) {
    const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    // tokenise: quoted strings, flags, operators, numbers, words
    const re = /('[^']*'|"[^"]*"|\$[A-Za-z_]\w*|\$\(\)|\|\||&&|=>|[<>]+|--?\w[\w-]*|-|\d+(?:\.\d+)?|\S+|\s+)/g;
    let m; let html = "";
    while ((m = re.exec(cmd)) !== null) {
      const t = m[0];
      if (/^\s+$/.test(t)) { html += esc(t); continue; }
      if (/^['"]/.test(t))            { html += `<i class="c-str">${esc(t)}</i>`; continue; }
      if (/^--?\w/.test(t) || t === "$(" || t === "-") { html += `<i class="c-flag">${esc(t)}</i>`; continue; }
      if (/^\$[A-Za-z_]/.test(t))     { html += `<i class="c-var">${esc(t)}</i>`; continue; }
      if (/^(&&|\|\||=>|[<>]+)$/.test(t)) { html += `<i class="c-op">${esc(t)}</i>`; continue; }
      if (/^\d/.test(t))              { html += `<i class="c-num">${esc(t)}</i>`; continue; }
      html += `<i class="c-wd">${esc(t)}</i>`;
    }
    host.innerHTML = html;
  }

  // ── collapsible tool-call steps, inline in the chat body ──────────────────
  // One tool call per turn, so the last tool_start pairs with the next tool_done.
  // While a step is open it shows a live ticking elapsed time (e.g. "12.3s") —
  // clear feedback for long-running tools (run, dww_open, crawl) so the UI never
  // looks frozen.
  function _startStepTimer(det) {
    if (!det) return;
    const status = det.querySelector(".ts-status");
    if (!status) return;
    const t0 = Date.now();
    det._timer = setInterval(() => {
      const s = (Date.now() - t0) / 1000;
      status.textContent = s < 10 ? `${s.toFixed(1)}s` : `${Math.round(s)}s`;
    }, 100);
  }
  function _stopStepTimer(det) {
    if (det && det._timer) { clearInterval(det._timer); det._timer = null; }
  }

  function addToolStep(ev) {
    const det = el("details", "tool-step run-step");
    det.appendChild(_summarize(ev.tool, ev.args, "…"));
    const args = el("div", "tool-args");
    if (ev.args && (typeof ev.args === "object" ? Object.keys(ev.args).length : true)) _renderValue(args, ev.args);
    det.appendChild(args);
    const node = appendThread(det);
    _startStepTimer(node);
    // Tools run one-by-one, so this is the step the next tool_done will finish.
    state._openToolStep = node;
    return node;
  }

  function finishToolStep(ev) {
    // Finish the step currently open (the most recent tool_start). Using a
    // tracked reference — querySelector would grab the FIRST step in the DOM.
    const det = state._openToolStep;
    state._openToolStep = null;
    _stopStepTimer(det);
    const ok = ev.ok !== false;
    const dur = fmtDur(ev.ms != null ? ev.ms / 1000 : ev.duration);
    const statusText = `${ok ? "✓" : "✗"}${dur ? "  " + dur : ""}`;
    if (det) {
      const status = det.querySelector(".ts-status");
      if (status) status.textContent = statusText;
      det.setAttribute("data-ok", ok ? "true" : "false");
    }
    if (ev.error) {
      if (det) det.appendChild(el("div", "tool-err", String(ev.error)));
    } else if (ev.result != null && det) {
      const out = el("div", "tool-out");
      renderToolResult(out, ev.result);
      det.appendChild(out);
    }
    _maybeScroll($("#thread"));
  }

  function resetProgressLines() {
    state._openToolStep = null;
    state._lastLiveText = null;
    const c = $("#progress-count");
    if (c) c.textContent = "";
  }

  // ── composer footer: capability groups + token usage ──────────────────────
  // Capability-group chips (allowed exec / file / network groups). Hover a chip
  // for a detail line. Granted groups are highlighted; gated ones (device,
  // local-exec, or a project that turned sandbox auto-allow off) are muted.
  async function loadCapabilities(projectId) {
    const box = $("#caps");
    if (!box) return;
    try {
      const caps = await api(`/projects/${projectId}/capabilities`);
      box.innerHTML = "";
      (caps.groups || []).forEach((g) => {
        const chip = el("span", "cap-chip " + (g.granted ? "granted" : "gated"));
        chip.appendChild(el("span", "cap-dot", ""));
        chip.appendChild(el("span", "cap-label", g.group));
        // detailed hover tooltip (a native title + a rich custom tooltip)
        chip.title = `${g.group} — ${g.detail}`;
        box.appendChild(chip);
      });
      if (caps.sandbox_auto_allowed == null) {
        // project predates the flag: sandbox exec is still auto-allowed
        box.classList.add("sandbox-on");
      }
    } catch { /* no capabilities endpoint — leave footer as-is */ }
  }

  function setTokens(n) {
    const t = $("#model-tokens");
    if (!t) return;
    const num = Number(n) || 0;
    if (num <= 0) { t.hidden = true; t.textContent = ""; return; }
    t.hidden = false;
    t.textContent = `${num.toLocaleString()} tok`;
    t.title = "total LLM tokens used in the current run (prompt + completion)";
  }

  // ── composer footer: pending-changes keep/reject controls ─────────────────
  // The project workspace's uncommitted changes surface RIGHT HERE (not just
  // in Settings→Git): a count chip + keep (commit) / reject (discard) / undo.
  async function refreshGitPending() {
    const box = $("#git-pending");
    if (!box || !state.project) { if (box) box.hidden = true; return; }
    let pending = [];
    try { pending = (await api(`/projects/${state.project.id}/pending`)) || []; }
    catch { box.hidden = true; return; }
    if (!pending.length) { box.hidden = true; return; }
    box.hidden = false;
    const n = pending.length;
    const count = $("#git-pending-count");
    count.textContent = `${n} changed`;
    count.title = pending.map((c) => c.status + " " + c.path).join("\n");
    count.onclick = openDiff;  // click the count → changed files + diff
  }
  function bindGitPending() {
    const accept = $("#git-accept");
    const reject = $("#git-reject");
    const undo = $("#git-undo");
    if (accept) accept.onclick = async () => {
      if (!state.project) return;
      const message = prompt("commit message", "carrier: accept changes");
      if (message == null) return;
      try {
        const r = await api(`/projects/${state.project.id}/accept`,
          { method: "POST", body: { message } });
        toast(`kept ✓ ${r.sha || ""}`);
        await refreshGitPending();
      } catch (e) { toast(`keep failed: ${e.message}`); }
    };
    if (reject) reject.onclick = async () => {
      if (!state.project) return;
      if (!confirm("Reject ALL uncommitted changes in the project workspace?")) return;
      try {
        await api(`/projects/${state.project.id}/reject`, { method: "POST" });
        toast("rejected — workspace reverted");
        await refreshGitPending();
      } catch (e) { toast(`reject failed: ${e.message}`); }
    };
    if (undo) undo.onclick = async () => {
      if (!state.project) return;
      if (!confirm("Undo the last keep (reset the workspace one commit)?")) return;
      try {
        const r = await api(`/projects/${state.project.id}/undo`, { method: "POST" });
        toast(`undone → ${r.sha || ""}`);
        await refreshGitPending();
      } catch (e) { toast(`undo failed: ${e.message}`); }
    };
  }

  // ── diff modal: changed files → per-file unified diff ──────────────
  // Clicking the “N changed” count in the composer footer (or the same row in
  // Settings→Git) opens this modal: a file list on the left, and the unified
  // diff for the selected file on the right (+ green / − red).
  let _diffFiles = [];

  function _diffLang(path) {
    const e = (path.split("/").pop() || "").split(".").pop().toLowerCase();
    if (["js", "mjs", "cjs", "jsx", "ts", "tsx", "json"].includes(e)) return "js";
    return "py";  // default tokenizer; unknown langs still render fine
  }

  function _hlDiffLine(line, lang) {
    // unified-diff meta lines (headers, hunk markers) render as plain text
    if (/^(diff --git|index |new file|deleted file|old mode|new mode|similarity|rename |Binary files|--- |\+\+\+ |@@)/.test(line))
      return _escapeHtml(line);
    if (line.startsWith("+") && line.length > 1)
      return `<span class="df-add">+</span>` + _highlightCode(line.slice(1), lang);
    if (line.startsWith("-") && line.length > 1)
      return `<span class="df-del">−</span>` + _highlightCode(line.slice(1), lang);
    return `<span class="df-ctx"> </span>` + _escapeHtml(line.slice(1) || "");
  }

  async function _renderDiffView(path) {
    const view = $("#diff-view");
    view.innerHTML = "";
    if (!state.project) return;
    view.appendChild(el("div", "muted", `loading ${path} …`));
    let d;
    try {
      const q = path.split("/").map(encodeURIComponent).join("/");
      d = (await api(`/projects/${state.project.id}/pending/${q}`)) || {};
    } catch (e) { d = { diff: "# (failed to load)\n# " + e.message }; }
    view.innerHTML = "";
    const text = d.diff || "";
    if (!text.trim()) { view.appendChild(el("div", "muted", "(no changes for this file)")); return; }
    const lang = _diffLang(path);
    const pre = el("pre", "diff-pre");
    const lines = text.replace(/\n$/, "").split("\n");
    const CAP = 4000;  // keep huge diffs (e.g. reformats) from jamming the DOM
    const show = Math.min(lines.length, CAP);
    let html = "";
    for (let i = 0; i < show; i++) html += `<div class="df-line">${_hlDiffLine(lines[i], lang)}</div>`;
    pre.innerHTML = html;
    if (lines.length > CAP)
      pre.appendChild(el("div", "df-capped", `… ${lines.length - CAP} more lines not shown`));
    view.appendChild(pre);
  }

  function _diffRow(c, i) {
    const row = el("div", "diff-row" + (i === 0 ? " on" : ""));
    const isUntracked = c.status.includes("?");
    const s = isUntracked ? "?" : (c.status[0] || c.status);
    const gcls = { M: "sm", A: "sa", D: "sd", R: "sr" };
    row.appendChild(el("span", "git-status " + (gcls[s] || "sn"), s));
    const name = el("span", "diff-name", c.path); name.title = c.path;
    row.appendChild(name);
    if (c.added_lines || c.deleted_lines)
      row.appendChild(el("span", "diff-num", `+${c.added_lines} −${c.deleted_lines}`));
    row.onclick = () => {
      document.querySelectorAll("#diff-list .diff-row").forEach((r) => r.classList.remove("on"));
      row.classList.add("on");
      _renderDiffView(c.path);
    };
    return row;
  }

  async function openDiff(preselectPath) {
    if (!state.project) return;
    const m = $("#diff-modal");
    $("#diff-proj").textContent = state.project.name;
    const list = $("#diff-list"), view = $("#diff-view");
    list.innerHTML = ""; view.innerHTML = "";
    view.appendChild(el("div", "muted", "select a file…"));
    m.hidden = false;
    let pending = [];
    try { pending = (await api(`/projects/${state.project.id}/pending`)) || []; } catch { pending = []; }
    _diffFiles = pending;
    if (!pending.length) {
      list.appendChild(el("div", "muted", "clean — nothing pending"));
      view.innerHTML = ""; view.appendChild(el("div", "muted", "no changes to show"));
      return;
    }
    pending.forEach((c, i) => list.appendChild(_diffRow(c, i)));
    // Preselect a specific file (from Settings→Git row click), else the first.
    const rows = [...list.querySelectorAll(".diff-row")];
    const target = preselectPath
      ? rows.find((r) => r.querySelector(".diff-name")?.textContent === preselectPath)
      : rows[0];
    if (target) target.click();
    else if (rows[0]) rows[0].click();
  }
  function closeDiff() { $("#diff-modal").hidden = true; }

  function bindDiff() {
    $("#diff-close").onclick = closeDiff;
    $("#diff-modal").onclick = (e) => { if (e.target === $("#diff-modal")) closeDiff(); };
    const act = (id, fn) => { const b = $(id); if (b) b.onclick = fn; };
    act("#diff-keep", async () => {
      if (!state.project) return;
      const message = prompt("commit message", "carrier: accept changes");
      if (message == null) return;
      try { const r = await api(`/projects/${state.project.id}/accept`, { method: "POST", body: { message } });
        toast(`kept ✓ ${r.sha || ""}`); await openDiff(); await refreshGitPending(); }
      catch (e) { toast(`keep failed: ${e.message}`); }
    });
    act("#diff-reject", async () => {
      if (!state.project) return;
      if (!confirm("Reject ALL uncommitted changes in the project workspace?")) return;
      try { await api(`/projects/${state.project.id}/reject`, { method: "POST" });
        toast("rejected — workspace reverted"); await openDiff(); await refreshGitPending(); }
      catch (e) { toast(`reject failed: ${e.message}`); }
    });
    act("#diff-undo", async () => {
      if (!state.project) return;
      if (!confirm("Undo the last keep (reset the workspace one commit)?")) return;
      try { const r = await api(`/projects/${state.project.id}/undo`, { method: "POST" });
        toast(`undone → ${r.sha || ""}`); await openDiff(); await refreshGitPending(); }
      catch (e) { toast(`undo failed: ${e.message}`); }
    });
  }

  // Rich hover tooltip for capability chips (shows the detail text).
  let _capTip = null;
  function _ensureCapTip() {
    if (_capTip) return _capTip;
    _capTip = el("div", "cap-tip");
    _capTip.hidden = true;
    document.body.appendChild(_capTip);
    return _capTip;
  }
  function _capTooltip(chip, x, y) {
    const tip = _ensureCapTip();
    tip.textContent = chip.title;
    tip.hidden = false;
    const w = tip.offsetWidth || 240;
    const h = tip.offsetHeight || 60;
    let left = Math.min(x, window.innerWidth - w - 8);
    if (left < 8) left = 8;
    tip.style.left = left + "px";
    // ABOVE the cursor: the chips sit in the composer footer at the bottom
    // of the viewport, so a below-cursor tip gets cropped off-screen.
    let top = y - h - 14;
    if (top < 8) top = y + 18;   // no room above (edge case) → fall back below
    tip.style.top = top + "px";
    tip.style.maxWidth = Math.min(w, 320) + "px";
  }
  function _hideCapTip() { if (_capTip) _capTip.hidden = true; }
  function bindCapTips() {
    const box = $("#caps");
    if (!box) return;
    box.addEventListener("mouseover", (e) => {
      const chip = e.target.closest(".cap-chip");
      if (chip) _capTooltip(chip, e.clientX, e.clientY);
    });
    box.addEventListener("mousemove", (e) => {
      const chip = e.target.closest(".cap-chip");
      if (chip && !_capTip.hidden) _capTooltip(chip, e.clientX, e.clientY);
    });
    box.addEventListener("mouseleave", _hideCapTip);
  }

  function setPausedUI(paused) {
    const title = $("#progress-title");
    const spinner = $("#progress-spinner");
    const pauseBtn = $("#pause-run");
    const resumeBtn = $("#resume-run");
    if (paused) {
      title.textContent = "paused";
      if (spinner) spinner.classList.add("paused");
      if (pauseBtn) pauseBtn.hidden = true;
      if (resumeBtn) resumeBtn.hidden = false;
    } else {
      title.textContent = "working…";
      if (spinner) spinner.classList.remove("paused");
      if (pauseBtn) pauseBtn.hidden = false;
      if (resumeBtn) resumeBtn.hidden = true;
    }
  }

  function hideProgress() {
    $("#progress").hidden = true;
    setPausedUI(false);
  }

  // Reference UI keeps the activity rail collapsed by default; the top-bar
  // toggle (▤) expands it. We only toggle a class on the layout so the grid
  // animates between the 2-col (no rail) and 3-col (rail visible) states.
  function toggleRail(force) {
    const layout = $("#layout");
    if (!layout) return;
    const show = force != null ? force : !layout.classList.contains("show-rail");
    layout.classList.toggle("show-rail", show);
    const btn = $("#panel-toggle");
    if (btn) {
      btn.classList.toggle("on", show);
      btn.setAttribute("aria-pressed", show ? "true" : "false");
    }
  }

  // Collapse / expand the in-flight step blocks in the chat body (the ▾/▸
  // affordance). Hides the args/output bodies; the summaries stay visible so
  // the chain is still scannable.
  function toggleProgressCollapsed(force) {
    const t = $("#thread");
    if (!t) return;
    const collapsed = force != null ? force : !t.classList.contains("steps-collapsed");
    t.classList.toggle("steps-collapsed", collapsed);
    const btn = $("#progress-toggle");
    if (btn) btn.setAttribute("aria-expanded", collapsed ? "false" : "true");
  }

  // "Continue" — a gentle nudge to the running session (reuses /steer with
  // an empty prompt when the model is idle waiting for input; otherwise it
  // queues a "continue" message that the runner picks up at the next step).
  async function continueRun() {
    if (!state.session) { toast("nothing running to continue"); return; }
    try {
      await api(`/projects/${state.project.id}/steer`,
                { method: "POST", body: { session_id: state.session, text: "continue" } });
      addProgressLine("↳ continue", "steer");
      toast("continue queued");
    } catch (e) {
      toast(`continue failed: ${e.message}`);
    }
  }

  async function cancelRun() {
    if (!state.session) { toast("nothing to cancel"); return; }
    const sid = state.session;
    try {
      await api(`/projects/${state.project.id}/cancel`,
                { method: "POST", body: { session_id: sid } });
      addProgressLine("⏹ stopping…", "interrupt");
      toast("stop requested");
    } catch (e) {
      toast(`cancel failed: ${e.message}`);
    }
  }

  async function pauseRun() {
    if (!state.session) { toast("nothing to pause"); return; }
    try {
      await api(`/projects/${state.project.id}/pause`,
                { method: "POST", body: { session_id: state.session } });
      setPausedUI(true);
    } catch (e) {
      toast(`pause failed: ${e.message}`);
    }
  }

  async function resumeRun() {
    if (!state.session) { toast("nothing to resume"); return; }
    try {
      await api(`/projects/${state.project.id}/resume`,
                { method: "POST", body: { session_id: state.session } });
      setPausedUI(false);
    } catch (e) {
      toast(`resume failed: ${e.message}`);
    }
  }

  function resetRun() {
    state.running = false;
    state.session = null;
    state._openToolStep = null;
    hideProgress();
    setComposerEnabled(true);
    if (state.project) refreshChatList();
  }

  // Render a question card. Inline in the chat body (always visible) is the
  // primary surface; the rail's panel mirrors it when the rail is open.
  function _buildQuestionCard(q) {
    const card = el("div", "msg question-card run-step");
    card.dataset.qid = q.qid;
    if (q.question.header) card.appendChild(el("h4", "q-header", q.question.header));
    const qtext = q.question.question || q.question.action || "";
    if (qtext) card.appendChild(el("div", "q-text", qtext));
    if (q.question.message) card.appendChild(el("div", "q-msg", q.question.message));
    if (q.question.risk) card.appendChild(el("div", "q-risk", `risk: ${q.question.risk}`));
    const actions = el("div", "question-actions");
    const opts = q.question.options || [];
    if ((q.question.kind === "multi") && opts.length) {
      // Multiple choice: checkboxes; "send" submits the selection (comma-
      // joined). Free-text below still works.
      const picks = new Set();
      opts.forEach((o) => {
        const row = el("label", "q-multiopt");
        const cb = el("input", "q-multi-cb");
        cb.type = "checkbox";
        cb.addEventListener("change", () => cb.checked ? picks.add(o) : picks.delete(o));
        row.appendChild(cb);
        row.appendChild(el("span", "q-multi-txt", o));
        actions.appendChild(row);
      });
      const sendSel = el("button", "q-opt", "send selection");
      sendSel.onclick = () => answerQuestion(q.qid,
        [...picks].join(", ") || "(none selected)");
      actions.appendChild(sendSel);
    } else {
      opts.forEach((o) => {
        const b = el("button", "q-opt", o);
        b.onclick = () => answerQuestion(q.qid, o);
        actions.appendChild(b);
      });
    }
    // Free-text reply: always available. When the question has option
    // buttons, a reply that matches none of them is treated as a free-text
    // reply — routed to the model so it can talk, ask again, or act
    // differently (it does NOT silently grant or refuse).
    const hint = el("div", "q-reply-hint",
      opts.length ? "or reply with text (the model decides how to respond)" :
                    "type your answer");
    actions.appendChild(hint);
    const input = el("input", "q-input q-reply-input");
    input.placeholder = opts.length ? "reply to the model…" : "type your answer…";
    input.onkeydown = (e) => { if (e.key === "Enter") answerQuestion(q.qid, input.value); };
    const go = el("button", "q-opt", opts.length ? "send reply" : "submit");
    go.onclick = () => answerQuestion(q.qid, input.value);
    actions.appendChild(input);
    actions.appendChild(go);
    card.appendChild(actions);
    return card;
  }

  function onQuestion(q) {
    addActivity("❓", (q.question.header || "question").toLowerCase(), "interrupt");
    // Primary: an inline card in the chat body (visible even with the rail
    // collapsed). This is what un-“stuck”s the run — the prompt must be seen.
    appendThread(_buildQuestionCard(q));
    // Mirror into the rail panel too, when it's open.
    const panel = $("#questions-panel");
    if (panel) {
      panel.hidden = false;
      const body = $("#question-body");
      body.innerHTML = "";
      body.appendChild(_buildQuestionCard(q).cloneNode(true));
    }
  }

  async function answerQuestion(qid, value) {
    try {
      await api(`/questions/${qid}/answer`, { method: "POST", body: { value } });
      $("#questions-panel").hidden = true;
      // remove the inline card(s) for this qid
      document.querySelectorAll("#thread .question-card").forEach((c) => {
        if (c.dataset.qid === qid) c.remove();
      });
      toast(`answered: ${value}`);
      updateStepCounter();
    } catch (e) {
      toast(`answer failed: ${e.message}`);
    }
  }

  function onResult(res) {
    const wasRunning = state.running;
    // A run finished for a DIFFERENT chat than the one on screen — don't dump
    // its final message into this thread. (When you (re)select that chat, its
    // live assistant_text is replayed, so nothing is lost.)
    if (res.chat_id && state.chat && res.chat_id !== state.chat.id) {
      resetRun();
      if (state.chat) refreshChatList();
      return;
    }
    resetRun();
    if (res.tokens) setTokens(res.tokens);   // final token usage for the run
    if (res.error) {
      addMessage("assistant", `⚠️ run error: ${res.error}`);
      addActivity("⚠", `error: ${res.error}`, "err");
    } else if (res.cancelled) {
      addMessage("assistant", "⏹ run cancelled");
      addActivity("⏹", "run cancelled", "interrupt");
    } else {
      // Avoid duplicating the final message if it was already rendered live
      // via an assistant_text event during the run.
      const final = res.final || "(no final message)";
      if (state._lastLiveText !== final) {
        addMessage("assistant", final);
      }
      addActivity("✓", `done in ${fmtDur(res.duration)}`, "tool-done");
    }
    if (state.chat) refreshChatList();
    refreshGitPending();   // the run may have left uncommitted changes
  }

  // ── thread rendering ──────────────────────────────────────────────────────
  function addMessage(role, text) {
    const wrap = el("div", "msg " + role);
    wrap.appendChild(el("div", "msg-who", role === "user" ? "you" : "carrier"));
    const body = el("div", "msg-body");
    if (role === "assistant") body.innerHTML = renderMarkdown(text);
    else body.textContent = text;
    wrap.appendChild(body);
    const thread = $("#thread");
    const wasNear = _isNearBottom(thread);
    thread.appendChild(wrap);
    if (wasNear) thread.scrollTop = thread.scrollHeight;
  }

  function clearThread() {
    $("#thread").innerHTML = "";
  }

  function renderChat(chat) {
    clearThread();
    (chat.turns || []).forEach((t) => {
      if (t.role === "assistant") {
        // Replay this turn's tool-call steps first (they happened before the
        // prose in the live run), so the persisted transcript keeps the model's
        // tool calls — including for a run that was STOPPED before it produced
        // a final answer.
        if (Array.isArray(t.steps) && t.steps.length) renderSteps(t.steps);
        if ((t.content || "").trim()) addMessage("assistant", t.content);
      } else {
        addMessage(t.role, t.content);
      }
    });
  }

  // Render a persisted turn's tool-call steps (from `chats.append(steps=...)`)
  // as the same collapsible rows the live run produced.
  function renderSteps(steps) {
    steps.forEach((s) => {
      const det = el("details", "tool-step run-step");
      det.open = false;
      const ok = s.ok !== false;
      const dur = (s.ms != null) ? fmtDur(s.ms / 1000) : (s.duration != null ? fmtDur(s.duration) : "");
      det.appendChild(_summarize(s.tool, s.args, `${ok ? "✓" : "✗"}${dur ? "  " + dur : ""}`));
      det.setAttribute("data-ok", ok ? "true" : "false");
      if (s.args != null) { const a = el("div", "tool-args"); _renderValue(a, s.args); det.appendChild(a); }
      if (s.error) det.appendChild(el("div", "tool-err", String(s.error)));
      else if (s.result != null) { const o = el("div", "tool-out"); renderToolResult(o, s.result); det.appendChild(o); }
      if (s.note) det.appendChild(el("div", "tool-err", String(s.note)));
      appendThread(det);
    });
  }

  // ── projects / chats ──────────────────────────────────────────────────────
  async function loadProjects() {
    const projects = await api("/projects");
    state.projects = projects;
    const sel = $("#project");
    sel.innerHTML = "";
    projects.forEach((p) => {
      const opt = el("option", null, p.name);
      opt.value = p.id;
      sel.appendChild(opt);
    });
    // Selection policy:
    //  - URL names a valid project → keep the hash intact; the caller
    //    (restoreFromUrl) will re-select and re-sync.
    //  - URL is stale (project deleted, e.g. from the settings tab) → drop the
    //    stale id from the URL and fall back.
    //  - otherwise → default to the first project so there is something to use
    //    (selectProject will syncUrl to the fresh id).
    const want = readUrl();
    if (want.project && !projects.some((x) => x.id === want.project)) {
      history.replaceState(null, "", location.pathname);
    }
    if (state.project && !projects.some((x) => x.id === state.project.id)) {
      state.project = null; state.chat = null; clearThread();
    }
    if (!want.project && projects.length && !state.project) {
      await selectProject(projects[0].id);   // selectProject syncUrl()
    }
  }

  async function selectProject(id, chatId = null) {
    const p = state.projects.find((x) => x.id === id);
    if (!p) return;
    state.project = p;
    const sel = $("#project");
    if (sel) sel.value = id;
    // reflect the project's configured model in the composer footer
    if (p.model) {
      const mn = $("#model-name");
      if (mn) mn.textContent = p.model;
    }
    // show the project's actual default mode in the "project default" option
    // instead of just the placeholder text
    {
      const pick = $("#mode-pick");
      const defOpt = pick && pick.querySelector('option[value=""]');
      if (defOpt) defOpt.textContent = (p.mode_default || "directed") + " (project default)";
      defOpt && (defOpt.title = "Use the project's configured mode: " + (p.mode_default || "directed"));
    }
    loadCapabilities(id);      // footer capability-group chips
    setTokens(0);              // reset the token counter for the new project
    refreshGitPending();       // footer keep/reject chip for this project
    await refreshChatList();
    if (chatId) {
      const match = state.chats.find((c) => c.id === chatId);
      if (match) {
        state.chat = match;
        renderChat(match);
        // re-render the sidebar now that state.chat is set so the active class lands
        refreshChatList();
      } else if (state.chats.length) {
        state.chat = state.chats[0];
        renderChat(state.chat);
        refreshChatList();
      } else {
        state.chat = null;
        clearThread();
      }
    } else if (state.chats.length) {
      state.chat = state.chats[0];
      renderChat(state.chat);
    } else {
      state.chat = null;
      clearThread();
    }
    await restoreActiveRun();   // re-attach to a run in flight (if any)
    syncUrl();
  }

  // Re-attach the UI to a run that's still in flight after a page reload or a
  // project switch: restore the session, show the progress panel (with the
  // pause/stop/resume controls), apply the paused state, and replay the
  // activity (collapsible tool steps + live text + progress lines) that
  // happened before. If nothing is running, make sure the UI reflects that.
  async function restoreActiveRun() {
    if (!state.project) return;
    let st;
    try { st = await api(`/projects/${state.project.id}/state`); } catch { return; }
    if (st.session) {
      // Only re-attach if this run belongs to the chat we're viewing. (When a
      // run is active in a *different* chat, stay idle here — selectChat on
      // that chat will replay its own progress.) st.chat may be absent on an
      // older server; fall back to re-attaching (reload path, chat == active).
      if (st.chat && state.chat && st.chat !== state.chat.id) return;
      state.session = st.session;
      state.running = true;
      setComposerEnabled(false);
      resetProgressLines();
      showProgress();
      setPausedUI(!!st.paused);
      try {
        const rep = await api(`/projects/${state.project.id}/progress/${st.session}`);
        // Replay in order so tool_start/tool_done pair up exactly as they did
        // live, and live text lands in the chat window just like a fresh run.
        (rep.events || []).forEach((ev) => onProgress(ev));
      } catch { /* no recorded activity yet */ }
      // Re-serve a pending permission question we missed over SSE (the run is
      // blocked on it). Without this a reload would leave the run "stuck" with
      // no visible way to answer.
      try {
        const pend = await api(`/questions`);
        Object.entries(pend).forEach(([qid, meta]) =>
          onQuestion({ qid, question: meta.question || {} }));
      } catch { /* none pending */ }
      _maybeScroll($("#thread"));
    } else {
      // Nothing in flight for this project — leave the UI in the idle state
      // (don't tear down a run that belongs to a different project).
      if (!state.session) {
        state.running = false;
        setComposerEnabled(true);
        hideProgress();
      }
    }
  }

  async function refreshChatList() {
    if (!state.project) return;
    const chats = await api(`/projects/${state.project.id}/chats`);
    state.chats = chats;
    const ul = $("#chats");
    ul.innerHTML = "";
    chats.forEach((c) => {
      const li = el("li", "chat-item" + (state.chat && c.id === state.chat.id ? " active" : ""));
      li.appendChild(el("span", "chat-title", c.title || c.id));
      li.appendChild(el("span", "chat-meta", `${c.n_turns} msg`));
      const del = el("button", "ghost chat-del", "✕");
      del.title = "Delete chat";
      del.onclick = async () => {
        if (!confirm("Delete this chat?")) return;
        await api(`/projects/${state.project.id}/chats/${c.id}`, { method: "DELETE" });
        if (state.chat && state.chat.id === c.id) { state.chat = null; clearThread(); }
        refreshChatList();
      };
      li.appendChild(del);
      li.onclick = (e) => { if (e.target === del) return; selectChat(c.id); };
      ul.appendChild(li);
    });
  }

  async function selectChat(id, opts = {}) {
    if (!state.project) return;
    const chat = await api(`/projects/${state.project.id}/chats/${id}`);
    state.chat = chat;
    renderChat(chat);
    if (state.running) {
      // This chat is the one an in-flight run is writing into (or the user
      // switched away and back). renderChat above only shows PERSISTED turns —
      // the live steps/thinking/prose are still only in the SSE stream + the
      // server's progress buffer, so re-overlay them now (no duplication: the
      // persisted live turn is skipped, see restoreActiveRun).
      await restoreActiveRun();
    }
    refreshChatList();
    syncUrl();
  }

  async function newChat() {
    if (!state.project) { toast("select a project first"); return; }
    const { chat_id } = await api(`/projects/${state.project.id}/chats`,
                                 { method: "POST", body: { title: "" } });
    await refreshChatList();
    await selectChat(chat_id);
    $("#composer-input").focus();
  }

  // ── send / steer ──────────────────────────────────────────────────────────
  async function send(text) {
    if (!state.project) { toast("select a project first"); return; }
    if (state.running) { toast("a run is already in flight"); return; }
    if (!state.chat) {
      const { chat_id } = await api(`/projects/${state.project.id}/chats`,
                                    { method: "POST", body: { title: "" } });
      state.chat = await api(`/projects/${state.project.id}/chats/${chat_id}`);
      await refreshChatList();
    }
    addMessage("user", text);
    setComposerEnabled(false);
    state.running = true;
    showProgress();
    resetProgressLines();
    setPausedUI(false);
    const modePick = $("#mode-pick");
    const mode = modePick ? modePick.value.trim() : "";
    try {
      const { session_id, chat_id } = await api(
        `/projects/${state.project.id}/send`,
        { method: "POST", body: { text, chat_id: state.chat.id,
                                 mode: mode || null } });
      state.session = session_id;
      state.chat.id = chat_id;
    } catch (e) {
      state.running = false;
      setComposerEnabled(true);
      hideProgress();
      toast(`send failed: ${e.message}`);
    }
  }

  function setComposerEnabled(on) {
    $("#composer-input").disabled = !on;
    $("#composer-send").disabled = !on;
    // while running, switch the input to "steer" mode
    const steer = $("#composer-steer");
    const input = $("#composer-input");
    if (!on) {
      input.hidden = true;
      input.value = "";
      steer.hidden = false;
      steer.focus();
    } else {
      steer.hidden = true;
      steer.value = "";
      input.hidden = false;
      input.focus();
    }
    $("#composer-send").textContent = on ? "Send" : "Steer";
  }

  async function steer(text) {
    if (!state.session) { toast("nothing running to steer"); return; }
    try {
      await api(`/projects/${state.project.id}/steer`,
                { method: "POST", body: { session_id: state.session, text } });
      addProgressLine(`↳ steer: ${text}`, "steer");
      toast("steer queued");
    } catch (e) {
      toast(`steer failed: ${e.message}`);
    }
  }

  // ── activity feed (universal, tool-agnostic) ──────────────────────
  // Every event (thinking, any tool_start/tool_done, steer, question, error,
  // result) is rendered the same way — dww_*, web_search, run, paper_search,
  // etc. all flow through here. No tool is special-cased.
  function activityEntry(ev) {
    switch (ev.kind) {
      case "thinking":   return ["🧠", "thinking", "thinking"];
      case "tool_start": return ["▸", `${ev.tool || "tool"} …`, "tool"];
      case "tool_done":  return ["✓", `${ev.tool || "tool"} (${fmtDur(ev.duration)})`, "tool-done"];
      case "steer":      return ["↳", `steer: ${ev.text || ""}`, "steer"];
      case "interrupt":  return ["❓", "question", "interrupt"];
      default:           return ["•", ev.kind || "step", ""];
    }
  }

  function addActivity(icon, text, cls) {
    const list = $("#activity");
    if (!list) return;
    const empty = list.querySelector(".empty");
    if (empty) empty.remove();
    const li = el("li", cls || "");
    li.appendChild(el("span", "a-icon", icon || "•"));
    li.appendChild(el("span", "a-text", text || ""));
    list.appendChild(li);
    while (list.children.length > 150) list.removeChild(list.firstChild);
    const box = list.parentElement;
    box.scrollTop = box.scrollHeight;
  }

  // ── settings (all CLI capabilities) ──────────────────────────────────────
  const SETTINGS_TABS = ["projects", "git", "devices", "tokens", "doctor", "service"];

  function openSettings(tab) {
    tab = tab || "projects";
    const m = $("#modal");
    m.hidden = false;
    document.querySelectorAll("#modal-tabs button").forEach((b) =>
      b.classList.toggle("on", b.dataset.tab === tab));
    renderSettingsTab(tab);
  }
  function closeSettings() { $("#modal").hidden = true; }

  function renderSettingsTab(tab) {
    const body = $("#modal-body");
    body.innerHTML = "";
    const fn = { projects: renderProjects, git: renderGit, devices: renderDevices,
                 tokens: renderTokens, doctor: renderDoctor, service: renderService }[tab];
    Promise.resolve(fn(body)).then(() => {}).catch((e) => {
      body.appendChild(el("div", "error", `⚠ ${e.message}`));
    });
  }

  // -- tiny form helpers ----------------------------------------------------
  function field(label, input) {
    const w = el("label", "field");
    w.appendChild(el("span", "flabel", label));
    w.appendChild(input);
    return w;
  }
  function textInput(id, val, placeholder) {
    const i = el("input", "finput");
    i.id = id; i.value = val || ""; if (placeholder) i.placeholder = placeholder;
    return i;
  }
  function selectInput(id, opts, val) {
    const s = el("select", "finput");
    s.id = id;
    opts.forEach(([v, l]) => { const o = el("option", null, l); o.value = v; s.appendChild(o); });
    s.value = val != null ? val : opts[0][0];
    return s;
  }
  function kv(k, v) {
    const row = el("div", "kv-row");
    row.appendChild(el("span", "kv-k", k));
    const val = el("span", "kv-v", v == null ? "—" : String(v));
    row.appendChild(val);
    return row;
  }
  function btnRow(...btns) {
    const d = el("div", "btn-row");
    btns.forEach((b) => d.appendChild(b));
    return d;
  }
  function actBtn(label, cls, fn) {
    const b = el("button", "abtn" + (cls ? " " + cls : ""), label);
    b.onclick = fn;
    return b;
  }
  function codeBlock(text) {
    const pre = el("pre", "code-block");
    pre.textContent = text;
    return pre;
  }

  // -- projects -------------------------------------------------------------
  function renderProjects(body) {
    // list
    const list = el("div", "list-block");
    list.appendChild(el("h4", null, "Projects"));
    state.projects.forEach((p) => {
      const row = el("div", "list-row");
      row.appendChild(el("span", "lr-name", p.name));
      row.appendChild(el("span", "lr-meta", `${p.id}  ·  ${p.workspace}  ·  evidence=${p.evidence_mcp}`));
      // Toggle sandbox-exec auto-allow (opt-in / opt-out per project).
      const sandboxOn = p.allow_sandbox_exec !== false;
      const sb = el("button", "ghost cap-toggle" + (sandboxOn ? " on" : ""),
                    `sandbox exec: ${sandboxOn ? "auto-allowed" : "gated"}`);
      sb.title = ("Auto-allow sandboxed exec (compute/web/web_scratch/build) for " +
                  "this project. device + local-exec are always gated. Click to toggle.");
      sb.onclick = async (e) => {
        e.stopPropagation();
        try {
          const updated = await api(`/projects/${p.id}`,
            { method: "PATCH", body: { allow_sandbox_exec: !sandboxOn }});
          p.allow_sandbox_exec = updated.allow_sandbox_exec;
          toast(`sandbox exec ${updated.allow_sandbox_exec ? "auto-allowed" : "gated"} for ${p.name}`);
          if (state.project && state.project.id === p.id) loadCapabilities(p.id);
          renderSettingsTab("projects");
        } catch (e2) { toast(`toggle failed: ${e2.message}`); }
      };
      row.appendChild(sb);
      const del = actBtn("delete", "danger", async () => {
        if (!confirm(`Deregister project "${p.name}"? (workspace stays on disk)`)) return;
        try {
          await api(`/projects/${p.id}`, { method: "DELETE" });
          toast("project deleted");
          await loadProjects();
          renderSettingsTab("projects");
        } catch (e) { toast(`delete failed: ${e.message}`); }
      });
      row.appendChild(del);
      list.appendChild(row);
    });
    body.appendChild(list);

    // new project form
    const form = el("form", "settings-form");
    form.appendChild(el("h4", null, "New project"));
    form.appendChild(field("name", textInput("np-name", "", "myapp")));
    form.appendChild(field("workspace", textInput("np-ws", "", "/path/to/workspace")));
    form.appendChild(field("language",
      selectInput("np-lang", [["python", "python"], ["nodejs", "nodejs"],
                            ["web", "web"], ["hardware", "hardware"]], "python")));
    form.appendChild(field("model (optional)", textInput("np-model", "", "default")));
    const ev = el("input", "finput"); ev.type = "checkbox"; ev.id = "np-ev";
    form.appendChild(field("adopt evidence MCP", ev));
    form.appendChild(btnRow(actBtn("Create", "primary", async (e) => {
      e.preventDefault();
      const name = $("#np-name").value.trim();
      const ws = $("#np-ws").value.trim();
      if (!name || !ws) { toast("name + workspace required"); return; }
      try {
        const cfg = await api("/projects", { method: "POST", body: {
          name, workspace: ws, language: $("#np-lang").value,
          model: $("#np-model").value.trim(), evidence_mcp: $("#np-ev").checked,
        }});
        toast(`created ${cfg.id}`);
        await loadProjects();
        await selectProject(cfg.id);
        renderSettingsTab("projects");
      } catch (e2) { toast(`create failed: ${e2.message}`); }
    })));
    body.appendChild(form);
  }

  // -- git ------------------------------------------------------------------
  async function renderGit(body) {
    if (!state.project) {
      body.appendChild(el("div", "muted", "select a project first (top bar)"));
      return;
    }
    const pid = state.project.id;
    body.appendChild(el("h4", null, `Git — ${state.project.name}`));

    const [pending, history] = await Promise.all([
      api(`/projects/${pid}/pending`).catch(() => []),
      api(`/projects/${pid}/history?limit=10`).catch(() => []),
    ]);

    const pb = el("div", "list-block");
    pb.appendChild(el("h4", null, `pending changes (${pending.length})`));
    if (!pending.length) pb.appendChild(el("div", "muted", "clean — nothing to accept"));
    const gcls = { M: "sm", A: "sa", D: "sd", R: "sr" };
    pending.forEach((c) => {
      const row = el("div", "list-row click", null);
      row.style.cursor = "pointer";
      row.title = "view diff";
      row.appendChild(el("span", "git-status" + (gcls[c.status] ? " " + gcls[c.status] : ""),
        c.status));
      row.appendChild(el("span", "lr-meta", c.path));
      if (c.added_lines || c.deleted_lines)
        row.appendChild(el("span", "lr-meta muted", `+${c.added_lines} −${c.deleted_lines}`));
      row.onclick = () => openDiff(c.path);
      pb.appendChild(row);
    });
    body.appendChild(pb);

    const acceptForm = el("div", "inline-form");
    const msg = textInput("git-msg", "carrier: accept changes");
    acceptForm.appendChild(msg);
    acceptForm.appendChild(actBtn("accept", "primary", async () => {
      try { const r = await api(`/projects/${pid}/accept`, { method: "POST",
        body: { message: msg.value } }); toast(`accepted ${r.sha || ""}`); renderGit(body); }
      catch (e) { toast(`accept failed: ${e.message}`); }
    }));
    acceptForm.appendChild(actBtn("reject", "danger", async () => {
      if (!confirm("Discard all uncommitted changes?")) return;
      try { await api(`/projects/${pid}/reject`, { method: "POST" }); toast("rejected"); renderGit(body); }
      catch (e) { toast(`reject failed: ${e.message}`); }
    }));
    acceptForm.appendChild(actBtn("undo last", async () => {
      try { const r = await api(`/projects/${pid}/undo`, { method: "POST" });
        toast(`undone -> ${r.sha || ""}`); renderGit(body); }
      catch (e) { toast(`undo failed: ${e.message}`); }
    }));
    body.appendChild(acceptForm);

    const hb = el("div", "list-block");
    hb.appendChild(el("h4", null, `history (${history.length})`));
    history.forEach((c) => {
      const row = el("div", "list-row");
      row.appendChild(el("span", "git-sha", c.sha));
      row.appendChild(el("span", "lr-meta", `${c.date}  ${c.subject}`));
      hb.appendChild(row);
    });
    body.appendChild(hb);
  }

  // -- devices --------------------------------------------------------------
  async function renderDevices(body) {
    const devices = await api("/devices").catch(() => []);
    const list = el("div", "list-block");
    list.appendChild(el("h4", null, `Devices (${devices.length})`));
    devices.forEach((d) => {
      const row = el("div", "list-row");
      row.appendChild(el("span", "lr-name", d.id));
      row.appendChild(el("span", "lr-meta",
        `${d.status}  ·  models=${(d.models || []).join(",") || "—"}  ·  kv=${d.kv_backend}`));
      list.appendChild(row);
    });
    body.appendChild(list);

    const form = el("form", "settings-form");
    form.appendChild(el("h4", null, "Register / update device"));
    form.appendChild(field("id", textInput("dev-id", "", "llm-host")));
    form.appendChild(field("address", textInput("dev-addr", "", "host:port")));
    form.appendChild(field("models (comma-sep)", textInput("dev-models", "", "qwen3.8:27b")));
    form.appendChild(field("kv backend",
      selectInput("dev-kv", [["none", "none"], ["llama-server", "llama-server"],
                            ["context-snapshot", "context-snapshot"]], "none")));
    form.appendChild(btnRow(actBtn("Register", "primary", async (e) => {
      e.preventDefault();
      const id = $("#dev-id").value.trim();
      if (!id) { toast("device id required"); return; }
      try {
        const r = await api("/devices", { method: "POST", body: {
          id, address: $("#dev-addr").value.trim(),
          models: $("#dev-models").value.split(",").map(s => s.trim()).filter(Boolean),
          kv_backend: $("#dev-kv").value,
        }});
        toast(`registered ${id}`);
        body.appendChild(codeBlock(`device token: ${r.token}`));
        renderDevices(body);
      } catch (e2) { toast(`register failed: ${e2.message}`); }
    })));
    body.appendChild(form);
  }

  // -- tokens ---------------------------------------------------------------
  function renderTokens(body) {
    body.appendChild(el("h4", null, "Issue token"));
    body.appendChild(el("div", "muted",
      "Tokens are stored in ~/.carrier/tokens.yaml. Use device tokens for sidecars, " +
      "project tokens for reporter SDKs."));
    const form = el("div", "inline-form");
    form.appendChild(selectInput("tok-kind", [["device", "device"], ["project", "project"]], "device"));
    form.appendChild(textInput("tok-owner", "", "owner id"));
    form.appendChild(actBtn("issue", "primary", async () => {
      const owner = $("#tok-owner").value.trim();
      if (!owner) { toast("owner required"); return; }
      try {
        const r = await api("/tokens", { method: "POST",
          body: { kind: $("#tok-kind").value, owner } });
        toast("token issued");
        body.appendChild(codeBlock(`ct_…:  ${r.token}`));
      } catch (e) { toast(`issue failed: ${e.message}`); }
    }));
    body.appendChild(form);
  }

  // -- doctor ---------------------------------------------------------------
  async function renderDoctor(body) {
    body.appendChild(el("h4", null, "Doctor"));
    body.appendChild(el("div", "muted", "running checks…"));
    const d = await api("/doctor").catch((e) => ({ error: e.message }));
    body.querySelector(".muted") && (body.querySelector(".muted").remove());
    if (d.error) { body.appendChild(el("div", "error", `⚠ ${d.error}`)); return; }
    const list = el("div", "list-block");
    list.appendChild(kv("projects", d.projects));
    list.appendChild(kv("SSE subscribers", d.subscribers));
    list.appendChild(kv("LLM host", d.llm.host));
    list.appendChild(kv("LLM model", d.llm.model));
    list.appendChild(kv("LLM reachable", d.llm.reachable ? "yes" : "no"));
    body.appendChild(list);
    const devs = el("div", "list-block");
    devs.appendChild(el("h4", null, "devices"));
    (d.devices || []).forEach((x) => {
      devs.appendChild(kv(x.id, `${x.status} · ${(x.models || []).join(",") || "—"}`));
    });
    body.appendChild(devs);
  }

  // -- service --------------------------------------------------------------
  async function renderService(body) {
    body.appendChild(el("h4", null, "carrier-web service (systemd)"));
    const s = await api("/web/service").catch((e) => ({ active: false, detail: e.message }));
    const status = el("div", "service-status" + (s.active ? " on" : " off"));
    status.textContent = s.active ? "● active (running)" : "○ " + (s.detail || "inactive");
    body.appendChild(status);

    const form = el("div", "inline-form");
    form.appendChild(textInput("svc-host", "127.0.0.1"));
    form.appendChild(textInput("svc-port", "8321"));
    form.appendChild(actBtn("install + start", "primary", async () => {
      try {
        const r = await api("/web/service", { method: "POST", body: {
          host: $("#svc-host").value.trim() || "127.0.0.1",
          port: parseInt($("#svc-port").value, 10) || 8321 }});
        toast(r.active ? "service active" : "service started");
        renderService(body);
      } catch (e) { toast(`service failed: ${e.message}`); }
    }));
    form.appendChild(actBtn("uninstall", "danger", async () => {
      if (!confirm("Remove the carrier-web service?")) return;
      try { await api("/web/service", { method: "DELETE" }); toast("removed"); renderService(body); }
      catch (e) { toast(`uninstall failed: ${e.message}`); }
    }));
    body.appendChild(form);
    body.appendChild(el("div", "muted",
      "User unit: carrier-web.service · logs: journalctl --user -u carrier-web -f"));
  }

  // ── wiring ────────────────────────────────────────────────────────────────
  function bind() {
    $("#project").onchange = (e) => selectProject(e.target.value);
    $("#new-chat").onclick = newChat;
    $("#refresh-chats").onclick = refreshChatList;
    $("#activity-clear").onclick = () => {
      const list = $("#activity");
      list.innerHTML = '<li class="empty">idle</li>';
    };
    $("#cancel-run").onclick = cancelRun;
    $("#pause-run").onclick = pauseRun;
    $("#resume-run").onclick = resumeRun;
    $("#continue-run").onclick = continueRun;
    $("#progress-toggle").onclick = toggleProgressCollapsed;
    bindCapTips();   // footer capability chips: hover tooltip
    bindGitPending(); // footer keep/reject/undo for the project workspace
    bindDiff();       // changed-files → diff modal (opens from the footer count)
    // activity panel show/hide (reference UI keeps it collapsed by default)
    $("#panel-toggle").onclick = toggleRail;
    // settings modal
    $("#settings").onclick = () => openSettings("projects");
    $("#modal-close").onclick = closeSettings;
    $("#modal").onclick = (e) => { if (e.target === $("#modal")) closeSettings(); };
    document.querySelectorAll("#modal-tabs button").forEach((b) => {
      b.onclick = () => { b.classList.add("on");
        document.querySelectorAll("#modal-tabs button").forEach((x) => { if (x !== b) x.classList.remove("on"); });
        renderSettingsTab(b.dataset.tab); };
    });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeSettings(); });

    const input = $("#composer-input");
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        const v = input.value.trim();
        if (v) send(v);
      }
    });
    const steer = $("#composer-steer");
    steer.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        const v = steer.value.trim();
        if (v) steer(v);
      }
    });
    $("#composer").onsubmit = (e) => {
      e.preventDefault();
      if (state.running) {
        const v = steer.value.trim();
        if (v) steer(v);
      } else {
        const v = input.value.trim();
        if (v) send(v);
      }
    };
  }

  // ── boot ──────────────────────────────────────────────────────────────────
  async function restoreFromUrl() {
    const want = readUrl();
    if (!want.project) return;                       // nothing to restore
    const p = state.projects.find((x) => x.id === want.project);
    if (!p) return;                                  // stale id: keep current
    // Already on this project with this chat → nothing to do.
    if (state.project && state.project.id === p.id &&
        state.chat && (want.chat ? state.chat.id === want.chat : true)) {
      return;
    }
    await selectProject(p.id, want.chat);            // restore project + (optional) chat
  }

  async function boot() {
    bind();
    openSSE();
    try {
      await loadProjects();
      await restoreFromUrl();
    } catch (e) {
      toast(`failed to load projects: ${e.message}`);
    }
    // pushState so back/forward works (replaceState would leave no trail).
    // The hashchange handler re-applies the URL to the UI.
    window.addEventListener("hashchange", async () => {
      const want = readUrl();
      if (!want.project) return;
      if (!state.projects.some((x) => x.id === want.project)) return;
      // Guard: if we're already on this project with the chat the URL asks for
      // (e.g. a restore just completed), don't re-select — that would race with
      // an in-flight fetch and drop the chat.
      if (state.project && state.project.id === want.project &&
          (!want.chat || (state.chat && state.chat.id === want.chat))) {
        return;
      }
      await selectProject(want.project, want.chat);
    });
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
