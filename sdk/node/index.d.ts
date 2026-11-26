export class Carrier {
  url: string;
  project: string;
  token: string;
  constructor(cfg: { url: string; project: string; token: string });
  static fromEnv(): Carrier;
  report(event: string, opts?: {
    level?: "info" | "warn" | "error";
    context?: Record<string, unknown>;
    timeoutMs?: number;
  }): Promise<Record<string, unknown>>;
}
export default { Carrier };
