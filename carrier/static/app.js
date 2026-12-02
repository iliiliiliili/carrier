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
    running: false,       // derived: true iff the CURRENT chat has a run in flight
    session: null,        // session_id for the CURRENT chat (steer/resume target)
    runs: {},             // chatId -> session_id, for every chat with a live run
    es: null,
    _openToolStep: null,  // the <details> step awaiting its tool_done
    scrollPositions: {},  // chatId -> scrollTop, so switching back restores where you were
    seenMsgCounts: {},    // chatId -> number of .msg elements present the last time the user was at the bottom
    workingLine: {},      // chatId -> the model's current working line (latest step)
    _lastLoopRes: null,   // last loop event's resolution (dedupe the degenerate message)
    todoCache: {},        // projectId -> {count, done, pending, items[]} (the agent's todo list)
    todoExpanded: {},     // sessionId -> bool (whether that agent row's todo list is expanded)
  };

  // ── per-chat run tracking ────────────────────────────────────────────────
  // A run is in flight PER CHAT, not globally: while one chat's model is
  // working you can still send into any OTHER chat. `state.runs` maps
  // chatId -> session_id for every live run; `state.running` / `state.session`
  // are the CURRENT chat's view of that (derived), so the composer, steer
  // button, and reconcile logic all key off the chat you're actually viewing.
  function _syncRunning() {
    const sid = state.chat ? state.runs[state.chat.id] : null;
    state.running = !!sid;
    state.session = (sid && sid !== "__pending__") ? sid : null;
  }
  function _setRun(chatId, sid) {
    if (sid) state.runs[chatId] = sid; else delete state.runs[chatId];
    _syncRunning();
  }
  function _clearRun(chatId) {
    delete state.runs[chatId];
    _syncRunning();
  }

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

  // ── system notification (browser Notification API) ─────────────────────────
  // Out-of-band ping so the user knows a run finished even when the tab is in
  // the background. Permission is requested once, lazily, on the first run
  // start (a user gesture) so the browser allows it. Best-effort: never throws.
  function requestNotifyPermission() {
    try {
      if ("Notification" in window && Notification.permission === "default") {
        Notification.requestPermission();
      }
    } catch { /* unsupported — ignore */ }
  }
  function notifyBrowser(title, body) {
    try {
      if (!("Notification" in window) || Notification.permission !== "granted") return;
      const n = new Notification(title, { body: body || "", icon: "/favicon.svg" });
      n.onclick = () => { window.focus(); n.close(); };
    } catch { /* ignore */ }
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
    es.addEventListener("ready", () => { setConn(true); if (state.running) reconcileRun(); });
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
    // Track the model's CURRENT working line for the running chat (the latest
    // step it is on). Recorded for the event's chat even if it isn't on screen,
    // so the agents panel can show it when that chat is the active one.
    if (cid && (ev.kind === "tool_start" || ev.kind === "thinking_delta" ||
                ev.kind === "text_delta" || ev.kind === "steer" ||
                ev.kind === "interrupt" || ev.kind === "thinking")) {
      const line = ev.kind === "tool_start" ? (ev.tool || "tool")
        : ev.kind === "steer" ? ("steer: " + (ev.text || ""))
        : ev.kind === "interrupt" ? "waiting for input"
        : ev.kind === "thinking_delta" ? "thinking…"
        : ev.kind === "text_delta" ? "writing…"
        : "thinking…";
      setWorkingLine(cid, line);
    }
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
      // Final prose from the model (or the end of a streamed turn). A
      // degenerate run's closing text is identical to the loop block's
      // resolution (rendered above) — skip it here so it isn't shown twice.
      const _t = (ev.text || "").trim();
      if (_t && _t === state._lastLoopRes) {
        state._lastLoopRes = null;
        state._lastLiveText = ev.text;
        return;
      }
      state._lastLoopRes = null;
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
    } else if (ev.kind === "loop_autoavoid" || ev.kind === "loop_degenerate" ||
               ev.kind === "loop_recover") {
      // In-run loop-avoidance: render an expandable block showing the model's
      // cycled messages + the resolution. (Also flows to the activity feed.)
      // Remember the resolution so the degenerate `assistant_text` that follows
      // (the same string) isn't rendered twice.
      state._lastLoopRes = (ev.resolution || "").trim() || null;
      addLoopBlock(ev);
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

  // ── per-chat scroll memory ────────────────────────────────────────────────
  // Remember where the user was reading in each chat so switching away and
  // back lands them in the same spot (instead of snapping to the bottom).
  function _saveScrollForCurrent() {
    if (!state.chat) return;
    const t = $("#thread");
    if (t) state.scrollPositions[state.chat.id] = t.scrollTop;
  }
  // Restore a chat's saved scroll position (call right after renderChat).
  // If we have no saved position (first visit) we stay at the bottom.
  function _restoreScrollFor(chat) {
    const t = $("#thread");
    if (!t || !chat) return;
    // Baseline for the unread count: whatever is on screen now is "seen".
    state.seenMsgCounts[chat.id] = t.querySelectorAll(".msg").length;
    const saved = state.scrollPositions[chat.id];
    if (saved == null) { t.scrollTop = t.scrollHeight; return; }
    // Content may still be settling (images, markdown) — apply now and again
    // after layout settles so the position is accurate.
    t.scrollTop = saved;
    requestAnimationFrame(() => { t.scrollTop = saved; });
  }

  // ── "jump to latest" button ──────────────────────────────────────────────
  // Shown only when the user has scrolled UP away from the newest messages.
  function _updateJumpLatest() {
    const t = $("#thread");
    const btn = $("#jump-latest");
    if (!t || !btn) return;
    if (!t.scrollHeight) { btn.hidden = true; return; }  // empty / mid-rebuild
    const near = _isNearBottom(t);
    btn.hidden = near;
    if (near) {
      // At the bottom: everything is now "seen" — reset the unread baseline.
      if (state.chat) state.seenMsgCounts[state.chat.id] = t.querySelectorAll(".msg").length;
      const c = btn.querySelector(".jl-count");
      if (c) c.remove();
      return;
    }
    // Unread = messages added since the last time the user was at the bottom.
    const total = t.querySelectorAll(".msg").length;
    const seen = state.chat ? (state.seenMsgCounts[state.chat.id] ?? total) : total;
    const unread = Math.max(0, total - seen);
    let count = btn.querySelector(".jl-count");
    if (unread > 0) {
      if (!count) { count = el("span", "jl-count"); btn.appendChild(count); }
      count.textContent = unread;
    } else if (count) count.remove();
  }
  function _jumpToLatest() {
    const t = $("#thread");
    if (t) t.scrollTop = t.scrollHeight;
  }

  function appendThread(node) {
    const t = $("#thread");
    if (!t) return node;
    const wasNear = _isNearBottom(t);
    t.appendChild(node);
    if (wasNear) t.scrollTop = t.scrollHeight;
    _updateJumpLatest();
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

  // ── loop-avoidance block ───────────────────────────────────────────────────
  // An expandable record of an in-run loop-avoidance event: which model(s)
  // degenerated into a repeat, the text they cycled through, and the message
  // that tried to resolve it (the auto-avoid retry, or the triage/give-up).
  // Rendered live on the loop SSE event and replayed from a persisted turn's
  // `loop` field on chat switch / reload (it must NOT be lost on switch).
  // `data` is either a live SSE event or a persisted loop object — both carry
  // `attempts` (list of {model, text}) and/or `resolution`. `content` is the
  // turn's final prose (passed on the replay path); when it equals the
  // resolution we skip re-showing the resolution inside the block so the
  // message isn't duplicated.
  function addLoopBlock(data, content) {
    data = data || {};
    const _content = (content == null) ? "" : String(content).trim();
    const kind = data.kind || "loop";
    const isGaveUp = kind === "loop_degenerate";
    const attempts = Array.isArray(data.attempts) ? data.attempts : [];
    const model = data.model || (attempts[0] && attempts[0].model) || "";
    const prompt = String(data.prompt || "").trim();
    const rep = (data.repeat && typeof data.repeat === "object") ? data.repeat : null;
    const icon = isGaveUp ? "⚠" : "🔁";
    const label = isGaveUp
      ? "gave up — degenerated into a loop"
      : (kind === "loop_recover")
        ? `auto-recovery (retry ${data.strike || 1} on ${model || "same model"})`
        : "auto-avoid — retried the same model to break the loop";
    const det = el("details", "loop-block run-step");
    det.dataset.kind = kind;
    det.setAttribute("data-gaveup", isGaveUp ? "1" : "0");
    const sum = el("summary", "loop-sum");
    sum.appendChild(el("span", "loop-icon", icon));
    sum.appendChild(el("span", "loop-label", label));
    det.appendChild(sum);
    // WHAT the detector flagged: the repeated phrase, how many times it
    // appeared in the block, and how much of the block it spanned.
    if (rep && rep.phrase) {
      const headD = el("div", "loop-head", "What was detected:");
      det.appendChild(headD);
      const dbox = el("div", "loop-detected");
      const dmeta = el("div", "loop-attempt-model");
      dmeta.textContent =
        (rep.kind === "short_repeat" ? "short phrase repeat" : "paragraph repeat")
        + ` — “${rep.phrase}” ×${rep.count ?? "?"}`
        + (rep.coverage != null ? ` (${Math.round(rep.coverage * 100)}% of the block)` : "");
      dbox.appendChild(dmeta);
      det.appendChild(dbox);
    }
    if (attempts.length) {
      const head = el("div", "loop-head", "What it cycled through (full block):");
      det.appendChild(head);
      attempts.forEach((a) => {
        const box = el("div", "loop-attempt");
        const meta = el("div", "loop-attempt-model");
        meta.textContent = (a.model || model || "model") + " — degenerated";
        box.appendChild(meta);
        const t = String((a && a.text) || "").trim();
        if (t) {
          const pre = el("pre", "loop-attempt-text");
          pre.textContent = t;
          box.appendChild(pre);
        }
        det.appendChild(box);
      });
    }
    // The break-loop prompt carrier sent to the SAME model to pull it out of
    // the loop. Always shown on expand (this is what the user asked to see).
    if (prompt) {
      const headP = el("div", "loop-head",
        isGaveUp
          ? "The break-loop prompt (sent, model still looped):"
          : "The break-loop prompt carrier sent to break the loop:");
      det.appendChild(headP);
      const preP = el("pre", "loop-prompt");
      preP.textContent = prompt;
      det.appendChild(preP);
    }
    const res = String(data.resolution || "").trim();
    // On replay the turn's final prose IS the resolution (persisted as the
    // message below) — don't render it a second time inside the block.
    if (res && res !== _content) {
      const head2 = el("div", "loop-head", "How carrier resolved it:");
      det.appendChild(head2);
      const body = el("div", "loop-resolution");
      body.innerHTML = renderMarkdown(res);
      det.appendChild(body);
    }
    if (!attempts.length && !res && !prompt) {
      det.appendChild(el("div", "loop-empty", "loop-avoidance triggered"));
    }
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
      live._rawMd = src;   // keep the original markdown for "copy md"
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
  // Command-execution tools carry an `execution` arg ("sandbox" default /
  // "local" = unsandboxed host run) — surface it as a badge right after the
  // tool name so the user can see at a glance whether it ran sandboxed.
  const _EXEC_TOOLS = new Set(["run", "bg_run", "exec_code", "pytest", "terminal_start"]);
  function _execBadge(tool, args) {
    if (!_EXEC_TOOLS.has(tool)) return null;
    const exec = (args && args.execution) || "sandbox";
    const local = exec === "local";
    const b = el("span", "ts-exec" + (local ? " local" : ""),
                 local ? "(local)" : "(sandboxed)");
    b.title = local
      ? "unsandboxed host run (execution=local)"
      : "sandboxed run (execution=sandbox)";
    return b;
  }
  function _summarize(tool, args, statusText) {
    const sum = el("summary", "tool-sum");
    sum.appendChild(el("span", "ts-tool", tool || "tool"));
    const badge = _execBadge(tool, args);
    if (badge) sum.appendChild(badge);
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
    t.title = "model's current working context (last call's prompt + completion tokens)";
  }

  // ── composer footer: pending-changes keep/reject controls ─────────────────
  // The project workspace's uncommitted changes surface RIGHT HERE (not just
  // in Settings→Changes): a count chip + keep / reject / undo.
  async function refreshChangesPending() {
    const box = $("#changes-pending");
    if (!box || !state.project) { if (box) box.hidden = true; return; }
    let pending = [];
    try { pending = (await api(`/projects/${state.project.id}/pending`)) || []; }
    catch { box.hidden = true; return; }
    if (!pending.length) { box.hidden = true; return; }
    box.hidden = false;
    const n = pending.length;
    const count = $("#changes-pending-count");
    count.textContent = `${n} changed`;
    count.title = pending.map((c) => c.op + " " + c.path).join("\n");
    count.onclick = openDiff;  // click the count → changed files + diff
    // undo only makes sense if there is a keep to undo
    const undo = $("#changes-undo");
    if (undo) {
      let hist = [];
      try { hist = (await api(`/projects/${state.project.id}/history`)) || []; } catch { hist = []; }
      undo.hidden = !hist.length;
    }
  }
  function bindChangesPending() {
    const accept = $("#changes-keep");
    const reject = $("#changes-reject");
    const undo = $("#changes-undo");
    if (accept) accept.onclick = async () => {
      if (!state.project) return;
      const message = prompt("keep message", "carrier: keep changes");
      if (message == null) return;
      try {
        const r = await api(`/projects/${state.project.id}/accept`,
          { method: "POST", body: { message } });
        toast(`kept ✓ ${r.sha || ""}`);
        await refreshChangesPending();
      } catch (e) { toast(`keep failed: ${e.message}`); }
    };
    if (reject) reject.onclick = async () => {
      if (!state.project) return;
      if (!confirm("Reject ALL pending changes (restore the model's edits)?")) return;
      try {
        await api(`/projects/${state.project.id}/reject`, { method: "POST" });
        toast("rejected — changes restored");
        await refreshChangesPending();
      } catch (e) { toast(`reject failed: ${e.message}`); }
    };
    if (undo) undo.onclick = async () => {
      if (!state.project) return;
      if (!confirm("Undo the last keep (restore the pre-keep state)?")) return;
      try {
        const r = await api(`/projects/${state.project.id}/undo`, { method: "POST" });
        toast(`undone → ${r.sha || ""}`);
        await refreshChangesPending();
      } catch (e) { toast(`undo failed: ${e.message}`); }
    };
  }

  // ── diff modal: changed files → per-file unified diff ──────────────
  // Clicking the “N changed” count in the composer footer (or the same row in
  // Settings→Changes) opens this modal: a file list on the left, and the unified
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
    // carrier-tracked op → status letter badge (M=modified, A=added, D=deleted, R=renamed)
    const opMap = { write: "M", delete: "D", move: "R", create_dir: "A" };
    const s = opMap[c.op] || "M";
    const gcls = { M: "sm", A: "sa", D: "sd", R: "sr" };
    row.appendChild(el("span", "chg-status " + (gcls[s] || "sn"), s));
    const name = el("span", "diff-name", c.path); name.title = c.path;
    row.appendChild(name);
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
    let hist = [];
    try { hist = (await api(`/projects/${state.project.id}/history`)) || []; } catch { hist = []; }
    _syncDiffButtons(pending.length > 0, hist.length > 0);
    if (!pending.length) {
      list.appendChild(el("div", "muted", "clean — nothing pending"));
      view.innerHTML = ""; view.appendChild(el("div", "muted", "no changes to show"));
      return;
    }
    pending.forEach((c, i) => list.appendChild(_diffRow(c, i)));
    // Preselect a specific file (from Settings→Changes row click), else the first.
    const rows = [...list.querySelectorAll(".diff-row")];
    const target = preselectPath
      ? rows.find((r) => r.querySelector(".diff-name")?.textContent === preselectPath)
      : rows[0];
    if (target) target.click();
    else if (rows[0]) rows[0].click();
  }
  function closeDiff() { $("#diff-modal").hidden = true; }

  // keep/reject act on the pending set; undo needs a commit to reset to.
  // All three are only meaningful while there are pending file changes.
  function _syncDiffButtons(hasPending, hasHistory) {
    const k = $("#diff-keep"), r = $("#diff-reject"), u = $("#diff-undo");
    if (k) k.hidden = !hasPending;
    if (r) r.hidden = !hasPending;
    if (u) u.hidden = !(hasPending && hasHistory);
  }

  function bindDiff() {
    $("#diff-close").onclick = closeDiff;
    $("#diff-modal").onclick = (e) => { if (e.target === $("#diff-modal")) closeDiff(); };
    const act = (id, fn) => { const b = $(id); if (b) b.onclick = fn; };
    act("#diff-keep", async () => {
      if (!state.project) return;
      const message = prompt("keep message", "carrier: keep changes");
      if (message == null) return;
      try { const r = await api(`/projects/${state.project.id}/accept`, { method: "POST", body: { message } });
        toast(`kept ✓ ${r.sha || ""}`); await openDiff(); await refreshChangesPending(); }
      catch (e) { toast(`keep failed: ${e.message}`); }
    });
    act("#diff-reject", async () => {
      if (!state.project) return;
      if (!confirm("Reject ALL pending changes (restore the model's edits)?")) return;
      try { await api(`/projects/${state.project.id}/reject`, { method: "POST" });
        toast("rejected — changes restored"); await openDiff(); await refreshChangesPending(); }
      catch (e) { toast(`reject failed: ${e.message}`); }
    });
    act("#diff-undo", async () => {
      if (!state.project) return;
      if (!confirm("Undo the last keep (restore the pre-keep state)?")) return;
      try { const r = await api(`/projects/${state.project.id}/undo`, { method: "POST" });
        toast(`undone → ${r.sha || ""}`); await openDiff(); await refreshChangesPending(); }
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

  // Drag the right edge of the chats sidebar to resize it. The width is stored
  // as a CSS custom property on the layout so the grid reflows; persisted to
  // localStorage so it survives reloads.
  function bindSidebarResize() {
    const layout = $("#layout");
    const handle = $("#sidebar-resize");
    if (!layout || !handle) return;

    const MIN = 160, MAX = 560;
    const KEY = "carrier.sidebarW";

    // restore a saved width
    const saved = parseInt(localStorage.getItem(KEY), 10);
    if (saved >= MIN && saved <= MAX) layout.style.setProperty("--sidebar-w", saved + "px");

    let startX = 0, startW = 0;

    const onMove = (e) => {
      const w = Math.max(MIN, Math.min(MAX, startW + (e.clientX - startX)));
      layout.style.setProperty("--sidebar-w", w + "px");
    };
    const onUp = () => {
      document.removeEventListener("mousemove", onMove);
      document.removeEventListener("mouseup", onUp);
      handle.classList.remove("active");
      document.body.classList.remove("resizing");
      const cur = parseInt(getComputedStyle(layout).getPropertyValue("--sidebar-w"), 10);
      if (cur) localStorage.setItem(KEY, String(cur));
    };
    const onDown = (e) => {
      e.preventDefault();
      startX = e.clientX;
      const sidebar = layout.querySelector(".sidebar");
      startW = sidebar ? sidebar.getBoundingClientRect().width : 220;
      layout.classList.add("resizing");
      handle.classList.add("active");
      document.body.classList.add("resizing");
      document.addEventListener("mousemove", onMove);
      document.addEventListener("mouseup", onUp);
    };
    handle.addEventListener("mousedown", onDown);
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

  // Clear the run state for ONE chat (the one that just finished). Does NOT
  // touch the on-screen chat's UI unless it IS that chat — so finishing a run
  // in chat B never tears down the composer/progress of chat A you're viewing.
  function _finishChatRun(chatId) {
    if (!chatId) return;
    delete state.runs[chatId];
    delete state.workingLine[chatId];
    if (state.chat && state.chat.id === chatId) {
      state._openToolStep = null;
      hideProgress();
      stopReconcile();
    }
    _syncRunning();
    // The run for the chat you're viewing just ended — unlock the composer
    // (it was in "Steer" mode while running). Without this the input stays
    // hidden and the button keeps saying "Steer" even after the model is done.
    if (state.chat && state.chat.id === chatId) setComposerEnabled(true);
    if (state.project) refreshChatList();
    renderAgents();
  }

  // Reset the CURRENT chat's run (used when the run you're viewing ends).
  function resetRun() {
    if (state.chat) _finishChatRun(state.chat.id);
    else { state.running = false; state.session = null; setComposerEnabled(true); }
  }

  // ── active-agents panel (bottom-left) ─────────────────────────────────────
  // Shows every agent currently working, across all projects, with the project
  // name. For the chat whose model is active (the one we're viewing / that is
  // running), the row also shows the model's CURRENT working line (the latest
  // step it is on). The list is polled from /api/agents so it reflects runs in
  // OTHER projects too (not just the one selected in the top bar).
  let _agentsTimer = null;
  let _agentsCache = [];

  // Record the model's current working line for a chat (driven by onProgress).
  function setWorkingLine(chatId, text) {
    if (!chatId) return;
    state.workingLine[chatId] = text;
    renderAgents();
  }

  function renderAgents() {
    const box = $("#agents");
    const list = $("#agents-list");
    const count = $("#agents-count");
    if (!box || !list) return;
    const agents = _agentsCache;
    if (!agents.length) { box.hidden = true; return; }
    box.hidden = false;
    if (count) count.textContent = agents.length;
    list.innerHTML = "";
    agents.forEach((a) => {
      const li = el("li", "agent-row" + (a.paused ? " paused" : ""));
      li.appendChild(el("span", "a-spin"));
      const proj = el("span", "a-proj", a.project || a.project_id);
      li.appendChild(proj);
      // Which device is doing the work (the model backend's host).
      if (a.device) {
        const dev = el("span", "a-dev", a.device);
        dev.title = "device: " + a.device;
        li.appendChild(dev);
      }
      // The current working line is only shown for the chat whose model is
      // active — i.e. the one we are viewing and that is running.
      const line = (state.chat && a.chat_id === state.chat.id && state.running)
        ? state.workingLine[a.chat_id] : null;
      const st = el("span", "a-state", a.paused ? "paused" : (line || "working"));
      if (line) st.title = line;
      li.appendChild(st);

      li.title = (a.project || a.project_id)
        + (a.device ? " · " + a.device : "")
        + (line ? " — " + line : "");
      li.onclick = () => _jumpToAgent(a);
      list.appendChild(li);
    });
  }

  // ── todo list (main text area, collapsed by default) ─────────────────────
  // The current project's durable todo list, shown at the top of the main
  // area. Collapsed to a single "☑ done/total" bar by default; clicking it
  // expands the item list (and collapses again). Always reflects the live
  // list, whether or not an agent is currently running.
  function renderTodo() {
    const box = $("#todo");
    const toggle = $("#todo-toggle");
    const countEl = $("#todo-count");
    const listEl = $("#todo-list");
    if (!box || !toggle || !listEl) return;
    const pid = state.project ? state.project.id : null;
    const todo = pid ? state.todoCache[pid] : null;
    if (!todo || todo.count === 0) { box.hidden = true; return; }
    box.hidden = false;
    const expanded = !!state.todoExpanded["main:" + pid];
    toggle.setAttribute("aria-expanded", expanded ? "true" : "false");
    toggle.classList.toggle("open", expanded);
    const caret = toggle.querySelector(".todo-caret");
    if (caret) caret.textContent = expanded ? "▾" : "▸";
    if (countEl) countEl.textContent = todo.done + "/" + todo.count;
    listEl.hidden = !expanded;
    if (expanded) {
      listEl.innerHTML = "";
      todo.items.forEach((it) => {
        const li = el("li", "todo-item" + (it.done ? " done" : ""));
        li.appendChild(el("span", "todo-mark", it.done ? "✓" : "○"));
        li.appendChild(el("span", "todo-text", it.text));
        listEl.appendChild(li);
      });
    }
  }

  // Click an agent row: switch to its project + chat (if it's a web run).
  async function _jumpToAgent(a) {
    if (!a.project_id) return;
    if (state.project && state.project.id !== a.project_id) {
      await selectProject(a.project_id, a.chat_id || null);
    } else if (a.chat_id && (!state.chat || state.chat.id !== a.chat_id)) {
      await selectChat(a.chat_id);
    }
  }

  async function pollAgents() {
    try {
      const r = await api("/agents");
      _agentsCache = r.agents || [];
    } catch { _agentsCache = []; }
    // Refresh each active agent's project todo list (drives the collapsible
    // "☑ done/total" toggle in the working row). Also include the currently-
    // selected project so its list stays visible after the agent finishes.
    // Dedupe by project id so we only fetch once per project.
    const pids = [...new Set([
      ..._agentsCache.map((a) => a.project_id).filter(Boolean),
      state.project ? state.project.id : null,
    ].filter(Boolean))];
    await Promise.all(pids.map(async (pid) => {
      try { state.todoCache[pid] = await api(`/projects/${pid}/todolist`); }
      catch { /* no todo list yet — leave whatever we had */ }
    }));
    renderAgents();
    renderTodo();
  }

  function startAgentsPoll() {
    if (_agentsTimer) return;
    pollAgents();
    _agentsTimer = setInterval(pollAgents, 2000);
  }

  // ── reconcile a possibly-stuck "working…" state ────────────────────────────
  // The `result` event is delivered live over SSE. If the SSE connection drops
  // (network hiccup, reverse-proxy idle timeout, backgrounded tab) the browser
  // never sees it and stays stuck on "working…" forever — the run actually
  // finished server-side (the answer is persisted to the chat, which is why a
  // reload shows it). This reconciles against the server's authoritative state:
  // if we think a run is in flight but the server says it's done (and a result
  // was recorded after we started), apply that result and clear the state.
  let _reconcileTimer = null;
  async function reconcileRun() {
    if (!state.running || !state.project) return;
    // The session id is only known after /send returns; until then there is
    // nothing to reconcile (and applying a stale result would be wrong).
    if (!state.session) return;
    let st;
    try { st = await api(`/projects/${state.project.id}/state`); }
    catch { return; }
    // Check whether OUR specific session is still in flight (the `running`
    // list contains all live session ids, so this works even with concurrent
    // runs in different chats).
    if (st.running && st.running.includes(state.session)) return;
    const lr = st.last_result;
    if (!lr) return;                        // no recorded result (e.g. never ran)
    // Only apply a result that belongs to the run we're tracking (guards
    // against applying a stale result from a previous run).
    if (lr.session_id && lr.session_id !== state.session) return;
    // The run finished but we missed the live event — apply it now.
    onResult(lr);
  }
  function startReconcile() {
    if (_reconcileTimer) return;
    _reconcileTimer = setInterval(() => {
      if (state.running) reconcileRun();
    }, 4000);
  }
  function stopReconcile() {
    if (_reconcileTimer) { clearInterval(_reconcileTimer); _reconcileTimer = null; }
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
    // The run's chat is no longer working — drop its run + working line.
    // _finishChatRun only tears down the on-screen UI if the finished chat IS
    // the one you're viewing, so a run ending in another chat never locks or
    // unlocks the composer of the chat you're in.
    if (res.chat_id) _finishChatRun(res.chat_id);
    // Out-of-band "chat finished" ping (works even if the tab is in the
    // background). The in-page toast/result rendering below still happens.
    if (res.error) notifyBrowser("carrier — run error", String(res.error));
    else if (res.cancelled) notifyBrowser("carrier — run stopped", "");
    else notifyBrowser("carrier — chat finished",
      (res.final || "").replace(/\s+/g, " ").slice(0, 140));
    // A run finished for a DIFFERENT chat than the one on screen — don't dump
    // its final message into this thread. (When you (re)select that chat, its
    // live assistant_text is replayed, so nothing is lost.)
    if (res.chat_id && state.chat && res.chat_id !== state.chat.id) {
      if (state.chat) refreshChatList();
      return;
    }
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
      // The run is finished — offer a one-click copy on the last answer.
      _attachCopyBtn(_lastAssistantMsg());
      addActivity("✓", `done in ${fmtDur(res.duration)}`, "tool-done");
      // Collapse the finished run's inline tool-call chain into a single
      // summary row ("Completed N steps in X [+adds −dels]") and place it
      // before the just-added final message. Best-effort (never blocks the
      // result rendering if the stats fetch fails).
      state._runEnd = state._runEnd || Date.now();
      _statsForChain().then((s) => collapseChain(s)).catch(() => {});
    }
    if (state.chat) refreshChatList();
    refreshChangesPending();   // the run may have left uncommitted changes
  }

  // ── thread rendering ──────────────────────────────────────────────────────
  function addMessage(role, text) {
    const wrap = el("div", "msg " + role);
    wrap.appendChild(el("div", "msg-who", role === "user" ? "you" : "carrier"));
    const body = el("div", "msg-body");
    if (role === "assistant") { body.innerHTML = renderMarkdown(text); wrap._rawMd = text; }
    else body.textContent = text;
    wrap.appendChild(body);
    const thread = $("#thread");
    const wasNear = _isNearBottom(thread);
    thread.appendChild(wrap);
    if (wasNear) thread.scrollTop = thread.scrollHeight;
    return wrap;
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
        // a final answer. A finished turn's chain is shown COLLAPSED into a
        // single summary row (matches the live "on finish" collapse).
        let steps = Array.isArray(t.steps) ? t.steps : [];
        if (steps.length) {
          const frag = document.createDocumentFragment();
          steps.forEach((s) => frag.appendChild(_stepNode(s)));
          const stepsEls = Array.from(frag.children);
          appendThread(_chainWrap(stepsEls, null));
        }
        // Loop-avoidance evidence (which model cycled, the repeated text, the
        // resolution). Rendered BEFORE the prose so it reads in order: the loop
        // happened, then carrier's recovery/prose followed. This is what makes
        // it survive a chat switch.
        if (t.loop && (Array.isArray(t.loop.attempts) ? t.loop.attempts.length : true)) {
          addLoopBlock(t.loop, Array.isArray(t.content) ? null : t.content);
        }
        if ((t.content || "").trim()) addMessage("assistant", t.content);
      } else {
        // user turn: text + any pasted images (content may be a multimodal list)
        const parts = Array.isArray(t.content) ? t.content : null;
        const text = parts
          ? parts.filter((p) => p.type === "text").map((p) => p.text).join("")
          : (t.content || "");
        const wrap = addMessage(t.role, text);
        if (parts) {
          const imgs = parts.filter((p) => p.type === "image_url");
          if (imgs.length) {
            const box = el("div", "att-strip");
            imgs.forEach((p) => { const i = new Image(); i.src = (p.image_url || {}).url; box.appendChild(i); });
            (wrap.querySelector(".msg-body") || wrap).appendChild(box);
          }
        }
      }
    });
  }

  // One persisted tool-step as a <details> node (shared by renderSteps and
  // the chain-collapser) — same shape the live run produced.
  function _stepNode(s) {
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
    return det;
  }
  // Wrap an array of tool-step nodes in a single collapsible summary row.
  function _chainWrap(stepNodes, stats) {
    const wrap = el("details", "tool-chain run-step");
    wrap.dataset.collapsed = "1";
    const sum = el("summary", "ts-sum");
    sum.appendChild(el("span", "ts-icon", "▣"));
    const s = stats || { steps: stepNodes.length, dur: null, additions: 0, deletions: 0 };
    const verb = s.steps === 1 ? "step" : "steps";
    const dur = (s.dur && s.dur > 0) ? ` in ${fmtDur(s.dur)}` : "";
    sum.appendChild(el("span", "ts-label", `Completed ${s.steps} ${verb}${dur}`));
    if (s.additions || s.deletions) {
      const st = el("span", "ts-stats");
      st.appendChild(el("i", "ts-add", `+${s.additions}`));
      st.appendChild(el("i", "ts-del", `−${s.deletions}`));
      sum.appendChild(st);
    }
    wrap.appendChild(sum);
    stepNodes.forEach((n) => { n.open = false; wrap.appendChild(n); });
    wrap.open = false;  // collapsed by default on replay; click to expand
    return wrap;
  }
  // Render a persisted turn's tool-call steps (from `chats.append(steps=...)`)
  // as the same collapsible rows the live run produced.
  function renderSteps(steps) {
    steps.forEach((s) => appendThread(_stepNode(s)));
  }

  // ── image attachments (paste / drop / pick) ──────────────────────────────
  // Pasted images are resized (longest side ≤ 1536) to keep the request
  // payload small, then stored as a base64 data-URL (OpenAI-compatible vision
  // format). The backend forwards them to the LLM as image_url parts and
  // persists them into the chat so the picture survives a reload.
  const _MAX_IMG_DIM = 1536;
  let _images = [];  // [{url, name}]

  function _fileToDataURL(file) {
    return new Promise((resolve, reject) => {
      const r = new FileReader();
      r.onload = () => resolve(r.result);
      r.onerror = () => reject(r.error || new Error("read failed"));
      r.readAsDataURL(file);
    });
  }
  function _resizeImg(url, maxDim = _MAX_IMG_DIM) {
    return new Promise((resolve) => {
      const img = new Image();
      img.onload = () => {
        const w = img.naturalWidth, h = img.naturalHeight;
        const scale = Math.min(1, maxDim / Math.max(w, h));
        if (scale === 1) { resolve(url); return; }
        const c = document.createElement("canvas");
        c.width = Math.max(1, Math.round(w * scale));
        c.height = Math.max(1, Math.round(h * scale));
        c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
        resolve(c.toDataURL("image/jpeg", 0.85));
      };
      img.onerror = () => resolve(url);  // keep original if it can't be decoded
      img.src = url;
    });
  }
  async function addImage(file) {
    if (!file || !/^image\//.test(file.type)) { toast("only images can be attached"); return; }
    try {
      const raw = await _fileToDataURL(file);
      const url = await _resizeImg(raw);
      _images.push({ url, name: file.name || "image" });
      _renderAttachments();
    } catch (e) { toast(`attach failed: ${e.message}`); }
  }
  function removeImage(i) {
    _images.splice(i, 1);
    _renderAttachments();
  }
  function _renderAttachments() {
    const box = $("#composer-attachments");
    if (!box) return;
    box.innerHTML = "";
    if (!_images.length) { box.hidden = true; return; }
    box.hidden = false;
    _images.forEach((im, i) => {
      const chip = el("div", "att-chip");
      const img = new Image();
      img.src = im.url; img.alt = im.name || "image";
      chip.appendChild(img);
      const rm = el("button", "att-remove", "✕");
      rm.type = "button";
      rm.title = "remove image";
      rm.onclick = () => removeImage(i);
      chip.appendChild(rm);
      box.appendChild(chip);
    });
  }
  function resetImages() { _images = []; _renderAttachments(); }

  // ── image lightbox: click any attached image (composer chip or in-thread)
  // to view it full-size. Delegated so it works for images rendered before
  // and after this binds (replays, new messages). ──
  function openLightbox(src) {
    const lb = $("#lightbox");
    const img = $("#lightbox-img");
    if (!lb || !img || !src) return;
    img.src = src;
    lb.hidden = false;
  }
  function closeLightbox() {
    const lb = $("#lightbox");
    if (lb) lb.hidden = true;
  }
  function bindLightbox() {
    // any attached image, wherever it lives in the DOM
    document.addEventListener("click", (e) => {
      const t = e.target;
      if (t && t.tagName === "IMG" &&
          (t.closest(".att-strip") || t.closest(".att-chip"))) {
        e.preventDefault();
        openLightbox(t.currentSrc || t.src);
      }
    });
    const lb = $("#lightbox");
    if (lb) lb.addEventListener("click", (e) => { if (e.target === lb) closeLightbox(); });
    const close = $("#lightbox-close");
    if (close) close.addEventListener("click", closeLightbox);
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeLightbox(); });
  }

  // ── copy: "copy last response" + multi-message selection ─────────────────
  // Text is natively selectable in the thread (drag to select, Ctrl/Cmd+C).
  // The thinking / tool-call / loop blocks are marked user-select:none in CSS,
  // so a native drag-selection only grabs the prose — never the tool calls.
  //   • "copy last"  → copies the most recent assistant message (text only).
  //   • per-message  → a small "copy" button under each finished answer.
  function _copyText(text) {
    if (!text) { toast("nothing to copy"); return; }
    const done = () => toast("copied " + text.length.toLocaleString() + " chars");
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done).catch(() => _copyFallback(text, done));
    } else _copyFallback(text, done);
  }
  function _copyFallback(text, done) {
    const ta = document.createElement("textarea");
    ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); done(); }
    catch { toast("copy failed — select manually"); }
    document.body.removeChild(ta);
  }

  // The last assistant message node in the thread (or null).
  function _lastAssistantMsg() {
    const msgs = Array.from(document.querySelectorAll("#thread .msg.assistant"));
    return msgs.length ? msgs[msgs.length - 1] : null;
  }
  // Rendered plain text of a message (its .msg-body prose — no tool calls).
  function _msgText(msgNode) {
    const body = msgNode && msgNode.querySelector(".msg-body");
    return body ? body.innerText.trim() : "";
  }
  // Original markdown of a message (stored on the node), falling back to text.
  function _msgMd(msgNode) {
    return (msgNode && msgNode._rawMd) ? msgNode._rawMd : _msgText(msgNode);
  }

  // Attach "copy text" + "copy md" buttons to a single assistant message.
  //   • copy text → the rendered prose (.msg-body innerText)
  //   • copy md   → the original markdown source (msgNode._rawMd)
  // Idempotent: re-attaching to the same node is a no-op.
  function _attachCopyBtn(msgNode) {
    if (!msgNode || msgNode.querySelector(".msg-copy")) return;
    const bar = el("div", "msg-copy");
    const bt = el("button", "ghost", "copy text");
    bt.type = "button";
    bt.title = "Copy this message as plain text";
    bt.onclick = (e) => { e.stopPropagation(); _copyText(_msgText(msgNode)); };
    const bm = el("button", "ghost", "copy md");
    bm.type = "button";
    bm.title = "Copy this message as the original markdown";
    bm.onclick = (e) => { e.stopPropagation(); _copyText(_msgMd(msgNode)); };
    bar.appendChild(bt); bar.appendChild(bm);
    msgNode.appendChild(bar);
  }

  function bindCopy() {
    const last = $("#copy-last");
    if (last) {
      last.onclick = () => {
        const m = _lastAssistantMsg();
        if (!m) { toast("nothing to copy"); return; }
        _copyText(_msgMd(m));   // "copy last" → original markdown
      };
    }
  }

  // ── completed tool-call chain collapse ───────────────────────────────────
  // Fold the run's inline tool-step rows into a single collapsible summary
  // ("Completed N steps in X [+adds −dels]"), preserving thinking blocks,
  // live text, and progress lines in their original order. Used on result and
  // by the manual "collapse" button.
  function _statsForChain() {
    if (!state.project) return null;
    const t0 = state._runStart || null;
    const t1 = state._runEnd || Date.now();
    // Only count steps NOT already inside a .tool-chain wrapper (previous turns).
    const steps = Array.from(document.querySelectorAll("#thread .tool-step"))
      .filter(s => !s.closest(".tool-chain")).length;
    const dur = (t0 && t1) ? (t1 - t0) / 1000 : null;
    return api(`/projects/${state.project.id}/diff-stats`)
      .then((s) => ({ steps, dur, ...s }))
      .catch(() => ({ steps, dur, additions: 0, deletions: 0 }));
  }
  function collapseChain(stats) {
    const thread = $("#thread");
    if (!thread) return;
    // Only collapse steps NOT already inside a .tool-chain wrapper (previous turns).
    const steps = Array.from(thread.querySelectorAll(".tool-step"))
      .filter(s => !s.closest(".tool-chain"));
    if (!steps.length) return;
    const expandOpen = steps.some((s) => s.open);
    const wasNear = _isNearBottom(thread);
    // Position the wrapper where the last step's successor was (so the final
    // message — which usually follows the steps — stays after the wrapper).
    let anchor = null;
    for (let i = steps.length - 1; i >= 0; i--) {
      const n = steps[i].nextElementSibling;
      if (n && !n.classList.contains("tool-step")) { anchor = n; break; }
    }
    // Build the wrapper (moves the steps in, detaching them from the thread).
    const wrap = _chainWrap(steps, stats);
    wrap.open = expandOpen;
    thread.insertBefore(wrap, anchor);
    if (wasNear) thread.scrollTop = thread.scrollHeight;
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
    // Remember where we were in the chat we're leaving (project switch).
    if (state.chat) _saveScrollForCurrent();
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
    refreshChangesPending();       // footer keep/reject chip for this project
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
    _restoreScrollFor(state.chat);
    _updateJumpLatest();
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
    // Scope the "active run" lookup to THIS chat (the server keys runs per
    // chat). Without this, the project's most-recent-run slot points at the
    // newest chat's run and switching back to an older chat that still has a
    // run in flight reported "nothing in flight" — dropping that chat's live
    // steps. Passing chat_id fixes the "chat A's steps disappeared" bug.
    const _cid = state.chat ? `?chat_id=${encodeURIComponent(state.chat.id)}` : "";
    try { st = await api(`/projects/${state.project.id}/state${_cid}`); } catch { return; }
    if (st.session) {
      // Only re-attach if this run belongs to the chat we're viewing. (When a
      // run is active in a *different* chat, stay idle here — selectChat on
      // that chat will replay its own progress.) st.chat may be absent on an
      // older server; fall back to re-attaching (reload path, chat == active).
      if (st.chat && state.chat && st.chat !== state.chat.id) return;
      // Register the run for THIS chat (per-chat tracking) so the composer,
      // steer, and reconcile all key off the chat we're viewing.
      if (state.chat) _setRun(state.chat.id, st.session);
      startReconcile();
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
      // Nothing in flight for THIS chat — clear any stale client-side run
      // tracking and enable the composer. (Previously guarded by
      // `if (!state.session)`, but state.session was stale after a chat
      // switch — it still held the previous chat's session id, so the guard
      // was false and the composer stayed locked in "Steer" even though this
      // chat is idle.)
      if (state.chat) _clearRun(state.chat.id);
      setComposerEnabled(true);
      hideProgress();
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
      const num = c.num != null ? c.num : "";
      const title = c.title || `chat ${num}`;
      li.appendChild(el("span", "chat-num", num));
      li.appendChild(el("span", "chat-title", title));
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
    // Remember where we were in the chat we're leaving (if any).
    if (state.chat && state.chat.id !== id) _saveScrollForCurrent();
    const chat = await api(`/projects/${state.project.id}/chats/${id}`);
    state.chat = chat;
    renderChat(chat);
    _restoreScrollFor(chat);
    _updateJumpLatest();
    // Per-chat run state: only THIS chat's in-flight run (if any) drives the
    // composer / progress panel. A run in a DIFFERENT chat must not lock this
    // chat's composer — you can still write into it. Ask the SERVER (scoped to
    // this chat) whether a run is in flight rather than trusting state.runs —
    // the client may have lost track of this chat's run while it was in
    // another chat. restoreActiveRun no-ops the UI when there's no run here,
    // so it is always safe to call.
    await restoreActiveRun();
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
    requestNotifyPermission();   // ask once (user gesture) so we can ping on finish
    // Per-chat guard: only block if THIS chat already has a run in flight.
    // A run in a different chat must NOT prevent sending here.
    if (state.chat && state.runs[state.chat.id]) {
      toast("a run is already in flight in this chat"); return;
    }
    if (!state.chat) {
      const { chat_id } = await api(`/projects/${state.project.id}/chats`,
                                    { method: "POST", body: { title: "" } });
      state.chat = await api(`/projects/${state.project.id}/chats/${chat_id}`);
      await refreshChatList();
    }
    const chatId = state.chat.id;
    // Clear the input now that the message is captured (the text is already in
    // `text` and rendered into the thread). Without this the sent message
    // lingers in the box and reappears when the run finishes.
    $("#composer-input").value = "";
    // show the user's message WITH any attached images
    const wrap = addMessage("user", text);
    if (_images.length) {
      const box = el("div", "att-strip");
      _images.forEach((im) => { const i = new Image(); i.src = im.url; box.appendChild(i); });
      (wrap.querySelector(".msg-body") || wrap).appendChild(box);
    }
    // Mark this chat as having a pending run (session_id not yet known).
    _setRun(chatId, "__pending__");
    setComposerEnabled(false);
    state._runStart = Date.now();
    state._runEnd = null;
    startReconcile();
    showProgress();
    resetProgressLines();
    setPausedUI(false);
    const modePick = $("#mode-pick");
    const mode = modePick ? modePick.value.trim() : "";
    try {
      const { session_id, chat_id } = await api(
        `/projects/${state.project.id}/send`,
        { method: "POST", body: { text, chat_id: chatId,
                                 mode: mode || null,
                                 images: _images.map((x) => x.url) } });
      resetImages();
      // Replace the pending marker with the real session id.
      _setRun(chat_id, session_id);
      state.chat.id = chat_id;
    } catch (e) {
      _clearRun(chatId);
      setComposerEnabled(true);
      hideProgress();
      toast(`send failed: ${e.message}`);
    }
  }

  function setComposerEnabled(on) {
    const steer = $("#composer-steer");
    const input = $("#composer-input");
    if (!on) {
      // Switch to "steer" mode. PRESERVE any text the user has typed in the
      // normal input (don't wipe it) — it is restored when the run finishes.
      input.disabled = true;
      input.hidden = true;
      steer.hidden = false;
      steer.focus();
    } else {
      // Back to normal mode. If the user typed a steer message while the model
      // was running, carry it into the normal input so it isn't lost when the
      // run finishes (previously `steer.value = ""` wiped it).
      const pending = steer.value.trim();
      steer.hidden = true;
      steer.value = "";
      input.disabled = false;
      input.hidden = false;
      if (pending && !input.value.trim()) input.value = pending;
      input.focus();
    }
    // The send button stays ENABLED in both modes: in steer mode it sends the
    // steer (the form's onsubmit routes to steer() while running), in normal
    // mode it sends the message. Disabling it here was what made "Steer"
    // unclickable while the model worked.
    $("#composer-send").disabled = false;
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
      case "loop_autoavoid": return ["🔁", `auto-avoid — retried ${ev.model || "same model"} to break the loop`, "loop"];
      case "loop_degenerate": return ["⚠", "degenerated into a loop — stopped", "loop-bad"];
      case "loop_recover":   return ["🔁", `auto-recovery (retry ${ev.strike || 1}, ${ev.model || "same model"})`, "loop"];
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
  const SETTINGS_TABS = ["projects", "changes", "devices", "tokens", "doctor", "service"];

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
    const fn = { projects: renderProjects, changes: renderChanges, devices: renderDevices,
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
      // Left column: name + meta (flex:1, min-width:0 so the long path wraps
      // onto its own line instead of squeezing the controls into a sliver).
      const main = el("div", "lr-main");
      main.appendChild(el("span", "lr-name", p.name));
      const remoteTag = (p.remote && p.remote.enabled && p.remote.host)
        ? `  ·  🌐 remote: ${p.remote.user ? p.remote.user + "@" : ""}${p.remote.host}` : "";
      main.appendChild(el("span", "lr-meta", `${p.id}  ·  ${p.workspace}  ·  evidence=${p.evidence_mcp}${remoteTag}`));
      row.appendChild(main);
      // Right column: the per-project controls (kept on one line, no flex:1).
      const actions = el("div", "lr-actions");
      // Default mode selector (directed / semi-auto / autonomous / ...).
      const MODES = [["directed", "directed"], ["semi-auto", "semi-auto"],
                     ["autonomous", "autonomous"], ["cautious", "cautious"],
                     ["proactive", "proactive"], ["auto-propose", "auto-propose"]];
      const modeSel = el("select", "finput lr-mode");
      MODES.forEach(([v, l]) => { const o = el("option", null, l); o.value = v; modeSel.appendChild(o); });
      modeSel.value = p.mode_default || "semi-auto";
      modeSel.title = "Default run mode for this project.";
      modeSel.onchange = async (e) => {
        e.stopPropagation();
        try {
          const updated = await api(`/projects/${p.id}`,
            { method: "PATCH", body: { mode_default: modeSel.value }});
          p.mode_default = updated.mode_default;
          toast(`mode set to ${updated.mode_default} for ${p.name}`);
        } catch (e2) { toast(`mode change failed: ${e2.message}`); }
      };
      actions.appendChild(modeSel);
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
      actions.appendChild(sb);
      // Device-constraints editor (which devices may serve this project).
      const consBtn = actBtn("device constraints", "ghost", () => openDeviceConstraints(p, body));
      actions.appendChild(consBtn);
      // Remote (SSH) endpoint — when set, the agent works on the remote host.
      const remoteOn = !!(p.remote && p.remote.enabled && p.remote.host);
      const remoteBtn = actBtn(remoteOn ? `remote: ${p.remote.host}` : "remote (ssh)",
        remoteOn ? "ghost on" : "ghost", () => openRemoteConfig(p, body));
      remoteBtn.title = remoteOn
        ? "This project works on a remote host over SSH. Click to edit."
        : "Configure a remote SSH host — the agent's file + command tools then operate there.";
      actions.appendChild(remoteBtn);
      const del = actBtn("delete", "danger", async () => {
        if (!confirm(`Deregister project "${p.name}"? (workspace stays on disk)`)) return;
        try {
          await api(`/projects/${p.id}`, { method: "DELETE" });
          toast("project deleted");
          await loadProjects();
          renderSettingsTab("projects");
        } catch (e) { toast(`delete failed: ${e.message}`); }
      });
      actions.appendChild(del);
      row.appendChild(actions);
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

  // -- device constraints (which devices may serve a project) ---------------
  function openDeviceConstraints(p, body) {
    const old = body.querySelector("#devcons-form");
    if (old) { old.remove(); return; }
    const c = p.device_constraints || {};
    const form = el("form", "settings-form");
    form.id = "devcons-form";
    form.appendChild(el("h4", null, `Device constraints — ${p.name}`));
    form.appendChild(el("div", "muted",
      "A device must satisfy ALL of these to serve this project's model. " +
      "Leave a field blank to remove that constraint."));

    const sel = (id, opts, val) => selectInput(id, opts, val || "");
    form.appendChild(field("min speed",
      sel("dc-min-speed", [["", "(any)"], ["slow", "slow"], ["normal", "normal"], ["fast", "fast"]], c.min_speed)));
    form.appendChild(field("max cost",
      sel("dc-max-cost", [["", "(any)"], ["none", "none"], ["low", "low"], ["medium", "medium"], ["high", "high"]], c.max_cost)));
    form.appendChild(field("min privacy",
      sel("dc-min-privacy", [["", "(any)"], ["safe", "safe"], ["normal", "normal"], ["risky", "risky"], ["public", "public"]], c.min_privacy)));
    form.appendChild(field("max privacy",
      sel("dc-max-privacy", [["", "(any)"], ["safe", "safe"], ["normal", "normal"], ["risky", "risky"], ["public", "public"]], c.max_privacy)));
    form.appendChild(field("region", textInput("dc-region", c.region || "", "eu / us / …")));
    form.appendChild(field("min gpu",
      sel("dc-min-gpu", [["", "(any)"], ["none", "none"], ["shared", "shared"], ["dedicated", "dedicated"]], c.min_gpu)));
    form.appendChild(field("require tags (comma-sep)",
      textInput("dc-require-tags", (c.require_tags || []).join(", "), "gpu, on-prem")));
    form.appendChild(field("forbid tags (comma-sep)",
      textInput("dc-forbid-tags", (c.forbid_tags || []).join(", "), "cloud")));

    const readCons = () => {
      const split = (id) => $(id).value.split(",").map(s => s.trim()).filter(Boolean);
      const out = {};
      const set = (k, v) => { if (v) out[k] = v; };
      set("min_speed", $("#dc-min-speed").value);
      set("max_cost", $("#dc-max-cost").value);
      set("min_privacy", $("#dc-min-privacy").value);
      set("max_privacy", $("#dc-max-privacy").value);
      set("region", $("#dc-region").value.trim());
      set("min_gpu", $("#dc-min-gpu").value);
      const req = split("#dc-require-tags"); if (req.length) out.require_tags = req;
      const forb = split("#dc-forbid-tags"); if (forb.length) out.forbid_tags = forb;
      return out;
    };

    const preview = el("div", "devcons-preview muted");
    const doPreview = async () => {
      try {
        const r = await api("/devices/check", { method: "POST", body: { constraints: readCons() }});
        preview.textContent = `${r.matching.length} of ${r.devices.length} devices eligible` +
          (r.matching.length ? `: ${r.matching.join(", ")}` : " — no device matches");
      } catch (e) { preview.textContent = "preview failed: " + e.message; }
    };

    form.appendChild(btnRow(
      actBtn("Preview match", "ghost", doPreview),
      actBtn("Save", "primary", async (e) => {
        e.preventDefault();
        try {
          const updated = await api(`/projects/${p.id}`,
            { method: "PATCH", body: { device_constraints: readCons() }});
          p.device_constraints = updated.device_constraints || {};
          toast(`saved device constraints for ${p.name}`);
          form.remove();
          renderSettingsTab("projects");
        } catch (e2) { toast(`save failed: ${e2.message}`); }
      }),
      actBtn("Cancel", "ghost", () => form.remove()),
    ));
    body.insertBefore(form, body.querySelector(".settings-form"));
    form.scrollIntoView({ behavior: "smooth", block: "center" });
  }

  // -- remote (SSH) endpoint -------------------------------------------------
  function openRemoteConfig(p, body) {
    const old = body.querySelector("#remote-form");
    if (old) { old.remove(); return; }
    const r = p.remote || {};
    const form = el("form", "settings-form");
    form.id = "remote-form";
    form.appendChild(el("h4", null, `Remote (SSH) — ${p.name}`));
    form.appendChild(el("div", "muted",
      "When enabled, the agent's file tools (read/write/list) and command tools " +
      "(run, exec_code, pytest, git) operate on the REMOTE host over SSH instead " +
      "of the local workspace. Auth is key-based (ssh-agent / ~/.ssh/config) — " +
      "no password is stored. Every remote op is grant-gated (ask-once-then-allow)."));

    const en = el("input", "finput"); en.type = "checkbox"; en.id = "rm-enabled";
    en.checked = !!r.enabled;
    form.appendChild(field("enable remote", en));
    form.appendChild(field("host", textInput("rm-host", r.host || "", "example.com  (or an ssh-config alias)")));
    form.appendChild(field("port", textInput("rm-port", String(r.port || 22), "22")));
    form.appendChild(field("user", textInput("rm-user", r.user || "", "io")));
    form.appendChild(field("remote workspace", textInput("rm-ws", r.remote_workspace || "", "/home/io/myproject")));
    form.appendChild(field("ssh-config alias (optional)", textInput("rm-alias", r.ssh_config || "", "a Host block in ~/.ssh/config")));
    form.appendChild(field("identity file (optional)", textInput("rm-key", r.identity_file || "", "~/.ssh/id_ed25519")));
    form.appendChild(field("timeout (s)", textInput("rm-timeout", String(r.timeout || 30), "30")));

    const readRemote = () => ({
      enabled: $("#rm-enabled").checked,
      host: $("#rm-host").value.trim(),
      port: parseInt($("#rm-port").value || "22", 10),
      user: $("#rm-user").value.trim(),
      remote_workspace: $("#rm-ws").value.trim(),
      ssh_config: $("#rm-alias").value.trim(),
      identity_file: $("#rm-key").value.trim(),
      timeout: parseInt($("#rm-timeout").value || "30", 10),
    });

    const status = el("div", "remote-status muted");
    const doTest = async () => {
      // Save first so the test uses the current values, then ping.
      try {
        await api(`/projects/${p.id}`, { method: "PATCH", body: { remote: readRemote() }});
        status.textContent = "testing connection…";
        const res = await api(`/projects/${p.id}/remote/test`, { method: "POST" });
        status.textContent = res.ok
          ? `✓ connected to ${res.target}`
          : `✗ ${res.error || "connection failed"}`;
        status.className = "remote-status " + (res.ok ? "ok" : "err");
      } catch (e) { status.textContent = "test failed: " + e.message; }
    };

    form.appendChild(btnRow(
      actBtn("Test connection", "ghost", doTest),
      actBtn("Save", "primary", async (e) => {
        e.preventDefault();
        const rr = readRemote();
        if (rr.enabled && !rr.host) { toast("host is required when remote is enabled"); return; }
        try {
          const updated = await api(`/projects/${p.id}`, { method: "PATCH", body: { remote: rr }});
          p.remote = updated.remote || {};
          toast(`remote ${p.remote && p.remote.enabled ? "enabled" : "disabled"} for ${p.name}`);
          form.remove();
          renderSettingsTab("projects");
        } catch (e2) { toast(`save failed: ${e2.message}`); }
      }),
      actBtn("Cancel", "ghost", () => form.remove()),
    ));
    body.insertBefore(form, body.querySelector(".settings-form"));
    form.scrollIntoView({ behavior: "smooth", block: "center" });
  }

  // -- changes (carrier-tracked keep/reject/undo) ----------------------------
  async function renderChanges(body) {
    body.innerHTML = "";
    if (!state.project) {
      body.appendChild(el("div", "muted", "select a project first (top bar)"));
      return;
    }
    const pid = state.project.id;
    body.appendChild(el("h4", null, `Changes — ${state.project.name}`));

    const [pending, history] = await Promise.all([
      api(`/projects/${pid}/pending`).catch(() => []),
      api(`/projects/${pid}/history?limit=10`).catch(() => []),
    ]);

    const pb = el("div", "list-block");
    pb.appendChild(el("h4", null, `pending changes (${pending.length})`));
    if (!pending.length) pb.appendChild(el("div", "muted", "clean — nothing to keep"));
    const opMap = { write: "M", delete: "D", move: "R", create_dir: "A" };
    const gcls = { M: "sm", A: "sa", D: "sd", R: "sr" };
    pending.forEach((c) => {
      const row = el("div", "list-row click", null);
      row.style.cursor = "pointer";
      row.title = "view diff";
      const s = opMap[c.op] || "M";
      row.appendChild(el("span", "chg-status" + (gcls[s] ? " " + gcls[s] : ""), s));
      row.appendChild(el("span", "lr-meta", c.path));
      row.onclick = () => openDiff(c.path);
      pb.appendChild(row);
    });
    body.appendChild(pb);

    if (pending.length) {
      const acceptForm = el("div", "inline-form");
      const msg = textInput("changes-msg", "carrier: accept changes");
      acceptForm.appendChild(msg);
      acceptForm.appendChild(actBtn("keep", "primary", async () => {
        try { const r = await api(`/projects/${pid}/accept`, { method: "POST",
          body: { message: msg.value } }); toast(`kept ${r.sha || ""}`); renderChanges(body); }
        catch (e) { toast(`accept failed: ${e.message}`); }
      }));
      acceptForm.appendChild(actBtn("reject", "danger", async () => {
        if (!confirm("Reject all pending changes (restore the model's edits)?")) return;
        try { await api(`/projects/${pid}/reject`, { method: "POST" }); toast("rejected"); renderChanges(body); }
        catch (e) { toast(`reject failed: ${e.message}`); }
      }));
      acceptForm.appendChild(actBtn("undo last", async () => {
        try { const r = await api(`/projects/${pid}/undo`, { method: "POST" });
          toast(`undone -> ${r.sha || ""}`); renderChanges(body); }
        catch (e) { toast(`undo failed: ${e.message}`); }
      }));
      body.appendChild(acceptForm);
    }

    const hb = el("div", "list-block");
    hb.appendChild(el("h4", null, `history (${history.length})`));
    history.forEach((c) => {
      const row = el("div", "list-row");
      row.appendChild(el("span", "chg-id", c.id));
      const when = c.timestamp
        ? new Date(c.timestamp * 1000).toLocaleString() : "";
      row.appendChild(el("span", "lr-meta", `${when}  ${c.message}`));
      hb.appendChild(row);
    });
    body.appendChild(hb);
  }

  // -- devices --------------------------------------------------------------
  function devStatusPill(status) {
    const p = el("span", "dev-pill " + (status === "online" ? "on" : "off"));
    p.textContent = status === "online" ? "● online" : "○ offline";
    return p;
  }

  async function renderDevices(body) {
    body.innerHTML = "";
    let devices, loadErr;
    try {
      devices = await api("/devices");
    } catch (e) {
      devices = [];
      loadErr = e.message || String(e);
    }
    const list = el("div", "list-block");
    list.appendChild(el("h4", null, `Devices (${devices.length})`));
    if (loadErr) {
      list.appendChild(el("div", "dev-warn",
        "⚠ could not load devices: " + loadErr + " — the list below may be empty."));
    }
    devices.forEach((d) => {
      const row = el("div", "list-row dev-row");
      const left = el("div", "dev-left");
      const top = el("div", "dev-top");
      top.appendChild(el("span", "lr-name", d.id));
      const meta = el("span", "lr-meta",
        `  ·  models=${(d.models || []).join(",") || "—"}  ·  kv=${d.kv_backend}  ·  parallel=${d.parallel ?? 1}`);
      top.appendChild(meta);
      left.appendChild(top);
      // tag chips: speed / cost / privacy / region / gpu + free-form tags
      const chips = el("div", "dev-tags");
      const tagChip = (label, cls) => {
        const c = el("span", "tag-chip " + (cls || ""));
        c.textContent = label;
        chips.appendChild(c);
      };
      if (d.speed) tagChip("⚡" + d.speed, "tag-speed");
      if (d.cost) tagChip("$" + d.cost, "tag-cost");
      if (d.privacy) tagChip("🔒" + d.privacy, "tag-privacy");
      if (d.region) tagChip("📍" + d.region, "tag-region");
      if (d.gpu && d.gpu !== "none") tagChip("🎮" + d.gpu, "tag-gpu");
      (d.tags || []).forEach((t) => tagChip(t, "tag-free"));
      if (chips.childNodes.length) left.appendChild(chips);
      if (d.warning) {
        left.appendChild(el("div", "dev-warn", "⚠ " + d.warning));
      }
      row.appendChild(left);
      const right = el("div", "dev-right");
      right.appendChild(devStatusPill(d.status));
      right.appendChild(actBtn("probe", "ghost", async () => {
        toast(`probing ${d.id}…`);
        try {
          const r = await api(`/devices/${encodeURIComponent(d.id)}/probe`, { method: "POST" });
          toast(`${d.id}: ${r.device.status}`);
          renderDevices(body);
        } catch (e) { toast(`probe failed: ${e.message}`); }
      }));
      right.appendChild(actBtn("edit", "ghost", () => openDeviceEdit(d, body)));
      right.appendChild(actBtn("delete", "ghost danger", async () => {
        if (!confirm(`Delete device ${d.id}?`)) return;
        try {
          await api(`/devices/${encodeURIComponent(d.id)}`, { method: "DELETE" });
          toast(`deleted ${d.id}`);
          renderDevices(body);
        } catch (e) { toast(`delete failed: ${e.message}`); }
      }));
      row.appendChild(right);
      list.appendChild(row);
    });
    body.appendChild(list);

    const form = el("form", "settings-form");
    form.appendChild(el("h4", null, "Register device"));
    form.appendChild(field("id", textInput("dev-id", "", "llm-host")));
    form.appendChild(field("address", textInput("dev-addr", "", "host:port")));
    form.appendChild(field("models (comma-sep)", textInput("dev-models", "", "qwen3.8:27b")));
    form.appendChild(field("kv backend",
      selectInput("dev-kv", [["none", "none"], ["llama-server", "llama-server"],
                            ["context-snapshot", "context-snapshot"]], "none")));
    form.appendChild(field("parallel (concurrent reqs)",
      textInput("dev-parallel", "1", "1 = one at a time; raise if the host can serve several")));
    form.appendChild(el("h4", null, "Tags (used by project device-constraints)"));
    form.appendChild(field("speed",
      selectInput("dev-speed", [["slow", "slow"], ["normal", "normal"], ["fast", "fast"]], "normal")));
    form.appendChild(field("cost",
      selectInput("dev-cost", [["none", "none"], ["low", "low"], ["medium", "medium"], ["high", "high"]], "none")));
    form.appendChild(field("privacy",
      selectInput("dev-privacy", [["safe", "safe"], ["normal", "normal"], ["risky", "risky"], ["public", "public"]], "normal")));
    form.appendChild(field("region", textInput("dev-region", "", "eu / us / … (data residency)")));
    form.appendChild(field("gpu",
      selectInput("dev-gpu", [["none", "none"], ["shared", "shared"], ["dedicated", "dedicated"]], "none")));
    form.appendChild(field("tags (comma-sep)", textInput("dev-tags", "", "gpu, on-prem, trusted")));
    form.appendChild(btnRow(actBtn("Register", "primary", async (e) => {
      e.preventDefault();
      const id = $("#dev-id").value.trim();
      if (!id) { toast("device id required"); return; }
      try {
        const r = await api("/devices", { method: "POST", body: {
          id, address: $("#dev-addr").value.trim(),
          models: $("#dev-models").value.split(",").map(s => s.trim()).filter(Boolean),
          kv_backend: $("#dev-kv").value,
          parallel: parseInt($("#dev-parallel").value, 10) || 1,
          speed: $("#dev-speed").value, cost: $("#dev-cost").value,
          privacy: $("#dev-privacy").value, region: $("#dev-region").value.trim(),
          gpu: $("#dev-gpu").value,
          tags: $("#dev-tags").value.split(",").map(s => s.trim()).filter(Boolean),
        }});
        toast(`registered ${id}`);
        body.appendChild(codeBlock(`device token: ${r.token}`));
        renderDevices(body);
      } catch (e2) { toast(`register failed: ${e2.message}`); }
    })));
    body.appendChild(form);
  }

  function openDeviceEdit(d, body) {
    // remove any existing edit form
    const old = body.querySelector("#dev-edit-form");
    if (old) old.remove();
    const form = el("form", "settings-form");
    form.id = "dev-edit-form";
    form.appendChild(el("h4", null, `Edit device: ${d.id}`));
    form.appendChild(field("label", textInput("dev-edit-label", d.label || "", "display label")));
    form.appendChild(field("address", textInput("dev-edit-addr", d.address || "", "host:port")));
    form.appendChild(field("models (comma-sep)",
      textInput("dev-edit-models", (d.models || []).join(", "), "qwen3.8:27b")));
    form.appendChild(field("kv backend",
      selectInput("dev-edit-kv", [["none", "none"], ["llama-server", "llama-server"],
                                  ["context-snapshot", "context-snapshot"]], d.kv_backend || "none")));
    form.appendChild(field("parallel (concurrent reqs)",
      textInput("dev-edit-parallel", String(d.parallel ?? 1), "1 = one at a time; raise if the host can serve several")));
    form.appendChild(el("h4", null, "Tags (used by project device-constraints)"));
    form.appendChild(field("speed",
      selectInput("dev-edit-speed", [["slow", "slow"], ["normal", "normal"], ["fast", "fast"]], d.speed || "normal")));
    form.appendChild(field("cost",
      selectInput("dev-edit-cost", [["none", "none"], ["low", "low"], ["medium", "medium"], ["high", "high"]], d.cost || "none")));
    form.appendChild(field("privacy",
      selectInput("dev-edit-privacy", [["safe", "safe"], ["normal", "normal"], ["risky", "risky"], ["public", "public"]], d.privacy || "normal")));
    form.appendChild(field("region", textInput("dev-edit-region", d.region || "", "eu / us / … (data residency)")));
    form.appendChild(field("gpu",
      selectInput("dev-edit-gpu", [["none", "none"], ["shared", "shared"], ["dedicated", "dedicated"]], d.gpu || "none")));
    form.appendChild(field("tags (comma-sep)",
      textInput("dev-edit-tags", (d.tags || []).join(", "), "gpu, on-prem, trusted")));
    form.appendChild(btnRow(
      actBtn("Save", "primary", async (e) => {
        e.preventDefault();
        try {
          await api(`/devices/${encodeURIComponent(d.id)}`, { method: "PUT", body: {
            id: d.id,
            label: $("#dev-edit-label").value.trim(),
            address: $("#dev-edit-addr").value.trim(),
            models: $("#dev-edit-models").value.split(",").map(s => s.trim()).filter(Boolean),
            kv_backend: $("#dev-edit-kv").value,
            parallel: parseInt($("#dev-edit-parallel").value, 10) || 1,
            speed: $("#dev-edit-speed").value, cost: $("#dev-edit-cost").value,
            privacy: $("#dev-edit-privacy").value, region: $("#dev-edit-region").value.trim(),
            gpu: $("#dev-edit-gpu").value,
            tags: $("#dev-edit-tags").value.split(",").map(s => s.trim()).filter(Boolean),
          }});
          toast(`saved ${d.id}`);
          renderDevices(body);
        } catch (e2) { toast(`save failed: ${e2.message}`); }
      }),
      actBtn("Cancel", "ghost", () => form.remove()),
    ));
    body.insertBefore(form, body.querySelector(".settings-form"));
    form.scrollIntoView({ behavior: "smooth", block: "center" });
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
    body.innerHTML = "";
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
    // "jump to latest" — track scroll so the pill appears only when scrolled up
    const threadEl = $("#thread");
    if (threadEl) threadEl.addEventListener("scroll", _updateJumpLatest, { passive: true });
    const jl = $("#jump-latest");
    if (jl) jl.onclick = _jumpToLatest;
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
    bindChangesPending(); // footer keep/reject/undo for the project workspace
    bindDiff();       // changed-files → diff modal (opens from the footer count)
    bindLightbox();  // click any attached image → full-size view
    bindCopy();      // "copy last" + per-message copy button (text only)
    // todo list (main area): toggle expand/collapse
    const todoToggle = $("#todo-toggle");
    if (todoToggle) todoToggle.onclick = () => {
      const pid = state.project ? state.project.id : null;
      if (!pid) return;
      state.todoExpanded["main:" + pid] = !state.todoExpanded["main:" + pid];
      renderTodo();
    };
    // activity panel show/hide (reference UI keeps it collapsed by default)
    $("#panel-toggle").onclick = toggleRail;
    bindSidebarResize(); // drag the chats sidebar edge to resize it
    // whatsapp link page
    $("#whatsapp").onclick = () => window.open("/whatsapp", "_blank");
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
        if (v || _images.length) send(v);
      }
    });
    const steerInput = $("#composer-steer");
    steerInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        const v = steerInput.value.trim();
        if (v) steer(v);
      }
    });
    $("#composer").onsubmit = (e) => {
      e.preventDefault();
      if (state.running) {
        const v = steerInput.value.trim();
        if (v) steer(v);
      } else {
        const v = input.value.trim();
        if (v || _images.length) send(v);
      }
    };

    // ── image attach: button + file input, paste, and drop ─────────────────
    const fileInput = $("#composer-file");
    const attachBtn = $("#composer-attach");
    if (attachBtn && fileInput) {
      attachBtn.onclick = () => fileInput.click();
      fileInput.onchange = () => {
        Array.from(fileInput.files || []).forEach((f) => addImage(f));
        fileInput.value = "";   // allow re-attaching the same file
      };
      // paste an image (or drag-drop one) anywhere in the composer
      const composer = $("#composer");
      composer.addEventListener("paste", (e) => {
        const items = Array.from((e.clipboardData || {}).items || []);
        const imgs = items.filter((it) => it.type && it.type.startsWith("image/"));
        if (!imgs.length) return;
        e.preventDefault();
        imgs.forEach((it) => { const f = it.getAsFile(); if (f) addImage(f); });
      });
      composer.addEventListener("dragover", (e) => { e.preventDefault(); });
      composer.addEventListener("drop", (e) => {
        e.preventDefault();
        Array.from((e.dataTransfer || {}).files || [])
          .forEach((f) => { if (f.type && f.type.startsWith("image/")) addImage(f); });
      });
    }

    // ── manual "collapse" for the in-flight / finished tool-call chain ──────
    const collapseBtn = $("#collapse-steps");
    if (collapseBtn) collapseBtn.onclick = () => {
      _statsForChain().then((s) => collapseChain(s)).catch(() => collapseChain(null));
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
    startAgentsPoll();   // bottom-left "active agents" panel (all projects)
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
