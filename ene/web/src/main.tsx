import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'

import App from './App'
import { applyStoredWidths } from './lib/resize'
import { applyAppearance, loadStyle, loadTheme } from './lib/theme'
import './styles.css'
import './themes/flat.css'
import './themes/terminal.css'

// A rebuild or upgrade replaces the hashed chunks under /assets, so a page loaded
// before it fails to lazy-load them (404). Reload once to pick up the new build;
// the timestamp guard stops a reload loop if the chunk is genuinely missing.
window.addEventListener('vite:preloadError', () => {
  const key = 'ene.chunkReloadAt'
  try {
    const last = Number(window.sessionStorage.getItem(key)) || 0
    if (Date.now() - last < 10_000) return
    window.sessionStorage.setItem(key, String(Date.now()))
  } catch {
    return // Without the guard a broken build could reload forever.
  }
  window.location.reload()
})

applyAppearance(loadTheme(), loadStyle())
applyStoredWidths()

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
