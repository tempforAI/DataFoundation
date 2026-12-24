// 端到端用例(13 第 9 节;17 §2.6 L4)。不在每次提交的本机闸门里跑:期闸门在装好浏览器的环境执行
// (`npx playwright install chromium` 后 `npm run e2e`)。被测的是 `vite preview` 托管的构建产物。
import { defineConfig, devices } from '@playwright/test';

export default defineConfig({
  testDir: 'e2e',
  forbidOnly: true,
  retries: 0,
  reporter: [['list']],
  use: {
    baseURL: 'http://127.0.0.1:4173/app/',
    trace: 'retain-on-failure',
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: {
    command: 'npm run build && npm run preview',
    url: 'http://127.0.0.1:4173/app/',
    reuseExistingServer: false,
    timeout: 120_000,
  },
});
