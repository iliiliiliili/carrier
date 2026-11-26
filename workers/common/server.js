/**
 * Shared carrier worker HTTP server.
 *
 * Exposes:
 *   GET  /healthz  -> {status, version, capabilities}
 *   POST /rpc      -> {id, method, params} -> {id, result} | {id, error}
 *
 * Env:
 *   WORKER_HOST, WORKER_PORT, WORKER_TOKEN (optional bearer auth)
 *   WORKER_CAPABILITIES (comma-separated)
 */
const http = require("http");

function startServer({ version = "0.1.0", capabilities = [], handle }) {
  const host = process.env.WORKER_HOST || "127.0.0.1";
  const port = Number(process.env.WORKER_PORT || 9100);
  const token = process.env.WORKER_TOKEN || "";

  const server = http.createServer((req, res) => {
    const send = (code, obj) => {
      res.writeHead(code, { "content-type": "application/json" });
      res.end(JSON.stringify(obj));
    };

    if (token) {
      const auth = req.headers["authorization"] || "";
      if (auth !== `Bearer ${token}`) return send(401, { error: "unauthorized" });
    }

    if (req.method === "GET" && req.url === "/healthz") {
      return send(200, { status: "ok", version, capabilities });
    }

    if (req.method === "POST" && req.url === "/rpc") {
      let body = "";
      req.on("data", (c) => (body += c));
      req.on("end", () => {
        let parsed;
        try {
          parsed = JSON.parse(body || "{}");
        } catch {
          return send(400, { id: null, error: "invalid JSON" });
        }
        const { id = null, method, params = {} } = parsed;
        Promise.resolve(handle(method, params))
          .then((result) => send(200, { id, result }))
          .catch((err) => send(200, { id, error: String(err && err.message || err) }));
      });
      return;
    }

    send(404, { error: "not found" });
  });

  server.listen(port, host, () => {
    process.stdout.write(`carrier worker listening on ${host}:${port}\n`);
  });
  return server;
}

module.exports = { startServer };
