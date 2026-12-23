import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'

import App from './App'
import { applyStoredWidths } from './lib/resize'
import { applyAppearance, loadStyle, loadTheme } from './lib/theme'
import './styles.css'
import './themes/flat.css'
import './themes/terminal.css'

applyAppearance(loadTheme(), loadStyle())
applyStoredWidths()

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
