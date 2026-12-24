// Keeps the activity page itself on the phone, so it opens at once, even offline.
// The numbers are never kept: every check asks the games again.
const CACHE = "live-v3";
const SHELL = ["./", "manifest.webmanifest", "icon-192.png", "icon-512.png"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((k) => k.startsWith("live-") && k !== CACHE).map((k) => caches.delete(k))))  // the game keeps its loading page here too
    .then(() => self.clients.claim()));
});

// The page and its files: the kept copy at once (OilToFly may be asleep and take a minute to answer),
// while the newest is fetched for next time. The numbers (/stats) are outside /live/ and never kept.
self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin || !url.pathname.startsWith("/live/")) return;
  const fresh = fetch(e.request).then((r) => {
    if (r.ok) {
      const copy = r.clone();
      caches.open(CACHE).then((c) => c.put(e.request, copy));
    }
    return r;
  });
  e.respondWith(caches.match(e.request).then((kept) => {
    if (kept) {
      e.waitUntil(fresh.catch(() => {}));
      return kept;
    }
    return fresh;
  }));
});
