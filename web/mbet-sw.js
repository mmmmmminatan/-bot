const CACHE_NAME = "mbet-game-pages-v6";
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
    await Promise.all(keys.filter(k=>k.startsWith("mbet-game-pages-")&&k!==CACHE_NAME).map(k=>caches.delete(k)));
    await self.clients.claim();
  })());
});
async function warmPage(path) {
  const url=new URL(path,self.location.origin);
  if(url.origin!==self.location.origin||!ALLOWED.has(url.pathname))return;
  const cache=await caches.open(CACHE_NAME);
  try {
    const response=await fetch(url.pathname,{credentials:"same-origin",headers:{"X-MBET-Prefetch":"1"}});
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
    const cached=await cache.match(url.pathname);
    if(cached){
      event.waitUntil(warmPage(url.pathname));
      return cached;
    }
    const response=await fetch(request);
    if(response.ok&&response.headers.get("content-type")?.includes("text/html")) {
      await cache.put(url.pathname,response.clone());
    }
    return response;
  })());
});
