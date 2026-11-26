"""Workers: a uniform supervisor + protocol for external tool subsystems
(ledger: ``carrier.tools``, ``carrier_web``).

Each worker (puppeteer, whatsapp, kv sidecar) speaks a small JSON-RPC-over-HTTP
protocol: ``GET /healthz`` and ``POST /rpc``. The supervisor owns their
lifecycle (spawn long-lived workers, health-probe, restart) and routes tool
calls to the right worker. Adding a subsystem is a new worker, not a new code
path in core.
"""
