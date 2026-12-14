// Solo se guarda estructura visual; los datos meteorológicos se piden a la red.
// La portada se pide primero a la red. El 14-dic, Pages respondió 200 con
// index.html vacío: si la respuesta no es un HTML completo, se reintenta una
// vez y, si sigue mal, se sirve la última portada válida guardada. Solo se
// guarda una portada verificada y se valida también al usarla. En la primera visita, sin copia guardada, no
// hay protección: se entrega lo que llegó.
// Mismo nombre de caché que la versión anterior: se conserva la portada ya
// guardada en cada navegador (se valida antes de usarla).
const CACHE='mi-clima-rosario-v11-shell';
const PAGES=['./','./index.html'];
self.addEventListener('install', e=>e.waitUntil((async()=>{
  const cache=await caches.open(CACHE);
  await cache.addAll(['./manifest.webmanifest?v=7','./icon-192.png?v=7','./icon-512.png?v=7']).catch(()=>{});
  for(const url of PAGES){
    try{const response=await fetch(url,{cache:'no-store'});if(await validPage(response))await cache.put(url,response);}
    catch(e){}
  }
  await self.skipWaiting();
})()));
self.addEventListener('activate', e=>e.waitUntil(caches.keys().then(keys=>Promise.all(keys.filter(k=>k!==CACHE).map(k=>caches.delete(k)))).then(()=>self.clients.claim())));
function isPage(request,url){return request.mode==='navigate'||url.pathname.endsWith('/')||url.pathname.endsWith('/index.html');}
async function validPage(response){
  if(!response||!response.ok)return false;
  try{const text=await response.clone().text();return text.trim().length>0&&text.toLowerCase().includes('</html>');}
  catch(e){return false;}
}
async function page(request){
  const cache=await caches.open(CACHE);
  let last;
  for(const url of [request.url,request.url+(request.url.includes('?')?'&':'?')+'sw='+Date.now()]){
    try{last=await fetch(url===request.url?request:new Request(url,{cache:'no-store'}));}
    catch(e){break;}
    if(await validPage(last)){
      cache.put(new URL(request.url).pathname,last.clone()).catch(()=>{});
      return last;
    }
    if(!last.ok&&last.status<500)return last;   // 404 u otro error real: se muestra tal cual
  }
  for(const key of [new URL(request.url).pathname,...PAGES]){
    const saved=await cache.match(key,{ignoreSearch:true});
    if(await validPage(saved))return saved;
  }
  return last||fetch(request);
}
self.addEventListener('fetch', e=>{
  if(e.request.method!=='GET' || new URL(e.request.url).pathname.includes('/data/'))return;
  const url=new URL(e.request.url);
  if(url.origin!==self.location.origin)return;
  if(isPage(e.request,url)){e.respondWith(page(e.request));return;}
  e.respondWith(fetch(e.request).catch(()=>caches.match(e.request)));
});
