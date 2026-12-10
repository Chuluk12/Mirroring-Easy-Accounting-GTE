const CACHE_NAME = 'gte-monitoring-shell-v1'
const APP_SHELL = [
  '/index.html', '/manifest.webmanifest',
  '/gte-pwa-icon-180.png', '/gte-pwa-icon-192.png', '/gte-pwa-icon-512.png',
  '/gte-favicon-transparent.png',
]

self.addEventListener('install', event => {
  event.waitUntil(caches.open(CACHE_NAME).then(cache => cache.addAll(APP_SHELL)))
  self.skipWaiting()
})

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(key => key.startsWith('gte-monitoring-') && key !== CACHE_NAME).map(key => caches.delete(key))))
      .then(() => self.clients.claim()),
  )
})

self.addEventListener('fetch', event => {
  const request = event.request
  const url = new URL(request.url)
  if (request.method !== 'GET' || url.origin !== self.location.origin) return
  if (url.pathname.startsWith('/api/') || url.pathname === '/health') return

  if (request.mode === 'navigate') {
    event.respondWith(
      fetch(request)
        .then(response => {
          if (!response.ok) return response
          return caches.open(CACHE_NAME).then(cache => cache.put('/index.html', response.clone()).then(() => response))
        })
        .catch(async () => (await caches.match('/index.html')) || Response.error()),
    )
    return
  }

  event.respondWith(
    fetch(request)
      .then(response => {
        if (!response.ok) return response
        return caches.open(CACHE_NAME).then(cache => cache.put(request, response.clone()).then(() => response))
      })
      .catch(async () => (await caches.match(request)) || Response.error()),
  )
})
