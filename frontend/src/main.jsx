import React from 'react'
import ReactDOM from 'react-dom/client'
import { ConfigProvider } from 'antd'
import idID from 'antd/locale/id_ID'
import App from './App'
import 'antd/dist/reset.css'
import './index.css'

const pwaDevMode = import.meta.env.DEV && new URLSearchParams(window.location.search).get('pwa-dev') === '1'

if ((import.meta.env.PROD || pwaDevMode) && 'serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/service-worker.js', { updateViaCache: 'none' }).catch(error => {
      console.error('PWA service worker registration failed:', error)
    })
  })
}

ReactDOM.createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <ConfigProvider locale={idID}>
      <App />
    </ConfigProvider>
  </React.StrictMode>
)
