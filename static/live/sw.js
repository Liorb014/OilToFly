// The activity page moved to an address of its own (server.py, LEADS). A phone that had it here still opens the copy
// that the old worker kept. This worker takes that one's place: it deletes the copy, takes itself off, and sends
// whoever has the page open to /live/ again, which now leads to the new address.
self.addEventListener("install", (e) => e.waitUntil(self.skipWaiting()));
self.addEventListener("activate", (e) => e.waitUntil((async () => {
  for (const k of await caches.keys()) if (k.startsWith("live-")) await caches.delete(k);  // the game keeps its loading page here too
  const open = await self.clients.matchAll({ type: "window" });
  await self.registration.unregister();
  await Promise.all(open.map((c) => c.navigate(c.url).catch(() => {})));
})()));
