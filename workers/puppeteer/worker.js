#!/usr/bin/env node
/**
 * Carrier puppeteer worker (ledger: carrier_web).
 *
 * Two layers:
 *
 *  1. One-shot page methods (legacy, used by web_* tools):
 *       open {url} | click {selector} | fill {selector,value} |
 *       screenshot {full_page?} | eval {expression} | wait {...} | close
 *
 *  2. Deep Web Walk (DWW) sessions — long-lived walks that outlive the
 *     agent turn (and the agent process). A session keeps:
 *       - bounded capture ring (html / selectors / regex / text / links / json)
 *       - bounded network log (requests + responses, filterable)
 *       - console + pageerror log
 *       - navigation log (callbacks the agent can poll)
 *       - watchers: poll a condition (JS / selector / text / url / response)
 *       - schedules: reload / goto / js on an interval or exponential (x,2x,4x..)
 *     The agent drives a walk via dww_* RPC calls and polls dww_status —
 *     the walk keeps running in this process while the agent waits, is
 *     offloaded, or works on other tasks.
 *
 * DWW methods (JSON-RPC over /rpc):
 *   dww_open {url, walk_id?}                 -> {walk_id, title, url, status}
 *   dww_go {walk_id?, url}                   -> {url, title}
 *   dww_status {walk_id?}                    -> live status + counts
 *   dww_capture {walk_id?, what, selector?|pattern?|keys?|expression?, limit?}
 *   dww_net {walk_id?, kind="requests"|"responses"|"console", filter?, since?, limit?}
 *   dww_navigations {walk_id?, since?, pattern?, limit?}
 *   dww_js {walk_id?, code, wait?, wait_ms?} -> {result}
 *   dww_screenshot {walk_id?, full_page?}    -> {path}
 *   dww_watch {walk_id?, what, value?, timeout_ms?, poll_ms?, desc?}
 *   dww_schedule {walk_id?, kind="interval"|"exponential", base_ms, action="reload"|"goto"|"js", url?, repeat?, max_ms?}
 *   dww_unschedule {walk_id?}
 *   dww_exit {walk_id?}                      -> close walk + page (terminate mode)
 *   dww_sessions {}                          -> list active walk ids
 *   dww_close_all {}
 */
const path = require("path");
const os = require("os");
const fs = require("fs");
const { startServer } = require("../common/server.js");

const UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";
const MAX_LOG = 300;          // ring buffer size per log
const MAX_CAPTURE = 50;       // keep last N captures per walk

let browser = null;

async function getBrowser() {
  if (browser && browser.connected) return browser;
  const puppeteer = require("puppeteer-core");
  const executablePath = process.env.PUPPETEER_EXECUTABLE_PATH || findChrome();
  browser = await puppeteer.launch({
    headless: true,
    executablePath,
    args: ["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage"],
  });
  return browser;
}

function findChrome() {
  const candidates = [
    process.env.PUPPETEER_EXECUTABLE_PATH,
    "/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser",
  ].filter(Boolean);
  for (const c of candidates) if (fs.existsSync(c)) return c;
  const root = path.join(os.homedir(), ".cache", "puppeteer", "chrome");
  if (fs.existsSync(root)) {
    const revs = fs.readdirSync(root).sort().reverse();
    for (const r of revs) {
      const p = path.join(root, r, "chrome-linux64", "chrome");
      if (fs.existsSync(p)) return p;
    }
  }
  return undefined;
}

// ── one-shot (legacy) page ─────────────────────────────────────────────────
let page = null;
async function ensurePage() {
  const b = await getBrowser();
  if (!page || page.isClosed()) page = await b.newPage();
  await page.setUserAgent(UA);
  return page;
}

// ── DWW sessions ───────────────────────────────────────────────────────────
const sessions = new Map();   // walk_id -> session

function pushRing(arr, item, max = MAX_LOG) {
  arr.push(item);
  if (arr.length > max) arr.splice(0, arr.length - max);
}

function makeSession(id) {
  const s = {
    id,
    page: null,
    url: null,
    title: null,
    status: "idle",            // idle | navigating | waiting | scheduled | closed
    waiting_for: null,
    captures: [],              // {t, what, result, bytes}
    requests: [],              // {t, method, url}
    responses: [],             // {t, status, url, type, ct, bytes?}
    console: [],               // {t, level, text}
    navigations: [],           // {t, from, to, trigger}
    schedules: [],             // {kind, action, url, base_ms, fired, done, next_at, _stopped}
    watch: null,               // {what, value, desc, started, timeout, done, result, _stopped}
    last_activity: Date.now(),
    created: Date.now(),
  };
  sessions.set(id, s);
  return s;
}

function touch(s) { s.last_activity = Date.now(); }

function attach(s, p) {
  s.page = p;
  let lastUrl = null;
  p.on("framenavigated", (frame) => {
    if (!frame.parentFrame()) {
      const to = p.url();
      pushRing(s.navigations, { t: Date.now(), from: lastUrl, to, trigger: "navigation" });
      lastUrl = to;
      s.url = to;
      touch(s);
    }
  });
  p.on("request", (req) => {
    pushRing(s.requests, { t: Date.now(), method: req.method(), url: req.url() });
  });
  p.on("response", async (res) => {
    const item = {
      t: Date.now(), status: res.status(), url: res.url(),
      type: res.request().resourceType(),
    };
    const ct = (res.headers()["content-type"] || "");
    item.ct = ct;
    if (res.request().resourceType() === "document" || /json|text\/html/.test(ct)) {
      try { item.bytes = (await res.buffer()).length; } catch { item.bytes = null; }
    }
    pushRing(s.responses, item);
  });
  p.on("console", (msg) => {
    pushRing(s.console, { t: Date.now(), level: msg.type(), text: msg.text().slice(0, 2000) });
  });
  p.on("pageerror", (err) => {
    pushRing(s.console, { t: Date.now(), level: "pageerror", text: String(err).slice(0, 2000) });
  });
}

async function newPage() {
  const b = await getBrowser();
  const p = await b.newPage();
  await p.setViewport({ width: 1366, height: 900 });
  await p.setUserAgent(UA);
  await p.setExtraHTTPHeaders({ "Accept-Language": "en-US,en;q=0.9" });
  return p;
}

function clearTimers(s) {
  if (s.watch) {
    s.watch._stopped = true;
    s.watch = null;
  }
  for (const sc of s.schedules) sc._stopped = true;
  s.schedules = [];
}

async function closeSession(s) {
  clearTimers(s);
  if (s.page) { try { await s.page.close(); } catch {} s.page = null; }
  s.status = "closed";
  sessions.delete(s.id);
}

function getSession(id) {
  if (!id) {
    const all = [...sessions.keys()];
    if (all.length === 0) throw new Error("no DWW walk is active");
    if (all.length === 1) id = all[0];
    else throw new Error(`ambiguous walk_id; active: ${all.join(", ")}`);
  }
  const s = sessions.get(id);
  if (!s) throw new Error(`no DWW walk ${id} (active: ${[...sessions.keys()].join(",") || "none"})`);
  if (s.status === "closed") throw new Error(`walk ${id} is closed`);
  return s;
}

function nextReloadIn(s) {
  let best = null;
  const now = Date.now();
  for (const sc of s.schedules) {
    if (sc._stopped) continue;
    const in_ms = Math.max(0, sc.next_at - now);
    if (best === null || in_ms < best) best = in_ms;
  }
  return best;
}

function statusOf(s) {
  const w = s.watch;
  return {
    walk_id: s.id,
    status: (w && !w.done && !w._stopped) ? "waiting" : s.status,
    page: { url: s.url, title: s.title },
    waiting_for: (w && !w.done && !w._stopped) ? w.desc : null,
    watch: w ? {
      done: w.done, result: w.result == null ? null : w.result,
      elapsed_ms: Date.now() - w.started,
    } : null,
    schedules: s.schedules.filter((sc) => !sc._stopped).map((sc) => ({
      kind: sc.kind, action: sc.action, url: sc.url || null,
      fired: sc.fired, repeat: sc.repeat,
      next_in_ms: Math.max(0, sc.next_at - Date.now()),
    })),
    next_reload_in_ms: nextReloadIn(s),
    counts: {
      captures: s.captures.length,
      requests: s.requests.length,
      responses: s.responses.length,
      console: s.console.length,
      navigations: s.navigations.length,
    },
    last_activity_ms: s.last_activity,
    idle_for_ms: Date.now() - s.last_activity,
  };
}

async function evaluateCapture(s, p, cap) {
  const what = (cap.what || "html").toLowerCase();
  const limit = Math.min(cap.limit || 5000, 200000);
  const maxItems = Math.min(cap.max_items || 200, 1000);
  let result;
  if (what === "html") {
    const html = await p.content();
    result = html.slice(0, limit);
  } else if (what === "selectors") {
    const sel = cap.selector || cap.selectors;
    const expr = `Array.from(document.querySelectorAll(${JSON.stringify(sel)}))
      .slice(0, ${maxItems})
      .map(e => ({ text: (e.innerText || e.textContent || "").trim().slice(0, 500),
                   href: e.href || null, tag: e.tagName.toLowerCase() }));`;
    result = await p.evaluate(expr);
  } else if (what === "regex") {
    if (!cap.pattern) throw new Error("regex capture requires pattern");
    const flags = (cap.flags || "").replace(/g/, "");
    const text = (await p.evaluate(() => (document.body && document.body.innerText) || "")) || "";
    const re = new RegExp(cap.pattern, flags);
    result = [...text.matchAll(re)].map((m) => m[0]).slice(0, maxItems);
  } else if (what === "text") {
    const text = await p.evaluate(() => (document.body && document.body.innerText) || "");
    result = text.slice(0, limit);
  } else if (what === "links") {
    const expr = `Array.from(document.querySelectorAll("a[href]"))
      .map(a => ({ text: (a.innerText||"").trim().slice(0,200), href: a.href }))
      .filter(l => l.href && l.href.startsWith("http"))
      .slice(0, ${maxItems});`;
    result = await p.evaluate(expr);
  } else if (what === "json") {
    if (cap.expression) {
      result = await p.evaluate(cap.expression);
    } else {
      const keys = cap.keys || [];
      const expr = `(function(){
        const keys = ${JSON.stringify(keys)};
        const out = {};
        for (const k of keys) {
          const el = document.querySelector(
            '[data-field="' + k + '"], [id="' + k + '"], [data-' + k + '], .' + k
          );
          out[k] = el ? (el.innerText || '').trim() : null;
        }
        return out;
      })();`;
      result = await p.evaluate(expr);
    }
  } else {
    throw new Error(`unknown capture what=${what}; use html|selectors|regex|text|links|json`);
  }
  const entry = { t: Date.now(), what, result, bytes: JSON.stringify(result).length };
  pushRing(s.captures, entry, MAX_CAPTURE);
  return entry;
}

// ── DWW handlers ───────────────────────────────────────────────────────────
const dww = {
  async open(params) {
    const url = params.url;
    if (!url) throw new Error("dww_open requires url");
    const id = params.walk_id || ("w-" + Math.random().toString(36).slice(2, 8));
    if (sessions.has(id)) throw new Error(`walk_id ${id} already exists`);
    const s = makeSession(id);
    const p = await newPage();
    attach(s, p);
    s.status = "navigating";
    const resp = await p.goto(url, { waitUntil: "domcontentloaded", timeout: 60000 });
    s.url = p.url();
    s.title = await p.title();
    s.status = "idle";
    touch(s);
    return { walk_id: id, url: s.url, title: s.title, status: resp ? resp.status() : null };
  },

  async go(params) {
    const s = getSession(params.walk_id);
    if (!s.page || s.page.isClosed()) throw new Error("walk page is closed");
    s.status = "navigating";
    const from = s.url;
    s.url = null;
    await s.page.goto(params.url, { waitUntil: "domcontentloaded", timeout: 60000 });
    s.url = s.page.url();
    s.title = await s.page.title();
    pushRing(s.navigations, { t: Date.now(), from, to: s.url, trigger: "dww_go" });
    s.status = "idle";
    touch(s);
    return { url: s.url, title: s.title };
  },

  async status(params) {
    const s = getSession(params.walk_id);
    if (s.page && !s.page.isClosed()) {
      s.url = s.page.url();
      s.title = await s.page.title().catch(() => s.title);
    }
    return statusOf(s);
  },

  async sessions(params) {
    return { walks: [...sessions.keys()] };
  },

  async capture(params) {
    const s = getSession(params.walk_id);
    if (!s.page || s.page.isClosed()) throw new Error("walk page is closed");
    const entry = await evaluateCapture(s, s.page, params);
    touch(s);
    return { t: entry.t, what: entry.what, bytes: entry.bytes, result: entry.result };
  },

  async net(params) {
    const s = getSession(params.walk_id);
    const kind = (params.kind || "requests").toLowerCase();
    let log;
    if (kind === "requests") log = s.requests;
    else if (kind === "responses") log = s.responses;
    else if (kind === "console" || kind === "logs") log = s.console;
    else throw new Error(`unknown net kind=${kind}; use requests|responses|console`);
    let out = log.slice();
    if (params.since) out = out.filter((r) => r.t >= params.since);
    if (params.filter) {
      const f = String(params.filter);
      out = out.filter((r) => String(r.url || r.text || "").includes(f));
    }
    return { kind, count: out.length, items: out.slice(-Math.min(params.limit || 100, 300)) };
  },

  async navigations(params) {
    const s = getSession(params.walk_id);
    let out = s.navigations.slice();
    if (params.since) out = out.filter((r) => r.t >= params.since);
    if (params.pattern) out = out.filter((r) => String(r.to).includes(params.pattern));
    return { count: out.length, items: out.slice(-Math.min(params.limit || 100, 300)) };
  },

  async js(params) {
    const s = getSession(params.walk_id);
    if (!s.page || s.page.isClosed()) throw new Error("walk page is closed");
    const code = params.code || params.expression;
    if (!code) throw new Error("dww_js requires code");
    let result;
    if (params.wait) {
      await s.page.waitForFunction(code, { timeout: Math.min(params.wait_ms || 30000, 600000) })
        .catch(() => null);
      result = await s.page.evaluate(code);
    } else {
      result = await s.page.evaluate(code);
    }
    touch(s);
    return { result: result === undefined ? null : result };
  },

  async screenshot(params) {
    const s = getSession(params.walk_id);
    if (!s.page || s.page.isClosed()) throw new Error("walk page is closed");
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "carrier-dww-"));
    const file = path.join(dir, `${s.id}.png`);
    await s.page.screenshot({ path: file, fullPage: !!params.full_page });
    touch(s);
    return { path: file };
  },

  async watch(params) {
    const s = getSession(params.walk_id);
    if (!s.page || s.page.isClosed()) throw new Error("walk page is closed");
    if (s.watch) { s.watch._stopped = true; s.watch = null; }

    const what = params.what || "selector";
    const value = params.value || params.selector || params.text || params.expression || "";
    const timeout = Math.min(params.timeout_ms || 300000, 24 * 3600 * 1000);
    const poll_ms = Math.max(params.poll_ms || 1000, 250);
    const desc = params.desc || `waiting for ${what}=${value}`;

    const w = {
      what, value, desc, started: Date.now(), timeout_at: Date.now() + timeout,
      done: false, result: null, _stopped: false,
    };
    s.watch = w;
    s.status = "waiting";
    s.waiting_for = desc;
    touch(s);

    const finish = (result) => {
      if (w.done || w._stopped) return;
      w.done = true;
      w.result = result;
      s.waiting_for = null;
      if (s.status === "waiting") s.status = "idle";
      touch(s);
    };

    const check = async () => {
      if (w.done || w._stopped) return;
      if (Date.now() > w.timeout_at) { finish("timeout"); return; }
      if (!s.page || s.page.isClosed()) { finish("page closed"); return; }
      try {
        let v = null;
        if (what === "selector") {
          const el = await s.page.waitForSelector(value, { timeout: Math.max(poll_ms * 2, 500), visible: true }).catch(() => null);
          v = el ? el.outerHTML.slice(0, 200) : null;
        } else if (what === "text") {
          v = await s.page.evaluate((t) => (document.body && document.body.innerText || "").includes(t), value).catch(() => null);
          v = v ? true : null;
        } else if (what === "js" || what === "expression") {
          v = await s.page.evaluate(value).catch(() => null);
          v = v ? v : null;
        } else if (what === "url") {
          const cur = s.page.url();
          v = cur.includes(value) ? cur : null;
        } else if (what === "response") {
          const hit = s.responses.find((r) => String(r.url).includes(value) && r.t >= w.started);
          v = hit ? hit : null;
        } else {
          throw new Error(`unknown watch what=${what}; use selector|text|js|url|response`);
        }
        if (v) finish(v);
      } catch (e) { finish(String(e)); return; }
      if (!w.done && !w._stopped) setTimeout(check, poll_ms);
    };
    setTimeout(check, 0);
    return { watching: desc, timeout_ms: timeout, poll_ms, walk_id: s.id };
  },

  async schedule(params) {
    const s = getSession(params.walk_id);
    const kind = (params.kind || "interval").toLowerCase();
    const base_ms = Math.max(params.base_ms || 5000, 1000);
    const max_ms = params.max_ms || 0;
    const repeat = (params.repeat == null) ? Infinity : Number(params.repeat);
    const action = params.action || "reload";
    const url = params.url || null;
    if (kind !== "interval" && kind !== "exponential")
      throw new Error(`unknown schedule kind=${kind}; use interval|exponential`);

    const sc = {
      kind, action, url, base_ms, max_ms, repeat,
      fired: 0, next_at: Date.now() + base_ms, _stopped: false,
    };
    s.schedules.push(sc);
    touch(s);

    const fire = async () => {
      if (sc._stopped) return;
      if (!s.page || s.page.isClosed()) { sc._stopped = true; return; }
      try {
        if (action === "reload") await s.page.reload({ waitUntil: "domcontentloaded", timeout: 60000 }).catch(() => null);
        else if (action === "goto" && url) await s.page.goto(url, { waitUntil: "domcontentloaded", timeout: 60000 }).catch(() => null);
        else if (action === "js" && url) await s.page.evaluate(url).catch(() => null);
        else throw new Error(`unknown schedule action=${action}; use reload|goto|js`);
        sc.fired += 1;
        s.url = s.page.url();
        s.title = await s.page.title().catch(() => s.title);
        touch(s);
      } catch (e) {
        sc._stopped = true;
        return;
      }
      if (sc._stopped) return;
      if (sc.fired >= sc.repeat) { sc._stopped = true; return; }
      let next = sc.base_ms;
      if (sc.kind === "exponential") {
        next = sc.base_ms * Math.pow(2, sc.fired);
        if (sc.max_ms && next > sc.max_ms) {
          next = sc.max_ms;
          if (sc.repeat !== Infinity && sc.fired + 1 >= sc.repeat) { sc._stopped = true; return; }
        }
      }
      sc.next_at = Date.now() + next;
      setTimeout(fire, next);
    };
    setTimeout(fire, base_ms);
    return {
      scheduled: `${kind} ${action} base=${base_ms}ms` +
        (sc.kind === "exponential" ? " (x2 backoff)" : "") +
        (repeat !== Infinity ? ` x${repeat}` : "") +
        (sc.max_ms ? ` max=${sc.max_ms}ms` : ""),
      schedules: s.schedules.filter((x) => !x._stopped).length,
    };
  },

  async unschedule(params) {
    const s = getSession(params.walk_id);
    for (const sc of s.schedules) sc._stopped = true;
    s.schedules = [];
    touch(s);
    return { cleared: true };
  },

  async exit(params) {
    const s = getSession(params.walk_id);
    await closeSession(s);
    return { exited: true, walk_id: s.id };
  },

  async close_all(params) {
    const ids = [...sessions.keys()];
    for (const id of ids) { const s = sessions.get(id); if (s) await closeSession(s); }
    return { closed: ids.length };
  },
};

// ── legacy single-page handlers (web_* tools) ──────────────────────────────
const legacy = {
  async open(params) {
    const p = await ensurePage();
    const resp = await p.goto(params.url, { waitUntil: "domcontentloaded", timeout: 60000 });
    return { title: await p.title(), status: resp ? resp.status() : null };
  },
  async click(params) {
    const p = await ensurePage();
    await p.waitForSelector(params.selector, { timeout: 20000 });
    await p.click(params.selector);
    return { clicked: params.selector };
  },
  async fill(params) {
    const p = await ensurePage();
    await p.waitForSelector(params.selector, { timeout: 20000 });
    await p.type(params.selector, params.value);
    return { filled: params.selector };
  },
  async screenshot(params) {
    const p = await ensurePage();
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "carrier-web-"));
    const file = path.join(dir, "shot.png");
    await p.screenshot({ path: file, fullPage: !!params.full_page });
    return { path: file };
  },
  async eval(params) {
    const p = await ensurePage();
    return await p.evaluate(params.expression);
  },
  async wait(params) {
    const p = await ensurePage();
    const timeout = params.timeout_ms || 15000;
    if (params.selector) await p.waitForSelector(params.selector, { timeout });
    else if (params.text) await p.waitForFunction((t) => document.body.innerText.includes(t), { timeout }, params.text);
    else await new Promise((r) => setTimeout(r, timeout));
    return { waited: true };
  },
  async close() {
    if (page) { try { await page.close(); } catch {} page = null; }
    return { closed: true };
  },
};

const capabilities = Object.keys(dww).map((k) => "dww_" + k).concat(Object.keys(legacy));

startServer({
  version: require("./package.json").version,
  capabilities,
  handle: async (method, params) => {
    if (method.startsWith("dww_")) {
      const name = method.slice(4);
      if (!dww[name]) throw new Error(`unknown dww method: ${method}`);
      return await dww[name](params || {});
    }
    if (!legacy[method]) throw new Error(`unknown method: ${method}`);
    return await legacy[method](params || {});
  },
});
