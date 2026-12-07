import { defineConfig, devices } from '@playwright/test';

const port = process.env.READING_ROOM_TEST_PORT || '18767';
const pythonBin = process.env.READING_ROOM_PYTHON || '../.venv/bin/python';
const baseURL = `http://127.0.0.1:${port}`;

export default defineConfig({
  testDir: './tests/browser',
  fullyParallel: false,
  workers: 1,
  use: { baseURL, trace: 'retain-on-failure' },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: {
    command: `${pythonBin} ../scripts/test_web_server.py`,
    url: `${baseURL}/api/ui/bootstrap`,
    reuseExistingServer: false,
    timeout: 30_000,
  },
});
