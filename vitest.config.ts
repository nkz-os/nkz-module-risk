import { defineConfig } from 'vitest/config';

// Tests run without the module-builder preset: it only shapes the federated build.
export default defineConfig({
  test: {
    environment: 'jsdom',
    include: ['src/**/*.test.{ts,tsx}'],
  },
});
