/* Minimal service worker: Web Push display + click-to-focus only. */

self.addEventListener('push', (event) => {
  let payload = { title: 'Raccoon App', body: '' };
  try {
    if (event.data) payload = event.data.json();
  } catch (e) {
    payload.body = event.data ? event.data.text() : '';
  }

  event.waitUntil(
    self.registration.showNotification(payload.title || 'Raccoon App', {
      body: payload.body || '',
      tag: payload.tag || 'raccoon-notification',
      icon: '/assets/raccoon-mascot.png',
      badge: '/assets/raccoon-mascot.png',
    })
  );
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clients) => {
      for (const client of clients) {
        if ('focus' in client) return client.focus();
      }
      if (self.clients.openWindow) return self.clients.openWindow('/');
    })
  );
});
