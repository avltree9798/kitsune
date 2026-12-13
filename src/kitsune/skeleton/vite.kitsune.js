// The Vite plugin for Kitsune applications (what laravel-vite-plugin is to Laravel): it points the build at public/build with a manifest, and while the dev server runs it
// writes public/hot so the application knows where to load assets from. Edit freely: it is part of your project.
import fs from 'node:fs'
import path from 'node:path'

export default function kitsune(options = {}) {
  const config = typeof options === 'string' || Array.isArray(options) ? { input: options } : options
  const hotFile = config.hotFile ?? path.join('public', 'hot')
  const buildDirectory = (config.buildDirectory ?? 'build').replace(/^\/+|\/+$/g, '')
  const refresh = config.refresh === true ? ['resources/views/**', 'routes/**'] : [].concat(config.refresh ?? [])
  let resolved

  return {
    name: 'kitsune',
    enforce: 'post',
    config(userConfig, { command }) {
      return {
        base: command === 'build' ? `/${buildDirectory}/` : '',
        publicDir: false,
        build: {
          manifest: true,
          outDir: path.join('public', buildDirectory),
          emptyOutDir: true,
          rollupOptions: { input: config.input },
        },
        server: { origin: '__kitsune_origin__' },
      }
    },
    configResolved(c) { resolved = c },
    transform(code) {
      if (resolved?.command === 'serve') {
        return code.replace(/__kitsune_origin__/g, resolved.server.origin ?? '')
      }
    },
    configureServer(server) {
      server.httpServer?.once('listening', () => {
        const address = server.httpServer.address()
        const protocol = resolved.server.https ? 'https' : 'http'
        const host = typeof address === 'string' ? address : `${address.family === 'IPv6' ? `[${address.address}]` : address.address}:${address.port}`
        const url = resolved.server.origin && resolved.server.origin !== '__kitsune_origin__' ? resolved.server.origin : `${protocol}://${host.replace('0.0.0.0', 'localhost').replace('[::]', 'localhost')}`
        fs.mkdirSync(path.dirname(hotFile), { recursive: true })
        fs.writeFileSync(hotFile, url)
      })
      const clean = () => { if (fs.existsSync(hotFile)) fs.rmSync(hotFile) }
      process.on('exit', clean)
      process.on('SIGINT', () => process.exit())
      process.on('SIGTERM', () => process.exit())
      if (refresh.length) {
        server.watcher.add(refresh)
        server.watcher.on('change', (file) => {
          if (refresh.some((pattern) => file.includes(pattern.split('*')[0].replace(/^\.?\//, '')))) server.ws.send({ type: 'full-reload' })
        })
      }
    },
  }
}
