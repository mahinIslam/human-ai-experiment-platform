import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig(({ mode }) => {
  const { VITE_API_ORIGIN, DEV_BACKEND_ORIGIN } = loadEnv(mode, process.cwd(), ['VITE_', 'DEV_']);
  const pages = mode === 'pages';
  if (pages && !/^https:\/\/[a-z0-9.-]+(?::\d+)?\/?$/i.test(VITE_API_ORIGIN ?? '')) {
    throw new Error('Set VITE_API_ORIGIN to the HTTPS backend origin before building for GitHub Pages.');
  }
  const target = DEV_BACKEND_ORIGIN || 'http://127.0.0.1:8000';
  return {
    base: pages ? '/human-ai-experiment-platform/' : '/',
    plugins: [react()],
    server: {
      proxy: {
        '/api': { target, changeOrigin: true },
        '/ws': { target, ws: true },
      },
    },
  };
});
