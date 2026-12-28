import react from '@vitejs/plugin-react';
import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vitest/config';

// Dedicated fixed synthetic cross-runtime contract; not in the default test glob.
export default defineConfig({
  root: fileURLToPath(new URL('../../', import.meta.url)),
  base: '/app/',
  plugins: [react()],
  test: {
    environment: 'jsdom',
    environmentOptions: { jsdom: { url: 'https://df.example.test/app/' } },
    include: ['scripts/contracts/catalog-review.integration.tsx'],
    restoreMocks: true,
    maxWorkers: 1,
    testTimeout: 60_000,
    hookTimeout: 10_000,
  },
});
