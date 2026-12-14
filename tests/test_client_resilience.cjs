// Resistencia del cliente ante Pages respondiendo 200 vacío (13 y 14-dic).
// Ejecuta el código real de index.html y service-worker.js con red simulada.
const fs=require('node:fs');
const vm=require('node:vm');
const assert=require('node:assert/strict');

// ---------- getJson (index.html) ----------
const html=fs.readFileSync('index.html','utf8');
const start=html.indexOf('const RAW_MAIN=');
const end=html.indexOf('async function loadInia(',start);
assert(start>0&&end>start,'No se encontró getJson de producción');
const source=html.slice(start,end);

function response(status,body){return {ok:status>=200&&status<300,status,text:async()=>body};}
function client(script){
  const calls=[];const waits=[];
  const ctx={fetch:async url=>{calls.push(url);const step=script(url,calls.length);if(step instanceof Error)throw step;return step;},
    AbortController,setTimeout,clearTimeout,Date,Math,JSON,Error,Promise,console};
  vm.createContext(ctx);
  vm.runInContext(source+';this.getJson=getJson;this.RAW_MAIN=RAW_MAIN;',ctx);
  const get=path=>ctx.getJson(path,async ms=>{waits.push(ms);});
  return {get,calls,waits,raw:ctx.RAW_MAIN};
}
// Cumple el mínimo de cualquier archivo de datos.
const GOOD=JSON.stringify({generated_at_utc:'2026-12-14T00:46:00Z',collected_at_utc:'2026-12-14T00:46:00Z',
  observed_at_utc:'2026-12-14T00:46:00Z',days:{},models:{},collection_days:1,pasos:[]});

// Si algo queda colgado (p. ej. el SW sin plazo de navegación), fallar en vez de salir en silencio.
const hang=setTimeout(()=>{console.error('Prueba colgada');process.exit(1);},20000);
(async()=>{
  let n=0;
  // 1. Respuesta válida: un solo pedido, con parámetro anti-caché.
  {const c=client(()=>response(200,GOOD));
   assert.deepEqual(await c.get('./data/lightning.json'),JSON.parse(GOOD));
   assert.equal(c.calls.length,1);assert.match(c.calls[0],/^\.\/data\/lightning\.json\?t=/);n++;}
  // 2. 200 vacío dos veces y luego bien: reintenta con espera creciente.
  {const c=client((u,i)=>response(200,i<3?'':GOOD));
   assert.deepEqual(await c.get('./data/latest.json'),JSON.parse(GOOD));
   assert.equal(c.calls.length,3);assert.deepEqual(c.waits,[500,1500]);
   assert.equal(new Set(c.calls).size,3,'cada intento con URL distinta');n++;}
  // 3. Siempre vacío en Pages: recurre a la copia de main en GitHub.
  {const c=client(u=>response(200,u.startsWith('./')?'':GOOD));
   assert.deepEqual(await c.get('./data/skill.json'),JSON.parse(GOOD));
   assert.equal(c.calls.length,4);
   assert(c.calls[3].startsWith(c.raw+'data/skill.json?t='),c.calls[3]);n++;}
  // 4. JSON inválido y fallo de red también se reintentan.
  {const c=client((u,i)=>i===1?response(200,'{"trunc'):i===2?new TypeError('Failed to fetch'):response(200,GOOD));
   assert.deepEqual(await c.get('./data/observations.json'),JSON.parse(GOOD));
   assert.equal(c.calls.length,3);n++;}
  // 5. 404 no se reintenta en Pages; prueba la copia de main y, si tampoco está, falla.
  {const c=client(()=>response(404,'<html>404</html>'));
   await assert.rejects(c.get('./data/inia_la_estanzuela.json'),/HTTP 404/);
   assert.equal(c.calls.length,2);assert.deepEqual(c.waits,[]);n++;}
  // 6. Una URL que no es ./data/ no tiene copia alternativa.
  {const c=client(()=>response(200,''));
   await assert.rejects(c.get('https://raw.githubusercontent.com/x/y/main/data/rosariosc.json'),/Respuesta vacía/);
   assert.equal(c.calls.length,3);n++;}
  // 7. Todo falla: error, nunca un objeto vacío inventado.
  {const c=client(()=>response(200,'   '));
   await assert.rejects(c.get('./data/latest.json'),/Respuesta vacía/);n++;}
  // 8. 5xx se reintenta.
  {const c=client((u,i)=>response(i<2?503:200,GOOD));
   assert.deepEqual(await c.get('./data/latest.json'),JSON.parse(GOOD));assert.equal(c.calls.length,2);n++;}

  // 9. Corte durante la lectura del cuerpo (text() rechaza): transitorio, se reintenta.
  {const c=client((u,i)=>i===1?{ok:true,status:200,text:async()=>{throw new TypeError('network error');}}:response(200,GOOD));
   // URL sin copia alternativa: solo el reintento puede recuperarla.
   assert.deepEqual(await c.get('https://raw.githubusercontent.com/x/y/main/data/lightning.json'),JSON.parse(GOOD));
   assert.equal(c.calls.length,2);n++;}
  // 10. JSON válido pero sin contenido mínimo (null, {}, lista, escalar): no se acepta.
  for(const bad of ['null','{}','[1]','3','"x"','{"collected_at_utc":null}']){
   const c=client(u=>response(200,u.startsWith('./')?bad:JSON.stringify({collected_at_utc:'2026-12-14T01:00:00Z'})));
   const data=await c.get('./data/latest.json');
   assert.equal(data.collected_at_utc,'2026-12-14T01:00:00Z',bad);assert.equal(c.calls.length,4,bad);}
  n++;
  // 11. Archivo sin requisito propio: basta un objeto.
  {const c=client(()=>response(200,'{}'));assert.deepEqual(await c.get('./data/skill_rosariosc.json'),{});
   const d=client(()=>response(200,'null'));await assert.rejects(d.get('./data/skill_rosariosc.json'),/contenido mínimo/);n++;}

  // ---------- service-worker.js ----------
  const sw=fs.readFileSync('service-worker.js','utf8');
  const PAGE='<!doctype html><html><body>Mi Clima</body></html>';
  const BASE='https://u.github.io/mi-clima-rosario/';
  class Res{constructor(status,body){this.status=status;this.ok=status>=200&&status<300;this.body=body;}
    clone(){return new Res(this.status,this.body);} async text(){return this.body;}}
  class Req{constructor(url,init={}){this.url=new URL(url,BASE).href;this.mode=init.mode||'cors';this.method='GET';}}
  function worker(network,saved={}){
    const store=new Map(Object.entries(saved).map(([k,v])=>[new URL(k,BASE).pathname,v]));
    const handlers={};const fetched=[];
    const cache={put:async(k,r)=>{store.set(new URL(typeof k==='string'?k:k.url,BASE).pathname,r);},
      match:async k=>store.get(new URL(typeof k==='string'?k:k.url,BASE).pathname),
      addAll:async()=>{}};
    const ctx={self:{addEventListener:(t,f)=>handlers[t]=f,skipWaiting:async()=>{},clients:{claim:async()=>{}},location:new URL(BASE)},
      caches:{open:async()=>cache,keys:async()=>[],delete:async()=>true,match:cache.match},
      fetch:async r=>{const url=typeof r==='string'?new URL(r,BASE).href:r.url;fetched.push(url);const x=network(url,fetched.length);if(x instanceof Error)throw x;return x;},
      Request:Req,URL,Promise,Date,console,setTimeout:(f)=>setTimeout(f,5),clearTimeout};
    vm.createContext(ctx);vm.runInContext(sw,ctx);
    const waited=[];
    async function navigate(path){let p;handlers.fetch({request:new Req(BASE+path,{mode:'navigate'}),respondWith:x=>p=x,waitUntil:x=>waited.push(x)});return p&&await p;}
    async function request(url){let p;handlers.fetch({request:new Req(url),respondWith:x=>p=x});return p&&await p;}
    async function install(){let p;handlers.install({waitUntil:x=>p=x});await p;}
    return {navigate,request,install,store,fetched,waited};
  }
  // a. Portada válida: se entrega y se guarda dentro de waitUntil.
  {const w=worker(()=>new Res(200,PAGE));const r=await w.navigate('');
   assert.equal(r.body,PAGE);assert.equal(w.waited.length,1,'guardado bajo waitUntil');await Promise.all(w.waited);
   assert.equal(w.store.get('/mi-clima-rosario/').body,PAGE);n++;}
  // a2. Conexión colgada: tras el plazo se usa la copia válida.
  {const w=worker(()=>new Promise(()=>{}),{'./':new Res(200,PAGE)});
   const network=w.navigate('');
   assert.equal((await network).body,PAGE);n++;}
  // b. 200 vacío y luego bien: un solo reintento con URL distinta.
  {const w=worker((u,i)=>new Res(200,i===1?'':PAGE));const r=await w.navigate('');
   assert.equal(r.body,PAGE);assert.equal(w.fetched.length,2);assert.match(w.fetched[1],/[?&]sw=/);n++;}
  // c. 200 vacío dos veces con copia válida guardada: se sirve la copia.
  {const w=worker(()=>new Res(200,''),{'./':new Res(200,PAGE)});const r=await w.navigate('');
   assert.equal(r.body,PAGE);assert.equal(w.store.get('/mi-clima-rosario/').body,PAGE,'no se pisa con la vacía');n++;}
  // d. HTML truncado: no se guarda y se usa la copia.
  {const w=worker(()=>new Res(200,'<html><body>cort'),{'./index.html':new Res(200,PAGE)});
   assert.equal((await w.navigate('index.html')).body,PAGE);n++;}
  // e. Copia guardada inválida (de una instalación previa): no se usa.
  {const w=worker(()=>new Res(200,''),{'./':new Res(200,''),'./index.html':new Res(200,PAGE)});
   assert.equal((await w.navigate('')).body,PAGE,'salta la copia vacía y usa la válida');n++;}
  // f. Primera visita sin copia: sin protección, se entrega lo que llegó.
  {const w=worker(()=>new Res(200,''));assert.equal((await w.navigate('')).body,'');n++;}
  // g. Sin red: copia válida.
  {const w=worker(()=>new TypeError('offline'),{'./':new Res(200,PAGE)});
   assert.equal((await w.navigate('')).body,PAGE);n++;}
  // h. 404 real: se muestra tal cual, sin reintento.
  {const w=worker(()=>new Res(404,'<html>404</html>'),{'./':new Res(200,PAGE)});
   const r=await w.navigate('otra.html');assert.equal(r.status,404);assert.equal(w.fetched.length,1);n++;}
  // i. Instalación: solo guarda portadas válidas.
  {const w=worker(u=>new Res(200,u.endsWith('index.html')?PAGE:''));await w.install();
   assert.equal(w.store.get('/mi-clima-rosario/index.html').body,PAGE);
   assert.equal(w.store.has('/mi-clima-rosario/'),false);n++;}
  // j. Datos y otros orígenes no se interceptan.
  {const w=worker(()=>new Res(200,PAGE));
   assert.equal(await w.request(BASE+'data/latest.json'),undefined);
   assert.equal(await w.request('https://raw.githubusercontent.com/x'),undefined);n++;}
  clearTimeout(hang);
  console.log(`Resistencia del cliente: ${n} comprobaciones correctas`);
})().catch(e=>{console.error(e);process.exit(1);});
