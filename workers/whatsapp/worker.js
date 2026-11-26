#!/usr/bin/env node
/**
 * Carrier WhatsApp worker (ledger: carrier.channels).
 *
 * Unofficial Baileys client, QR-login with the user's (spare) number.
 * Methods:
 *   status                       -> {logged_in, me}
 *   send {to, text}              -> {sent:true}
 *   login                        -> prints QR (use a terminal)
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
const { makeWASocket, DisconnectReason, useMultiFileAuthState } = require("@whiskeysockets/baileys");

const CORE_URL = process.env.CARRIER_CORE_URL || "http://127.0.0.1:8321";
const AUTH_DIR = path.join(os.homedir(), ".carrier", "whatsapp-auth");
let sock = null;
let me = null;

async function connect() {
  if (sock) return sock;
  fs.mkdirSync(AUTH_DIR, { recursive: true });
  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
  sock = await makeWASocket({ printQRInTerminal: false, auth: state });
  sock.ev.on("creds.update", saveCreds);
  sock.ev.on("connection.update", (upd) => {
    if (upd.qr) {
      const qrcode = require("qrcode-terminal");
      qrcode.generate(upd.qr, { small: true });
    }
    if (upd.connection === "open") me = sock.user?.id || null;
    if (upd.connection === "close") {
      sock = null;
      if (upd.reason !== DisconnectReason.loggedOut) setTimeout(connect, 3000);
    }
  });
  sock.ev.on("messages.upsert", async ({ messages }) => {
    for (const msg of messages) {
      if (msg.fromMe) continue;
      const text = msg.conversation || msg.extendedTextMessage?.text;
      if (!text) continue;
      try {
        await fetch(CORE_URL + "/signals", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            kind: "task", source: "whatsapp",
            payload: { text, from: msg.key.remoteJid },
          }),
        });
      } catch (e) {
        console.error("failed to post signal:", e);
      }
    }
  });
}

const handlers = {
  async status() {
    return { logged_in: !!me, me };
  },
  async login() {
    await connect();
    return { note: "QR printed to worker log; scan with your (spare) phone" };
  },
  async send(params) {
    await connect();
    if (!sock) throw new Error("not connected; complete QR login first");
    await sock.sendMessage(params.to, { text: params.text });
    return { sent: true, to: params.to };
  },
};

startServer({
  version: require("./package.json").version,
  capabilities: ["status", "send", "login"],
  handle: async (m, p) => {
    if (!handlers[m]) throw new Error("unknown method: " + m);
    return await handlers[m](p || {});
  },
});

// auto-connect on boot
connect().catch((e) => console.error("initial connect failed:", e));
