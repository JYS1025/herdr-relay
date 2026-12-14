/* herdr-relay offline shell + Web Push.
 * API and WebSocket traffic is never cached. Shell files are network-first so a
 * deployed update is picked up on the next load, with the cache as the offline
 * fallback. The push handlers are what make a blocked or finished agent reach
 * the lock screen while the app is closed. */
const CACHE = "herdr-relay-v10";
const SHELL = [
  "/frontend/",
  "/frontend/styles.css",
  "/frontend/app.js",
  "/manifest.json",
  "/icon.svg",
  "/apple-touch-icon.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE).then((cache) => cache.addAll(SHELL)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key))))
      .then(() => self.clients.claim())
  );
});

async function networkFirst(request, cacheKey) {
  try {
    const response = await fetch(request);
    if (response.ok) {
      const copy = response.clone();
      caches.open(CACHE).then((cache) => cache.put(cacheKey || request, copy));
    }
    return response;
  } catch (error) {
    const cached = await caches.match(cacheKey || request);
    if (cached) return cached;
    throw error;
  }
}

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== location.origin) return;
  if (url.pathname.startsWith("/api/") || url.pathname.startsWith("/ws/")) return;

  if (request.mode === "navigate") {
    event.respondWith(networkFirst(request, "/frontend/"));
    return;
  }
  event.respondWith(networkFirst(request));
});

/* ---------------------------------------------------------------- Web Push */

self.addEventListener("push", (event) => {
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch (_) {
    payload = { body: event.data ? event.data.text() : "" };
  }

  const title = payload.title || "HERDR";
  const options = {
    body: payload.body || "",
    icon: "/apple-touch-icon.png",
    badge: "/apple-touch-icon.png",
    /* One tag per agent: the newest state replaces the older banner of the
       same room instead of stacking, and renotify keeps it audible. */
    tag: payload.tag || "herdr",
    renotify: payload.renotify !== false,
    data: {
      agentId: payload.agentId || null,
      url: payload.url || "/frontend/",
    },
  };

  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const data = event.notification.data || {};
  const scope = self.registration.scope;

  event.waitUntil(
    (async () => {
      const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
      const open = windows.find((client) => client.url.startsWith(scope));
      if (open) {
        await open.focus();
        open.postMessage({ type: "open-agent", agentId: data.agentId || null });
        return;
      }
      const target = new URL(data.url || "/frontend/", scope);
      if (data.agentId) target.searchParams.set("agent", data.agentId);
      await self.clients.openWindow(target.toString());
    })()
  );
});
