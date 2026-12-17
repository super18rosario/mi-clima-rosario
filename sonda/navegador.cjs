// Verificación en producción con navegador real (solo lectura).
const {chromium,devices}=require('playwright');
const URL_SITE='https://super18rosario.github.io/mi-clima-rosario/';
const t=async(p,s)=>((await p.textContent(s).catch(()=>null))||'').trim().replace(/\s+/g,' ').slice(0,140);
async function panels(p,tag){
  for(const id of ['status','day','headline','max','max-model','min','min-model','now-meta','now-kind','rayos-state','rayos-time','pasos-updated','archive','evaluation','inia-state'])
    console.log(`[${tag}] #${id}: ${await t(p,'#'+id)}`);
  console.log(`[${tag}] fuentes: ${await t(p,'#sources')}`);
  console.log(`[${tag}] diez-días: ${await t(p,'#forecast-coverage')}`);
  for(const r of await p.$$eval('#forecast-ten tr',rs=>rs.map(r=>[...r.cells].map(c=>c.innerText.replace(/\s+/g,' ')).join(' ‖ ')))) console.log(`[${tag}] fila: ${r}`);
  console.log(`[${tag}] anchos doc/vista: ${await p.evaluate(()=>[document.documentElement.scrollWidth,innerWidth].join('/'))}`);
  console.log(`[${tag}] pasos: ${(await p.$$eval('#pasos-list > *',n=>n.map(x=>x.textContent.trim().replace(/\s+/g,' ').slice(0,60)))).join(' || ')}`);
}
(async()=>{
 const b=await chromium.launch();
 for(const [name,opts] of [['celular',devices['iPhone 13']],['computadora',{viewport:{width:1366,height:900}}]]){
  // 1. Carga normal.
  let ctx=await b.newContext(opts);let p=await ctx.newPage();const errs=[];const bad=[];
  p.on('pageerror',e=>errs.push(String(e)));p.on('console',m=>{if(m.type()==='error')errs.push(m.text())});
  p.on('response',async r=>{if(r.url().includes('/data/')){const body=await r.body().catch(()=>Buffer.alloc(0));if(r.status()===200&&body.length===0)bad.push(r.url().split('/').pop());}});
  await p.goto(URL_SITE,{waitUntil:'load'});await p.waitForTimeout(8000);
  await panels(p,name);
  console.log(`[${name}] desborde=${await p.evaluate(()=>document.documentElement.scrollWidth>window.innerWidth)} vacíos_vistos=${bad.join(',')||'ninguno'} errores=${errs.join(' | ')||'ninguno'}`);
  await ctx.close();
  // 2. Recuperación: las 2 primeras respuestas de cada JSON llegan 200 vacías.
  ctx=await b.newContext(opts);p=await ctx.newPage();const seen={};
  await ctx.route('**/mi-clima-rosario/data/*.json*',async r=>{const n=new URL(r.request().url()).pathname.split('/').pop();seen[n]=(seen[n]||0)+1;
    if(seen[n]<=2)return r.fulfill({status:200,contentType:'application/json',body:''});return r.continue();});
  await p.goto(URL_SITE);await p.waitForTimeout(12000);
  console.log(`[${name}/recuperación] pedidos=${JSON.stringify(seen)}`);
  for(const id of ['status','max','now-meta','rayos-state','archive']) console.log(`[${name}/recuperación] #${id}: ${await t(p,'#'+id)}`);
  await ctx.close();
  // 3. Recuperación total: Pages siempre vacío → copia de main en GitHub.
  ctx=await b.newContext(opts);p=await ctx.newPage();let raw=0;
  await ctx.route('**/mi-clima-rosario/data/*.json*',r=>r.fulfill({status:200,contentType:'application/json',body:''}));
  p.on('request',r=>{if(r.url().startsWith('https://raw.githubusercontent.com/'))raw++;});
  await p.goto(URL_SITE);await p.waitForTimeout(15000);
  console.log(`[${name}/pages-vacío] pedidos_a_main=${raw}`);
  for(const id of ['status','max','rayos-state']) console.log(`[${name}/pages-vacío] #${id}: ${await t(p,'#'+id)}`);
  await ctx.close();
 }
 // 4. Service worker: portada vacía con copia válida guardada.
 const ctx=await b.newContext({viewport:{width:1366,height:900}});const p=await ctx.newPage();
 await p.goto(URL_SITE);await p.waitForTimeout(4000);
 await p.evaluate(()=>navigator.serviceWorker.ready.then(()=>true));await p.reload();await p.waitForTimeout(3000);
 const sw=await p.evaluate(()=>!!navigator.serviceWorker.controller);
 let hits=0;
 await ctx.route(u=>u.pathname==='/mi-clima-rosario/'||u.pathname==='/mi-clima-rosario/index.html',r=>{hits++;return r.fulfill({status:200,contentType:'text/html',body:''});});
 await p.reload();await p.waitForTimeout(3000);
 const h=await t(p,'h1');
 console.log(`[service-worker] controla=${sw} pedidos_portada_vacía=${hits} título=${h||'(vacío)'} largo_html=${(await p.content()).length}`);
 await b.close();
})().catch(e=>{console.error(e);process.exit(1);});
