import { defineConfig } from 'vite'

const api = process.env.MARKER_API_URL ?? 'http://127.0.0.1:3000'
const proxy = { '/v1/': api, '/health': api }

export default defineConfig({
  server: {
    allowedHosts: ['.preview.chatgpt.site'],
    proxy,
  },
  preview: { proxy },
})
