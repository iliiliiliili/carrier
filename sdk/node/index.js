/**
 * carrier-report — report events to the carrier REST API (ledger: carrier_report).
 *
 *   const { Carrier } = require("carrier-report");
 *   const carrier = Carrier.fromEnv();            // CARRIER_URL/PROJECT/TOKEN or .carrier.json
 *   carrier.report("build finished", { level: "info", context: { tests: 42 } });
 */
const fs = require("fs");
const path = require("path");

function loadDotCarrier() {
  const candidates = [
    path.join(process.cwd(), ".carrier.json"),
    path.join(require("os").homedir(), ".carrier.json"),
  ];
  for (const p of candidates) {
    if (fs.existsSync(p)) {
      try { return JSON.parse(fs.readFileSync(p, "utf8")); } catch { /* ignore */ }
    }
  }
  return {};
}

class Carrier {
  constructor({ url, project, token }) {
    if (!url || !project || !token) {
      throw new Error(
        "carrier-report not configured: set CARRIER_URL, CARRIER_PROJECT, CARRIER_TOKEN (or .carrier.json)");
    }
    this.url = url.replace(/\/$/, "");
    this.project = project;
    this.token = token;
  }

  static fromEnv() {
    const cfg = loadDotCarrier();
    const url = process.env.CARRIER_URL || cfg.url || "";
    const project = process.env.CARRIER_PROJECT || cfg.project || "";
    const token = process.env.CARRIER_TOKEN || cfg.token || "";
    return new Carrier({ url, project, token });
  }

  async report(event, { level = "info", context = {}, timeoutMs = 5000 } = {}) {
    const ctrl = new AbortController();
    const t = setTimeout(() => ctrl.abort(), timeoutMs);
    try {
      const r = await fetch(`${this.url}/projects/${this.project}/events`, {
        method: "POST",
        headers: { "content-type": "application/json", authorization: `Bearer ${this.token}` },
        body: JSON.stringify({ level, event, context }),
        signal: ctrl.signal,
      });
      if (!r.ok) throw new Error(`carrier event failed: ${r.status} ${await r.text()}`);
      return await r.json();
    } finally {
      clearTimeout(t);
    }
  }
}

module.exports = { Carrier };
