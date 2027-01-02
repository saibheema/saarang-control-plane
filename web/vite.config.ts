import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  base: '/astryx/',
  build: {
    outDir: '../saarang/ui/astryx',
    emptyOutDir: true,
    cssCodeSplit: false,
    assetsInlineLimit: 524288,
    rollupOptions: {
      output: {
        inlineDynamicImports: true,
        entryFileNames: 'app.js',
        assetFileNames: (assetInfo) => {
          if (assetInfo.name && assetInfo.name.endsWith('.css')) {
            return 'app.css';
          }
          return 'assets/[name][extname]';
        },
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/snapshot': 'http://127.0.0.1:8080',
      '/runs': 'http://127.0.0.1:8080',
      '/agents': 'http://127.0.0.1:8080',
      '/configurables': 'http://127.0.0.1:8080',
      '/file': 'http://127.0.0.1:8080',
      '/power': 'http://127.0.0.1:8080',
      '/act': 'http://127.0.0.1:8080',
      '/story': 'http://127.0.0.1:8080',
      '/linear': 'http://127.0.0.1:8080',
      '/audit': 'http://127.0.0.1:8080',
      '/settings': 'http://127.0.0.1:8080',
      '/repository': 'http://127.0.0.1:8080',
      '/planner': 'http://127.0.0.1:8080',
    },
  },
});
