// beetbox service worker. It exists so browsers offer to install beetbox as an app, and
// to show notifications; it caches nothing and lets every request go to the server.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  let msg = {};
  try { msg = event.data.json(); } catch { /* shown without details */ }
  event.waitUntil(self.registration.showNotification(msg.title || "beetbox", {
    body: msg.body || "",
    icon: "/static/icons/icon-192.png",
    data: { url: msg.url || "/" },
  }));
});

// Opens the page it is about, in a beetbox window that is open already if there is one.
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = new URL(event.notification.data?.url || "/", self.location.origin);
  if (url.origin !== self.location.origin) return;
  event.waitUntil((async () => {
    const open = await self.clients.matchAll({ type: "window" });
    if (open.length) {
      try {
        const win = await open[0].navigate(url.href);
        return await (win || open[0]).focus();
      } catch { /* that window can't be moved: open another */ }
    }
    return self.clients.openWindow(url.href);
  })());
});
