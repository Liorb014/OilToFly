// Keeps the activity page itself on the phone, so it opens at once, even offline, and shows the notifications that
// OilToFly's server sends when someone goes into a game (push.py there).
// The numbers are never kept: every check asks the games again.
const CACHE = "leads-v4";
const SHELL = ["./", "manifest.webmanifest", "icon-192.png", "icon-512.png"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL.map((f) => new Request(f, { cache: "reload" }))))
    .then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil((async () => {
    const old = (await caches.keys()).filter((k) => k !== CACHE);
    await Promise.all(old.map((k) => caches.delete(k)));
    await self.clients.claim();
    // A page that opened from the older copy: show the new one now, not only the next time.
    if (old.length) for (const c of await self.clients.matchAll({ type: "window" })) c.navigate(c.url).catch(() => {});
  })());
});

// The page and its files: the kept copy at once, while the newest is fetched for next time.
// The numbers and the history come from the games' own addresses, so they never pass through here.
self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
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

// A message from the server. Its words are ready; the browser demands that every message shows something.
self.addEventListener("push", (e) => {
  let m = {};
  try { m = e.data.json() || {}; } catch {}
  e.waitUntil(self.registration.showNotification(String(m.title || "המשחקים שלי"), {
    body: String(m.body || "מישהו נכנס למשחק"),
    tag: String(m.tag || "entry"),            // the same entry never shows twice
    timestamp: Number(m.at) || Date.now(),    // when they went in, also if the message came late
    icon: "icon-192.png", lang: "he", dir: "rtl",
  }));
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  e.waitUntil((async () => {
    const open = (await self.clients.matchAll({ type: "window", includeUncontrolled: true }))[0];
    return open ? open.focus() : self.clients.openWindow("./");
  })());
});
