const CACHE_NAME = "hcc-web-v1";
const PRECACHE_URLS = [
  "/manifest.webmanifest",
  "/icon.svg",
  "/icon-192.png",
  "/icon-512.png",
  "/apple-touch-icon.png"
];

self.addEventListener("install", function (event) {
  event.waitUntil(
    caches.open(CACHE_NAME).then(function (cache) {
      return cache.addAll(PRECACHE_URLS).catch(function () {});
    }).then(function () {
      return self.skipWaiting();
    })
  );
});

self.addEventListener("activate", function (event) {
  event.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(
        keys.filter(function (key) { return key !== CACHE_NAME; })
          .map(function (key) { return caches.delete(key); })
      );
    }).then(function () {
      return self.clients.claim();
    })
  );
});

self.addEventListener("fetch", function (event) {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/")) return;

  if (req.mode === "navigate" || url.pathname === "/") {
    event.respondWith(
      fetch(req).catch(function () {
        return new Response(
          "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>hc-commander offline</title><style>body{font-family:sans-serif;background:#f7f8fa;color:#212529;padding:32px;max-width:480px;margin:0 auto;}h1{font-size:18px;}p{color:#5c6670;font-size:14px;}</style></head><body><h1>hc-commander is unreachable</h1><p>Check your connection or Tailscale status and reload.</p></body></html>",
          { status: 503, headers: { "Content-Type": "text/html; charset=utf-8" } }
        );
      })
    );
    return;
  }

  if (PRECACHE_URLS.indexOf(url.pathname) !== -1) {
    event.respondWith(
      caches.match(req).then(function (cached) {
        return cached || fetch(req).then(function (res) {
          if (res && res.ok) {
            const copy = res.clone();
            caches.open(CACHE_NAME).then(function (cache) { cache.put(req, copy); });
          }
          return res;
        });
      })
    );
  }
});

self.addEventListener("push", function (event) {
  let payload = {};
  if (event.data) {
    try {
      payload = event.data.json();
    } catch (e) {
      payload = { body: event.data.text() };
    }
  }
  const title = payload.title || "hc-commander";
  const body = payload.body || "Agent attention needed.";
  const options = {
    body: body,
    icon: "/icon-192.png",
    tag: payload.tag || "hcc-push",
    data: {
      url: payload.url || "/",
      terminalKey: payload.terminalKey || ""
    }
  };
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  const data = event.notification.data || {};
  const targetUrl = data.url || "/";
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(function (clients) {
      for (let i = 0; i < clients.length; i += 1) {
        const client = clients[i];
        if (client.url.indexOf(self.location.origin) === 0) {
          client.focus();
          client.postMessage({
            type: "focus_target",
            terminalKey: data.terminalKey || "",
            decisionId: data.decisionId || null
          });
          return;
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
    })
  );
});
