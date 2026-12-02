#!/usr/bin/env node
/**
 * Carrier WhatsApp worker (ledger: carrier.channels).
 *
 * Unofficial Baileys client, QR-login with the user's (spare) number.
 * Methods:
 *   status                       -> {logged_in, me, qr, last_error}
 *   send {to, text}              -> {sent:true, to}
 *   login                        -> {note, qr?}   (QR also printed to worker log)
 *   logout                       -> {logged_out:true}
 *
 * Inbound messages are POSTed to the carrier core REST API
 * (CARRIER_CORE_URL) as Signals (source=whatsapp).
 *
 * NOTE: ToS grey area — use a spare number. The Channel abstraction in core
 * means the Meta Cloud API can be added as a second implementation later
 * without touching core.
 */
const path = require("path");
const fs = require("fs");
const os = require("os");
const { startServer } = require("../common/server.js");
const { makeWASocket, DisconnectReason, useMultiFileAuthState, jidDecode } = require("@whiskeysockets/baileys");

// Normalize a phone number ("+4591811339", "45 91 81 13 39", "4591811339@s.whatsapp.net")
// into a valid Baileys JID ("4591811339@s.whatsapp.net").
function toJid(to) {
  if (!to) return null;
  let s = String(to).trim();
  if (s.includes("@")) return s; // already a JID
  s = s.replace(/[^\d]/g, ""); // strip +, spaces, dashes, dots
  if (!s) return null;
  return s + "@s.whatsapp.net";
}

const CORE_URL = process.env.CARRIER_CORE_URL || "http://127.0.0.1:8321";
let watchdog = null;      // interval handle for the connection watchdog
let last_watchdog = null; // human-readable last watchdog action (for status)
const AUTH_DIR = path.join(os.homedir(), ".carrier", "whatsapp-auth");
let sock = null;
let me = null;
let qr = null;          // latest QR payload string (present while awaiting scan)
let qr_data_uri = null; // rendered QR as a data: URI (for the web page)
let last_error = null;
// Liveness bookkeeping for the zombie-socket watchdog. Baileys can report
// connection "open" while the underlying websocket is actually dead (the
// classic "Timed Out" init-query loop) — in that state inbound messages are
// silently dropped. We track the last time we saw ANY message event and the
// last time the socket reported open, so the watchdog can force a reconnect
// when the socket looks alive but is not actually receiving.
let last_event_at = 0;        // epoch ms of the last messages.upsert event
let last_open_at = 0;         // epoch ms of the last connection "open"
let init_timeout_count = 0;   // recent "Timed Out" init-query errors (zombie tell)
let reconnecting = false;     // guard against overlapping reconnect attempts
// Consecutive connect() attempts that ended without a login. When the
// server-side device link is gone (logged out on the phone / session
// expired), Baileys keeps failing the handshake with the saved creds and
// NEVER emits a QR — the worker spins "connected to WA → logging in →
// connection errored" forever and the user is stuck with no way to
// re-link. After a few such failures we wipe the auth state and force a
// fresh QR login (the "relogin" path).
let connect_fail_count = 0;
let relogin_needed = false;  // set when the saved session is dead -> fresh QR
const RELOGIN_AFTER = 3;
// IDs of messages WE sent (via the send RPC). Baileys re-emits our own
// outbound messages through `messages.upsert` (fromMe=true); we must NOT
// treat them as inbound tasks or we'd loop. Self-chat messages from the
// owner's phone are also fromMe=true but are NOT in this set, so they pass.
const sentIds = new Set();

// --- Session cleanup (fixes "Waiting for this message" / corrupted E2E sessions) ---
function clearSessionsFor(phone) {
  // Delete session-<phone>.*.json files for a given phone number
  if (!phone || !fs.existsSync(AUTH_DIR)) return 0;
  let count = 0;
  for (const f of fs.readdirSync(AUTH_DIR)) {
    if (f.startsWith(`session-${phone}.`) && f.endsWith(".json")) {
      try { fs.unlinkSync(path.join(AUTH_DIR, f)); count++; } catch (e) { /* ignore */ }
    }
  }
  if (count) console.log(`cleared ${count} session file(s) for ${phone}`);
  return count;
}

async function renderQr(payload) {
  try {
    const qrcode = require("qrcode");
    return await qrcode.toDataURL(payload, { margin: 1, width: 320 });
  } catch (e) {
    console.error("qr render failed:", e);
    return null;
  }
}

// Wait until the socket reports "open" (me != null) or the timeout elapses.
// connect() returns as soon as the socket OBJECT exists — NOT when the
// handshake is done. A send/read issued in that window races the handshake
// and fails (this is the "no reply right after a restart" bug). Waiting here
// makes send/read block until the socket is actually usable.
function waitForOpen(timeoutMs = 20000) {
  return new Promise((resolve, reject) => {
    if (me) return resolve();
    const deadline = Date.now() + timeoutMs;
    const iv = setInterval(() => {
      if (me) { clearInterval(iv); resolve(); }
      else if (Date.now() > deadline) {
        clearInterval(iv);
        reject(new Error("socket not open within " + timeoutMs + "ms"));
      }
    }, 100);
  });
}

// WhatsApp bumps its Web client revision regularly. Baileys ships a STALE
// default (7.0.0 -> 1056491763); presenting a stale revision makes the server
// reject the Noise handshake (decodeFrame / processData "Connection Failure",
// 405) and the worker spins "connected to WA -> attempting registration ->
// connection errored" forever, never reaching the QR (Baileys #2489, waha
// #2198). The fix: fetch the CURRENT revision from web.whatsapp.com/sw.js
// (client_revision) and present it. Fallback to a known-good value if the
// fetch fails (offline / blocked) so we still attempt a connection.
const WA_VERSION_FALLBACK = [2, 3000, 1056699981];
let wa_version = null; // cached after first successful fetch
async function fetchWaVersion() {
  if (wa_version) return wa_version;
  try {
    // NOTE: a long Chrome UA gets HTTP 400 from sw.js; a plain "Mozilla/5.0"
    // returns 200. Keep it simple.
    const res = await fetch("https://web.whatsapp.com/sw.js", {
      headers: { "user-agent": "Mozilla/5.0" },
      signal: AbortSignal.timeout(10000),
    });
    if (!res.ok) throw new Error("HTTP " + res.status);
    const text = await res.text();
    const m = text.match(/client_revision\\?":\s*(\d+)/);
    if (!m) throw new Error("client_revision not found");
    wa_version = [2, 3000, parseInt(m[1], 10)];
    console.log(`fetched current WA Web version: ${wa_version.join(".")}`);
    return wa_version;
  } catch (e) {
    console.log(`WA version fetch failed (${e}); using fallback ${WA_VERSION_FALLBACK.join(".")}`);
    return WA_VERSION_FALLBACK;
  }
}

async function connect() {
  if (sock) return sock;
  fs.mkdirSync(AUTH_DIR, { recursive: true });
  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
  const version = await fetchWaVersion();
  sock = await makeWASocket({
    printQRInTerminal: false,
    auth: state,
    version,
  });
  sock.ev.on("creds.update", saveCreds);
  sock.ev.on("connection.update", async (upd) => {
    if (upd.qr) {
      qr = upd.qr;
      qr_data_uri = await renderQr(upd.qr);
      try {
        const qrcode = require("qrcode-terminal");
        qrcode.generate(upd.qr, { small: true });
      } catch (e) { /* terminal QR is best-effort */ }
    }
    if (upd.connection === "open") {
      me = sock.user?.id || null;
      qr = null;
      qr_data_uri = null;
      last_error = null;
      last_open_at = Date.now();
      connect_fail_count = 0;      // a successful login clears the failure streak
      relogin_needed = false;
    }
    if (upd.connection === "close") {
      sock = null;
      me = null;
      if (upd.reason === DisconnectReason.loggedOut) {
        // The server dropped the device link — the saved creds are dead.
        // Wipe auth state so the next connect() offers a FRESH QR instead
        // of spinning on the dead session.
        relogin_needed = true;
        last_error = "device link lost (logged out) — relink with a new QR";
        try { fs.rmSync(AUTH_DIR, { recursive: true, force: true }); } catch (e) { /* ignore */ }
        console.log("logged out by server; auth state wiped, QR login required");
        return;
      }
      // A failed handshake (the "connected to WA → logging in → connection
      // errored" spin) means the saved session is being rejected. Count it;
      // after a few in a row, force the relogin path (wipe + fresh QR) so
      // the user is not stuck with no way to re-link.
      connect_fail_count += 1;
      if (connect_fail_count >= RELOGIN_AFTER && !relogin_needed) {
        relogin_needed = true;
        last_error = "login keeps failing with the saved session — relink with a new QR";
        console.log(`connect failed ${connect_fail_count}× in a row; wiping auth state for a fresh QR login`);
        try { fs.rmSync(AUTH_DIR, { recursive: true, force: true }); } catch (e) { /* ignore */ }
      }
      setTimeout(connect, 3000);
    }
  });
  // DEBUG: log chat activity to see if any messages are arriving at all.
  sock.ev.on("chats.upsert", (chats) => {
    console.log(`[DEBUG] chats.upsert: ${JSON.stringify(chats).slice(0, 300)}`);
  });
  sock.ev.on("chats.update", (chats) => {
    console.log(`[DEBUG] chats.update: ${JSON.stringify(chats).slice(0, 300)}`);
  });
  sock.ev.on("messages.upsert", async ({ messages, type }) => {
    last_event_at = Date.now(); // any message event proves the socket is receiving
    console.log(`upsert event type=${type} count=${messages.length}`);
    for (const msg of messages) {
      const id = msg.key?.id;
      const fromMe = !!msg.key?.fromMe;
      // Real sender phone (LID remoteJid is opaque); fall back to remoteJid.
      const from = msg.key?.senderPn || msg.key?.remoteJid;
      console.log(`upsert msg id=${id} from=${from} fromMe=${fromMe} keys=${Object.keys(msg).join(",")}`);
      // Skip messages WE sent (re-emitted by Baileys) to avoid an echo loop.
      if (id && sentIds.has(id)) { sentIds.delete(id); continue; }
      const text = msg.message?.conversation || msg.message?.extendedTextMessage?.text;
      if (!text) { console.log(`[DEBUG] no text in msg: ${JSON.stringify(msg).slice(0, 300)}`); continue; }
      console.log(`inbound from=${from} fromMe=${fromMe} text=${JSON.stringify(text.slice(0, 120))}`);
      try {
        const res = await fetch(CORE_URL + "/signals", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            kind: "task", source: "whatsapp",
            // `from` = real phone (for auth/display); `lid` = the JID the E2E
            // session is keyed by (remoteJid, e.g. "146291334078549@lid").
            // Replies MUST go to `lid` or libsignal uses the wrong (stale)
            // session -> "Bad MAC" -> "Waiting for this message".
            payload: { text, from, fromMe, lid: msg.key?.remoteJid || null,
                       msg_id: msg.key?.id || null },
          }),
        });
        console.log(`posted signal -> ${res.status}`);
      } catch (e) {
        console.error("failed to post signal:", e);
      }
    }
  });
}

// Force a clean reconnect: tear down the current socket (even if it reports
// "open") and reconnect. Used by the watchdog when the socket is a zombie
// (open but not actually receiving) and by the `reconnect` RPC as an escape
// hatch.
async function forceReconnect(reason) {
  if (reconnecting) return;
  reconnecting = true;
  console.log(`reconnect: forcing reconnect (${reason})`);
  try {
    if (sock) {
      try { sock.ev?.off?.("connection.update"); } catch (e) { /* ignore */ }
      try { sock.end?.(); } catch (e) { /* ignore */ }
    }
  } catch (e) { /* ignore */ }
  sock = null;
  me = null;
  qr = null;
  qr_data_uri = null;
  init_timeout_count = 0;
  // connect() will re-run the full handshake (creds, init queries).
  try {
    await connect();
    last_watchdog = "reconnected (" + reason + ")";
  } catch (e) {
    last_watchdog = "reconnect failed: " + String(e);
    console.error("reconnect failed:", e);
  } finally {
    reconnecting = false;
  }
}

// Idle-based zombie detection. A Baileys socket can report connection "open"
// (sock != null, me != null) while the underlying websocket is actually dead —
// in that state inbound messages are silently dropped (this is what swallowed
// the user's "continue"). We can't read the websocket readyState directly (the
// socket is a closure), so we use a liveness heuristic: if the socket has been
// open for a while with ZERO inbound message events, it is very likely a
// zombie, so we force a clean reconnect. During an active chat the socket is
// receiving (last_event_at is fresh), so this never false-positives.
const IDLE_RECONNECT_MS = 15 * 60 * 1000; // 15 min with no inbound -> reconnect
function socketLooksDead() {
  if (!sock) return false; // handled by the "not connected" branch
  const now = Date.now();
  // Open for a while but never received a single message event since opening.
  if (last_open_at && now - last_open_at > IDLE_RECONNECT_MS && last_event_at < last_open_at) {
    return true;
  }
  return false;
}

// Watchdog: every 30s, keep the worker connected. Two cases:
//   1. not connected (sock null) with saved auth -> reconnect.
//   2. connected but a zombie (open, idle, not receiving) -> force reconnect.
// This keeps the worker alive across the transient "Timed Out" init-query
// cycles Baileys emits, so the user does not have to manually re-login.
function startWatchdog() {
  if (watchdog) return;
  watchdog = setInterval(async () => {
    try {
      if (!sock && fs.existsSync(AUTH_DIR)) {
        last_watchdog = "reconnecting (was disconnected)";
        console.log("watchdog: not connected, attempting reconnect");
        await connect();
        last_watchdog = "reconnected";
      } else if (sock && socketLooksDead()) {
        last_watchdog = "reconnecting (idle/zombie socket)";
        console.log("watchdog: socket idle with no inbound traffic, forcing reconnect");
        await forceReconnect("idle socket");
      } else if (sock) {
        last_watchdog = "ok";
      }
    } catch (e) {
      last_watchdog = "error: " + String(e);
      console.error("watchdog error:", e);
    }
  }, 30000);
  watchdog.unref?.();
}

const handlers = {
  async status() {
    let ws_state = null;
    try { ws_state = sock?.ws?.readyState ?? null; } catch (e) { /* ignore */ }
    return {
      logged_in: !!me, me, qr, qr_data_uri, last_error,
      relogin_needed,                // saved session dead -> scan a fresh QR
      connect_fail_count,
      watchdog: last_watchdog,
      ws_state,                       // 1=OPEN, 2=CLOSING, 3=CLOSED (null = no sock)
      last_event_at, last_open_at,
      socket_looks_dead: socketLooksDead(),
    };
  },
  async reconnect() {
    // Escape hatch: force a clean reconnect (used when the socket is a zombie
    // — reports "open" but is not actually receiving inbound messages).
    await forceReconnect("manual");
    return { reconnected: true, logged_in: !!me, me };
  },
  async login() {
    // A fresh login always starts from a clean slate: tear down any existing
    // socket (even a half-connected one in the failed-handshake loop), wipe
    // the auth state, then connect fresh so Baileys emits a new QR.
    console.log("login: tearing down existing socket for a fresh QR");
    if (sock) {
      try { sock.end?.(); } catch (e) { /* ignore */ }
    }
    sock = null;
    me = null;
    qr = null;
    qr_data_uri = null;
    if (relogin_needed || connect_fail_count >= RELOGIN_AFTER) {
      console.log("login: wiping auth state for a fresh QR");
      try { fs.rmSync(AUTH_DIR, { recursive: true, force: true }); } catch (e) { /* ignore */ }
      relogin_needed = false;
      connect_fail_count = 0;
    }
    await connect();
    // connect() returns as soon as the socket object exists — the QR is
    // emitted asynchronously via connection.update. Wait up to 10s for it.
    const deadline = Date.now() + 10000;
    while (!qr && Date.now() < deadline) {
      await new Promise(r => setTimeout(r, 300));
    }
    if (qr && !qr_data_uri) qr_data_uri = await renderQr(qr);
    return { note: "Scan the QR with your (spare) phone (Linked Devices)", qr, qr_data_uri };
  },
  async send(params) {
    await connect();
    if (!sock) throw new Error("not connected; complete QR login first");
    // Wait for the handshake to finish (me != null). connect() returns as soon
    // as the socket object exists, so without this a send right after boot or
    // a reconnect races the handshake and fails — the "no reply after restart"
    // bug. This blocks until the socket is actually usable (or 20s timeout).
    await waitForOpen();
    const jid = toJid(params.to);
    if (!jid) throw new Error("no valid recipient number in 'to'");
    const phone = jid.split("@")[0];
    // The post-boot socket can be in a degraded state (the "Timed Out"
    // init-query window) where the first sendMessage fails. Recover by
    // clearing the E2E session, forcing a clean reconnect, and retrying.
    // If it still fails, RAISE so the caller can surface it (a silent
    // soft-fail means the user sees no reply at all until they resend).
    let result;
    try {
      result = await sock.sendMessage(jid, { text: params.text });
    } catch (e) {
      console.log(`send failed (${e}); clearing session + reconnecting, then retrying`);
      clearSessionsFor(phone);
      await forceReconnect("send-failed");
      await connect();
      if (!sock) throw new Error("not connected after reconnect");
      result = await sock.sendMessage(jid, { text: params.text });
    }
    // Remember the ID so the re-emitted copy (fromMe=true) is not treated
    // as an inbound task (prevents an echo loop).
    if (result?.key?.id) {
      sentIds.add(result.key.id);
      setTimeout(() => sentIds.delete(result.key.id), 60000);
    }
    return { sent: true, to: jid };
  },
  async read(params) {
    // Mark an inbound message (by its key id) as read, so the sender's phone
    // shows the double-check (read) instead of "delivered". Called by the core
    // the moment the model starts producing output for that message.
    await connect();
    if (!sock) throw new Error("not connected; complete QR login first");
    await waitForOpen(); // same handshake race as send — wait until usable
    const jid = params.jid || null;
    const id = params.msg_id || null;
    if (!jid || !id) throw new Error("read requires jid and msg_id");
    try {
      // Baileys readMessages(keys: WAMessageKey[]) — a key is
      // { remoteJid, fromMe, id, participant }. Mark the inbound message read.
      await sock.readMessages([{ remoteJid: jid, fromMe: false, id }]);
    } catch (e) {
      console.log(`read failed for ${id}: ${e}`);
    }
    return { read: true, jid, msg_id: id };
  },
  async clearsession(params) {
    const jid = toJid(params.to);
    if (!jid) throw new Error("no valid recipient number in 'to'");
    const phone = jid.split("@")[0];
    const n = clearSessionsFor(phone);
    return { cleared: n, to: jid };
  },
  async logout() {
    if (sock) {
      try { await sock.logout(); } catch (e) { /* already logged out */ }
      try { sock.end(); } catch (e) { /* ignore */ }
      sock = null;
    }
    me = null;
    qr = null;
    // wipe the auth state so the next login is a fresh QR
    try { fs.rmSync(AUTH_DIR, { recursive: true, force: true }); } catch (e) { /* ignore */ }
    return { logged_out: true };
  },
};

startServer({
  version: require("./package.json").version,
  capabilities: ["status", "send", "login", "logout", "clearsession", "read", "reconnect"],
  handle: async (m, p) => {
    if (!handlers[m]) throw new Error("unknown method: " + m);
    return await handlers[m](p || {});
  },
});

// auto-connect on boot, then start the connection watchdog
connect().catch((e) => { last_error = String(e); console.error("initial connect failed:", e); });
startWatchdog();
