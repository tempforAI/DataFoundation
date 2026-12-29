// 构建与单元测试配置(13 §2.1、§2.3、第 9 节)。
// 单页应用挂在 /app/(13 §2.3);产物在 web/dist/,镜像构建时拷进 df-server(14 §2.1)。
// 不引入任何 CDN、统计埋点、字体服务(13 §2.1):构建只用本地依赖。
import react from '@vitejs/plugin-react';
import { defineConfig } from 'vitest/config';
import { startupBudgetPlugin } from './scripts/check-startup-budget.mjs';

export default defineConfig({
  base: '/app/',
  plugins: [react(), startupBudgetPlugin()],
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    sourcemap: false,
  },
  test: {
    environment: 'jsdom',
    include: ['src/**/*.test.{ts,tsx}', 'scripts/**/*.test.mjs'],
    restoreMocks: true,
  },
});
