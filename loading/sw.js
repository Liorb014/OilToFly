// Shows the game's own loading page while the server wakes up, instead of the host's page.
// A free server sleeps after 15 minutes without players, and the next visitor waits for it. This keeps loading/site/index.html
// in the browser, and shows it whenever the server doesn't answer as the game. Nothing else is kept or changed:
// only opening a page passes through here, never the game's own requests.
const CACHE = "loading-__VERSION__";  // the server writes the page's fingerprint here, so a new page replaces the old one
const PAGE = "/loading.html";
const PATIENCE = 2500;                // ms: a server that is awake answers well within this
let opened = 0;                       // when the loading page last saw the game awake: then its answer is worth waiting for

async function keep() {
  const r = await fetch(PAGE, { cache: "no-store" });
  if (r.ok && r.headers.has("x-game")) await (await caches.open(CACHE)).put(PAGE, r);
}

self.addEventListener("install", (e) => e.waitUntil(keep().then(() => self.skipWaiting())));
self.addEventListener("activate", (e) => e.waitUntil((async () => {
  for (const k of await caches.keys()) if (k.startsWith("loading-") && k !== CACHE) await caches.delete(k);
  if (self.registration.navigationPreload) await self.registration.navigationPreload.enable();
  await self.clients.claim();
})()));
self.addEventListener("message", (e) => { if (e.data === "open") opened = Date.now(); });

// The game marks its answers with x-game. Without the mark it is the host's waking page or an error on the way, but an
// older version of the game has no mark either, so anything that isn't plainly one of those is let through.
async function fromGame(r) {
  if (r.type === "opaqueredirect" || r.headers.has("x-game")) return true;
  if (r.status >= 500) return false;
  return !/render\.com/i.test(await r.clone().text());
}

async function visit(e) {
  const answer = (async () => {
    const r = (await e.preloadResponse) || (await fetch(e.request));
    return (await fromGame(r)) ? r : null;
  })().catch(() => null);
  const wait = Date.now() - opened < 10_000 ? 20_000 : PATIENCE;
  opened = 0;
  const r = await Promise.race([answer, new Promise((ok) => setTimeout(ok, wait))]);
  const page = await caches.match(PAGE);
  if (r) {
    if (!page) e.waitUntil(keep().catch(() => {}));  // the browser may have cleared it
    return r;
  }
  return page || (await answer) || fetch(e.request);
}

self.addEventListener("fetch", (e) => {
  if (e.request.mode !== "navigate" || e.request.method !== "GET") return;
  const { pathname } = new URL(e.request.url);
  if (/\.\w+$/.test(pathname)) return;  // a file, not a page
  e.respondWith(visit(e));
});
