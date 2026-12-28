import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.jsx'
import Admin from './Admin.jsx'
import Water from './Water.jsx'

const path = window.location.pathname.replace(/\/+$/, '')

createRoot(document.getElementById('root')).render(
  <StrictMode>
    {path === '/admin' ? <Admin /> : path === '/water' ? <Water /> : <App />}
  </StrictMode>,
)
