// Best-effort install of a Chrome binary for puppeteer-core.
// If a system chrome/chromium is present, puppeteer-core uses it via
// PUPPETEER_EXECUTABLE_PATH (set in worker.js).
const { spawnSync } = require("child_process");

const candidates = ["google-chrome", "chromium", "chromium-browser", "chrome"];
for (const name of candidates) {
  const r = spawnSync("which", [name], { encoding: "utf8" });
  if (r.status === 0) {
    console.log(`using system browser: ${r.stdout.trim()}`);
    process.exit(0);
  }
}
console.log("no system chrome found; run: npx puppeteer browsers install chrome");
