// Pruebas reales del selector usado por index.html; sin servidor ni red.
const fs=require('node:fs');
const vm=require('node:vm');
const assert=require('node:assert/strict');
const html=fs.readFileSync('index.html','utf8');
const start=html.indexOf('function chooseTemperatureReference(');
const end=html.indexOf('function render(){',start);
assert(start>0&&end>start,'No se encontró función de producción');
const choose=vm.runInNewContext('('+html.slice(start,end).trim()+')');
const values={
 ecmwf:{tmax:23.4,tmin:12.7},
 gfs:{tmax:22.8,tmin:11.2},
 icon:{tmax:24,tmin:13.3},
 aifs:{tmax:100,tmin:100}
};
const score={schema:1,observation_station:'Colonia G3',eligible_dates:[
 '2026-10-25','2026-10-26','2026-10-27','2026-10-28'],models:{
 ecmwf:{tmax:{mae_c:1.05,n:4},tmin:{mae_c:1.12,n:4}},
 gfs:{tmax:{mae_c:0.90,n:4},tmin:{mae_c:2.30,n:4}},
 icon:{tmax:{mae_c:0.37,n:4},tmin:{mae_c:1.45,n:4}}
}};
const highest=choose(values,score,'tmax');
assert.equal(highest.model,'icon');assert.equal(highest.value,24);assert.equal(highest.provisional,true);
const lowest=choose(values,score,'tmin');
assert.equal(lowest.model,'ecmwf');assert.equal(lowest.value,12.7);
assert.equal(lowest.days,4);
assert.equal(choose(values,null,'tmax').model,'ecmwf');
assert.equal(choose(values,null,'tmax').provisional,false);
const poor=structuredClone(score);
for(const name of ['ecmwf','gfs','icon'])poor.models[name].tmax.n=2;
assert.equal(choose(values,poor,'tmax').model,'ecmwf');
const unequal=structuredClone(score);unequal.models.icon.tmax.n=3;
assert.equal(choose(values,unequal,'tmax').model,'ecmwf');
const unavailable=structuredClone(values);delete unavailable.icon;
assert.equal(choose(unavailable,score,'tmax').model,'gfs');
assert.equal(choose({},score,'tmin'),null);
const incorrectStation=structuredClone(score);incorrectStation.observation_station='Rosario';
assert.equal(choose(values,incorrectStation,'tmax').model,'ecmwf');
console.log('Selector de máximas y mínimas: 10 comprobaciones correctas');

// Renderiza las diez filas con el código real, sin red y sin mostrar datos inventados.
const scriptStart=html.indexOf('const $=id=>');
const scriptEnd=html.indexOf('const CURRENT_ESTIMATE_URL=',scriptStart);
assert(scriptStart>0&&scriptEnd>scriptStart);
class FakeNode{
 constructor(tag){this.tag=tag;this.children=[];this.textContent='';}
 append(...nodes){this.children.push(...nodes);}
 replaceChildren(...nodes){this.children=nodes;}
 setAttribute(){}
 get text(){return [this.textContent,...this.children.map(n=>n.text)].join(' ');}
}
const nodes=new Map();
const doc={createElement:tag=>new FakeNode(tag),getElementById:id=>{
 if(!nodes.has(id))nodes.set(id,new FakeNode(id));
 return nodes.get(id);
}};
const context=vm.createContext({document:doc,Intl,Date});
vm.runInContext(html.slice(scriptStart,scriptEnd)+
 ';this.show=(data,score)=>{latest=data;temperatureSkill=score;renderTen();};this.today=currentLocal();this.add=addDay;',context);
const dates=Array.from({length:10},(_,i)=>context.add(context.today,i));
const forecast={days:Object.fromEntries(dates.map(d=>[d,{ecmwf:{tmax:25,tmin:15,rain_mm:0},gfs:{tmax:23,tmin:13,rain_mm:2}}]))};
forecast.days[dates[0]].icon={tmax:24,tmin:14,rain_mm:0.2};
forecast.days[dates[0]].aifs={tmax:60,tmin:59,rain_mm:999};
forecast.days[dates[6]]={gfs:{tmax:22,tmin:12,rain_mm:0.19}};
forecast.days[dates[7]]={gfs:{tmax:22,tmin:12,rain_mm:0}};
forecast.days[dates[8]]={ecmwf:{tmax:26,tmin:null,rain_mm:null}};
forecast.days[dates[9]]={aifs:{tmax:60,tmin:59,rain_mm:999}};
context.show(forecast,score);
const rows=()=>nodes.get('forecast-ten').children;
assert.equal(rows().length,10);
assert.match(rows()[0].text,/Hoy/);
assert.match(rows()[0].text,/2\/3 prevén lluvia/);
assert.match(rows()[0].children[1].text,/ICON \/ ECMWF/);
assert.doesNotMatch(rows()[0].text,/999|AIFS/);
assert.match(rows()[2].children[1].text,/ECMWF/);
assert.match(rows()[6].text,/0,19 mm/);
assert.match(rows()[6].text,/0\/1 prevén lluvia/);
assert.match(rows()[7].text,/0 mm/);
assert.match(rows()[7].text,/1\/3 disponibles/);
assert.match(rows()[7].children[1].text,/GFS/);
assert.match(rows()[8].text,/26° \/ —/);
assert.match(rows()[8].text,/Sin datos/);
assert.match(rows()[9].text,/Sin datos/);
assert.doesNotMatch(rows()[9].text,/999|AIFS/);
assert.match(nodes.get('forecast-coverage').text,/9 de 10/);
context.show({days:Object.fromEntries(dates.slice(0,3).map(d=>[d,forecast.days[d]]))},null);
assert.match(nodes.get('forecast-coverage').text,/3 de 10/);
assert.match(rows()[9].text,/Sin datos/);
context.show(null,null);
assert.equal(rows().length,10);
assert.match(nodes.get('forecast-coverage').text,/0 de 10/);
assert(rows().every(row=>row.text.includes('Sin datos')));
console.log('Pronóstico extendido: 21 comprobaciones de renderizado correctas');
