// Service worker: caches the app shell only. Data always comes from the network;
// when offline the page itself shows the last data it loaded (see js/api.js).
const SHELL = "pd-shell-v4";
const FILES = [
  "/app/", "/app/index.html", "/app/css/app.css", "/app/manifest.webmanifest",
  "/app/js/app.js", "/app/js/api.js", "/app/js/ui.js",
  "/app/js/views/brief.js", "/app/js/views/opportunities.js", "/app/js/views/detail.js",
  "/app/js/views/pipeline.js", "/app/js/views/activity.js", "/app/js/views/bots.js",
  "/app/js/views/settings.js", "/app/js/views/approvals.js", "/app/js/views/login.js", "/app/js/views/gpr.js",
  "/app/js/views/distributors.js",
  "/app/js/views/portals.js",
  "/app/js/views/expiring.js",
  "/app/js/views/recompetes_hub.js", "/app/js/views/recompetes.js", "/app/js/views/awardintel.js",
  "/app/js/views/buyers.js",
  "/app/js/views/readiness.js",
  "/app/icons/pd.svg", "/app/icons/icon-192.png", "/app/icons/icon-512.png",
  "/app/icons/apple-touch-icon.png",
];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(SHELL).then((c) => c.addAll(FILES)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((k) => k !== SHELL).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  // Only the shell, only same-origin GETs under /app/. Everything else (API data,
  // login, fonts) goes straight to the network.
  if (e.request.method !== "GET" || url.origin !== location.origin || !url.pathname.startsWith("/app/")) return;
  // Network first so a deploy shows up immediately; cache when offline.
  e.respondWith(
    fetch(e.request).then((resp) => {
      if (resp.ok) {
        const copy = resp.clone();
        caches.open(SHELL).then((c) => c.put(e.request, copy));
      }
      return resp;
    }).catch(() => caches.match(e.request, { ignoreSearch: true })
      .then((hit) => hit || caches.match("/app/index.html")))
  );
});
