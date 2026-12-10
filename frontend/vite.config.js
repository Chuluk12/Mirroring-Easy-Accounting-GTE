import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'
import fs from 'node:fs'
import path from 'path'

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const devPort = Number(env.VITE_DEV_PORT || 5175)
  const previewPort = Number(env.VITE_PREVIEW_PORT || 4175)
  const localHttpsEnabled = process.env.VITE_LOCAL_HTTPS === 'true' || env.VITE_LOCAL_HTTPS === 'true'
  const localHttpsDir = path.resolve(__dirname, '.local-https')
  const localHttpsOptions = localHttpsEnabled ? {
    pfx: fs.readFileSync(path.join(localHttpsDir, 'server.pfx')),
    passphrase: fs.readFileSync(path.join(localHttpsDir, 'pfx-passphrase.txt'), 'utf8').trim(),
  } : undefined
  const localApiProxyTarget = process.env.LOCAL_API_PROXY_TARGET || env.LOCAL_API_PROXY_TARGET || 'http://127.0.0.1:5000'

  return {
    define: {
      'import.meta.env.TOLERANCE_REQUEST_TIMEOUT': JSON.stringify(env.TOLERANCE_REQUEST_TIMEOUT || ''),
      'import.meta.env.VITE_LOCAL_HTTPS_PROXY': JSON.stringify(localHttpsEnabled),
    },
    plugins: [react()],
    server: {
      host: '0.0.0.0',
      allowedHosts: ["akurasi.gte.co.id","easy-mirror.gte.co.id"],
      port: devPort,
      strictPort: false,
      https: localHttpsOptions,
      proxy: localHttpsEnabled ? {
        '/api': { target: localApiProxyTarget, changeOrigin: true, secure: false },
      } : undefined,
    },
    preview: {
      host: '0.0.0.0',
      port: previewPort,
      strictPort: false,
    },
    build: {
      rollupOptions: {
        output: {
          manualChunks(id) {
            if (!id.includes('node_modules')) return
            if (id.includes('react') || id.includes('react-dom') || id.includes('react-router-dom')) {
              return 'vendor-react'
            }
            if (id.includes('antd') || id.includes('@ant-design')) {
              return 'vendor-antd'
            }
            if (id.includes('axios') || id.includes('dayjs')) {
              return 'vendor-utils'
            }
          },
        },
      },
    },
    resolve: {
      dedupe: ['react', 'react-dom'],
      alias: {
        react: path.resolve(__dirname, 'node_modules/react'),
        'react-dom': path.resolve(__dirname, 'node_modules/react-dom')
      }
    },
    optimizeDeps: {
      include: ['react', 'react-dom']
    }
  }
})
