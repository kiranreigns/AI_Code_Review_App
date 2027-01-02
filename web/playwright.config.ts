import { defineConfig, devices } from "@playwright/test";

const WEB_PORT = 3100;
const API_PORT = 4010;
const WEB = `http://localhost:${WEB_PORT}`;

export default defineConfig({
  testDir: "./e2e",
  // One worker: the tests share the mock API's state.
  workers: 1,
  fullyParallel: false,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [["list"], ["html", { open: "never" }]] : "list",
  use: { baseURL: WEB, trace: "retain-on-failure" },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: [
    {
      command: "npx tsx e2e/mock-api.ts",
      url: `http://localhost:${API_PORT}/__state`,
      reuseExistingServer: !process.env.CI,
      env: { MOCK_API_PORT: String(API_PORT), WEB_PUBLIC_URL: WEB },
    },
    {
      // CI builds in an earlier step and sets E2E_SKIP_BUILD. Otherwise this always rebuilds, so a test never runs old code.
      command: `${process.env.E2E_SKIP_BUILD ? "" : "npm run build && "}npx next start -p ${WEB_PORT}`,
      url: `${WEB}/login`,
      reuseExistingServer: !process.env.CI,
      timeout: 240_000,
      env: { API_URL: `http://localhost:${API_PORT}`, WEB_PUBLIC_URL: WEB, GITHUB_APP_SLUG: "codehorse-test" },
    },
  ],
});
