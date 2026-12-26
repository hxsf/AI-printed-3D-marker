import { defineConfig } from 'vite'

const api = process.env.MARKER_API_URL ?? 'http://127.0.0.1:3000'
const proxy = { '/v1/': { target: api, ws: true }, '/health': api }

export default defineConfig(({ command }) => ({
  publicDir: command === 'build' ? false : 'public',
  server: {
    allowedHosts: ['.preview.chatgpt.site'],
    proxy,
  },
  preview: { proxy },
}))
