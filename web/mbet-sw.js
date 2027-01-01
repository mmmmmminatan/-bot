const CACHE_NAME = "mbet-game-pages-v10";
const ALLOWED = new Set([
  "/dice","/coinflip","/roulette","/roulette-colors","/plinko","/mine","/highlow","/th","/clash",
  "/chicken-road","/chicken-classic-road","/royaljewelblast","/excavation",
  "/crazy-time","/royal-jewel-blast","/cheeseslot","/videoslot",
  "/blackjack_tables.html","/blackjack/online-3d"
]);
self.addEventListener("install", event => { self.skipWaiting(); });
self.addEventListener("activate", event => {
  event.waitUntil((async()=> {
    const keys=await caches.keys();
    await Promise.all(keys.filter(k=>k.startsWith("mbet-")&&k!==CACHE_NAME).map(k=>caches.delete(k)));
    await self.clients.claim();
    // Reload already-open same-origin lobby tabs so stale menu markup is discarded.
    const clients=await self.clients.matchAll({type:"window",includeUncontrolled:true});
    await Promise.all(clients.filter(client=>{
      try { return new URL(client.url).origin===self.location.origin; } catch (_) { return false; }
    }).map(client=>client.navigate(client.url).catch(()=>null)));
  })());
});
async function warmPage(path) {
  const url=new URL(path,self.location.origin);
  if(url.origin!==self.location.origin||!ALLOWED.has(url.pathname))return;
  const cache=await caches.open(CACHE_NAME);
  try {
    const response=await fetch(url.pathname,{credentials:"same-origin",headers:{"X-MBET-Prefetch":"1","Cache-Control":"no-cache"}});
    const type=response.headers.get("content-type")||"";
    if(response.ok&&type.includes("text/html"))await cache.put(url.pathname,response);
  } catch (_) {}
}
self.addEventListener("message",event=>{
  if(event.data?.type==="WARM_PAGE")event.waitUntil(warmPage(event.data.url));
});
self.addEventListener("fetch",event=>{
  const request=event.request;
  if(request.method!=="GET"||request.mode!=="navigate")return;
  const url=new URL(request.url);
  if(url.origin!==self.location.origin||!ALLOWED.has(url.pathname))return;
  event.respondWith((async()=>{
    const cache=await caches.open(CACHE_NAME);
    // Network-first: always show the deployed page when the server is reachable.
    // Use the cached copy only as an offline fallback.
    try {
      const response=await fetch(request,{cache:"no-store"});
      if(response.ok&&response.headers.get("content-type")?.includes("text/html")) {
        await cache.put(url.pathname,response.clone());
      }
      return response;
    } catch (_) {
      const cached=await cache.match(url.pathname);
      if(cached)return cached;
      throw _;
    }
  })());
});
