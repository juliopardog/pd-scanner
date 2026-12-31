// Service worker: caches the app shell only. Data always comes from the network;
// when offline the page itself shows the last data it loaded (see js/api.js).
const SHELL = "pd-shell-v7";
// Paths are relative to this file, so the app works at /app/ and behind a proxy
// prefix such as /scanner/app/. APP is the folder this worker controls.
const APP = new URL("./", self.location.href).pathname;
const abs = (p) => new URL(p, self.location.href).href;
const FILES = [
  "./", "./index.html", "./css/app.css", "./manifest.webmanifest",
  "./js/app.js", "./js/api.js", "./js/ui.js",
  "./js/views/brief.js", "./js/views/opportunities.js", "./js/views/detail.js",
  "./js/views/pipeline.js", "./js/views/activity.js", "./js/views/bots.js",
  "./js/views/settings.js", "./js/views/approvals.js", "./js/views/sendqueue.js", "./js/views/login.js", "./js/views/gpr.js",
  "./js/views/distributors.js",
  "./js/views/portals.js",
  "./js/views/expiring.js",
  "./js/views/recompetes_hub.js", "./js/views/recompetes.js", "./js/views/awardintel.js",
  "./js/views/buyers.js",
  "./js/views/readiness.js",
  "./icons/pd.svg", "./icons/icon-192.png", "./icons/icon-512.png",
  "./icons/apple-touch-icon.png",
];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(SHELL).then((c) => c.addAll(FILES.map(abs))).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((k) => k !== SHELL).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  // Only the shell, only same-origin GETs under the app folder. Everything else (API data,
  // login, fonts) goes straight to the network.
  if (e.request.method !== "GET" || url.origin !== location.origin || !url.pathname.startsWith(APP)) return;
  // Network first so a deploy shows up immediately; cache when offline.
  e.respondWith(
    fetch(e.request).then((resp) => {
      if (resp.ok) {
        const copy = resp.clone();
        caches.open(SHELL).then((c) => c.put(e.request, copy));
      }
      return resp;
    }).catch(() => caches.match(e.request, { ignoreSearch: true })
      .then((hit) => hit || caches.match(abs("./index.html"))))
  );
});
