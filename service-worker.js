// Solo se guarda estructura visual; los datos meteorológicos se piden a la red.
// La portada se pide primero a la red. El 14-dic, Pages respondió 200 con
// index.html vacío: si la respuesta no es un HTML completo, se reintenta una
// vez y, si sigue mal, se sirve la última portada válida guardada. Solo se
// guarda una portada verificada y se valida también al usarla. En la primera visita, sin copia guardada, no
// hay protección: se entrega lo que llegó. Si la red no responde en 6 s se usa
// la copia (sin copia, se sigue esperando a la red).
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
const PAGE_TIMEOUT=6000;   // conexión colgada: no esperar indefinidamente para usar la copia
function withTimeout(promise,ms){
  return new Promise((resolve,reject)=>{
    const timer=setTimeout(()=>reject(new Error('Tiempo agotado')),ms);
    promise.then(v=>{clearTimeout(timer);resolve(v);},e=>{clearTimeout(timer);reject(e);});
  });
}
async function page(request,event){
  const cache=await caches.open(CACHE);
  const key=new URL(request.url).pathname;
  let last;
  for(const url of [request.url,request.url+(request.url.includes('?')?'&':'?')+'sw='+Date.now()]){
    try{last=await withTimeout(fetch(url===request.url?request:new Request(url,{cache:'no-store'})),PAGE_TIMEOUT);}
    catch(e){break;}
    if(await validPage(last)){
      // waitUntil: el navegador no detiene el worker antes de terminar de guardar.
      const saving=cache.put(key,last.clone()).catch(()=>{});
      if(event&&event.waitUntil)event.waitUntil(saving);
      return last;
    }
    if(!last.ok&&last.status<500)return last;   // 404 u otro error real: se muestra tal cual
  }
  for(const candidate of [key,...PAGES]){
    const saved=await cache.match(candidate,{ignoreSearch:true});
    if(await validPage(saved))return saved;
  }
  return last||fetch(request);
}
self.addEventListener('fetch', e=>{
  if(e.request.method!=='GET' || new URL(e.request.url).pathname.includes('/data/'))return;
  const url=new URL(e.request.url);
  if(url.origin!==self.location.origin)return;
  if(isPage(e.request,url)){e.respondWith(page(e.request,e));return;}
  e.respondWith(fetch(e.request).catch(()=>caches.match(e.request)));
});
