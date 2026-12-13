import { defineConfig } from 'vite'
import kitsune from './vite.kitsune.js'

export default defineConfig({
  plugins: [
    kitsune({ input: ['resources/css/app.css', 'resources/js/app.js'], refresh: true }),
  ],
})
