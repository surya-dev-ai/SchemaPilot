import { defineConfig } from "@playwright/test";

const python = "..\\backend\\.venv-phase6\\Scripts\\python.exe";

export default defineConfig({
  testDir: "./tests",
  testMatch: "reviewer.spec.ts",
  // Keep the existing Phase 7E failure artifacts intact; Playwright otherwise
  // clears its default output directory at the start of each run.
  outputDir: "./test-results-phase7e-run10",
  fullyParallel: false,
  workers: 1,
  timeout: 45_000,
  expect: { timeout: 10_000 },
  reporter: "list",
  use: {
    baseURL: "http://127.0.0.1:5179",
    browserName: "chromium",
    channel: "msedge",
    headless: true,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  webServer: [
    {
      command: `${python} ..\\backend\\tests\\phase7e_browser_harness.py --port 8789`,
      url: "http://127.0.0.1:8789/__phase7e__/ready",
      reuseExistingServer: process.env.PHASE7E_REUSE_SERVERS === "true",
      timeout: 60_000,
    },
    {
      command: "npm.cmd run dev -- --config vite.phase7e.config.ts --configLoader native",
      url: "http://127.0.0.1:5179",
      reuseExistingServer: process.env.PHASE7E_REUSE_SERVERS === "true",
      timeout: 60_000,
    },
  ],
});
