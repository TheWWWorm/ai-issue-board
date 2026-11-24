import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './browser-tests',
  workers: 1,
  retries: 0,
  timeout: 40000,
  use: { viewport: { width: 1440, height: 960 }, trace: 'retain-on-failure' },
});
