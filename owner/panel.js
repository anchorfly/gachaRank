'use strict';
const el=id=>document.getElementById(id);
const txt=(id,v)=>el(id).textContent=v;
const num=n=>n.toLocaleString('zh-CN');
const bytes=n=>n>=1e9?(n/1e9).toFixed(2)+' GB':n>=1e6?(n/1e6).toFixed(2)+' MB':n>=1000?(n/1e3).toFixed(1)+' KB':n+' B';
const date=t=>new Date((t+28800)*1000).toISOString();
const clock=t=>date(t).slice(11,19);
const regions={cn:'国服',jp:'日服',kr:'韩服',tw:'台服',us:'美服',all:'全区'};
const label=['浏览量','响应流量','峰值在线','请求数'];
const key='owner-usage-v1';
let data,mode='hours',metric=0,busy=false,syncTimer;
function node(tag,text,cls){
  const n=document.createElement(tag);
  n.textContent=text;
  if(cls)n.className=cls;
  return n;
}
function table(id,items){
  el(id).replaceChildren(...items.map(([k,v])=>{
    const row=node('div','','line');
    row.append(node('span',k),node('b',v));
    return row;
  }));
}
function ranks(id,rows){
  if(!rows.length){txt(id,'今日暂无记录');return}
  const max=id==='games'?rows[0][1]:rows.reduce((s,x)=>s+x[1],0);
  el(id).replaceChildren(...rows.map(([k,n])=>{
    const row=node('div','','rank'),bar=node('progress','');
    bar.max=max;bar.value=n;
    row.title=k+' · '+n+' 次';
    row.append(node('span',k),bar,node('b',id==='games'?num(n):(100*n/max).toFixed(1)+'%'));
    return row;
  }));
}
function plot(){
  if(!data)return;
  const box=el('plot'), w=box.clientWidth, h=box.clientHeight;
  if(w<100)return;
  const rows=data[mode], cap=Math.max(1,...rows.map(x=>x[1]?.[metric]||0));
  const top=cap<=4?4:Math.ceil(cap/4)*4, height=h-42;
  const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
  const unit=metric===1?bytes:num, left=metric===1?66:48, step=(w-left-4)/rows.length;
  function add(tag,attrs,text){
    const n=document.createElementNS(svg.namespaceURI,tag);
    for(const [k,v] of Object.entries(attrs))n.setAttribute(k,v);
    if(text!=null)n.textContent=text;
    svg.append(n);return n;
  }
  function axis(x,y,t,anchor='middle'){
    add('text',{x,y,fill:'var(--muted)','font-size':10,'text-anchor':anchor},t);
  }
  for(let i=0;i<=4;i++){
    const y=14+height*(1-i/4);
    add('line',{x1:left,x2:w,y1:y,y2:y,stroke:'var(--grid)'});
    axis(left-7,y+3,unit(top*i/4),'end');
  }
  function describe(i){
    const [time,v]=rows[i];
    txt('hint',time+(mode==='hours'?':00':'')+' · '+(v?label[metric]+' '+unit(v[metric]):'尚无记录'));
  }
  rows.forEach(([time,row],i)=>{
    const n=row?.[metric]||0,x=left+step*i,bh=n?Math.max(3,height*n/top):0;
    if(row)add('rect',{x:x+step*.14,y:14+height-bh,width:step*.72,height:bh,rx:Math.min(4,step/3),fill:i===rows.length-1?'var(--current)':'var(--bars)'});
    if(i%Math.ceil(rows.length/(w>430?6:4))===0)axis(x+step/2,h-8,mode==='hours'?time.slice(-2)+'时':time.slice(5));
    const hit=add('rect',{x,y:0,width:step,height:h,fill:'transparent'});
    hit.onpointerenter=hit.onclick=()=>describe(i);
  });
  box.replaceChildren(svg);describe(rows.length-1);
}
function budget(){
  let base;
  try{base=JSON.parse(localStorage.getItem(key))}catch{}
  const month=date(data.now).slice(0,7);
  const calibrated=base?.month===month && base.start<=data.month;
  const used=calibrated?base.used+data.month-base.start:data.month;
  txt('usage',bytes(used));el('bar').value=used;
  const remaining=Math.max(0,5e9-used);
  const elapsed=(data.now+28800)%86400;
  const daily=data.days.slice(0,-1).filter(([d,v])=>v&&d>data.first).slice(-7);
  const speed=daily.length?daily.reduce((s,x)=>s+x[1][1],0)/daily.length:
    elapsed>=3600 && data.first<data.days.at(-1)[0]?data.today[1]*86400/elapsed:0;
  const duration=!remaining?'已达额度':!speed?'等待完整样本':remaining/speed>365?'超过一年':(remaining/speed).toFixed(1)+' 天';
  table('budget',[['今日响应正文',bytes(data.today[1])],['预计剩余',bytes(remaining)],['按近期用量可用',duration]]);
  txt('note',(calibrated?'已按 '+date(base.ts).slice(5,10)+' 账单校准。':'从 '+data.first+' 开始记录，未计入启用前用量。')+'按最近最多 7 个完整记录日估算，不计跨月重置。');
}
function requestChart(){
  const box=el('requestTrend'), rows=data?.crawl?.history;
  if(!rows?.length || box.clientWidth<100)return;
  const w=box.clientWidth, height=167, left=24, step=(w-left*2)/6;
  const top=Math.max(1,...rows.map(([,n])=>n||0));
  const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
  svg.setAttribute('viewBox','0 0 '+w+' '+height);
  svg.setAttribute('role','img');
  svg.setAttribute('aria-label',rows.map(([d,n])=>d+' '+(n==null?'未记录':num(n)+'次')).join('，'));
  function add(tag,attr,t){
    const a=document.createElementNS(svg.namespaceURI,tag);
    for(const [k,v] of Object.entries(attr))a.setAttribute(k,v);
    if(t!=null)a.textContent=t;
    svg.append(a);return a;
  }
  for(let i=0;i<=3;i++){
    const y=26+i*35;
    add('line',{x1:0,y1:y,x2:w,y2:y,stroke:'var(--grid)'});
  }
  let prev;
  rows.forEach(([d,n],i)=>{
    const x=left+step*i,y=131-105*(n||0)/top;
    const attr={x,'text-anchor':'middle','font-size':w<370?10:11};
    add('text',{...attr,y:155,fill:'var(--muted)'},d.slice(5).replace('-','/'));
    if(n!=null){
      if(prev)add('line',{x1:prev.x,y1:prev.y,x2:x,y2:y,stroke:'var(--bars)','stroke-width':2.5});
      add('circle',{cx:x,cy:y,r:4,fill:'var(--current)'});
      add('text',{...attr,y:y-10,fill:'var(--ink)','font-weight':600},num(n));
      prev={x,y};
    }else{
      add('text',{...attr,y:120,fill:'var(--muted)'},'—');
      prev=null;
    }
    const hit=add('rect',{x:x-step/2,y:0,width:step,height,fill:'transparent'});
    hit.onpointerenter=hit.onclick=()=>txt('trendHint',d+' · '+(n==null?'尚无记录':num(n)+' 次')+(i===6?' · 今日累计':''));
  });
  box.replaceChildren(svg);
  txt('trendHint','今日为截至当前的累计值，横线表示尚无记录。');
}
function crawlHealth(){
  const h=data.crawl;
  if(!h)return;
  const stamp=t=>!t?'—':date(t).slice(0,10)===date(data.now).slice(0,10)?clock(t):date(t).slice(5,16).replace('T',' ');
  const remain=Math.max(0,(h.limit?.until||0)-data.now);
  txt('crawlCount',num(h.requests));
  txt('crawlFiles',h.files?h.files+' / '+h.expected:'暂无快照');
  txt('crawlFull',stamp(h.full));
  txt('crawlLimit',remain?Math.ceil(remain/60)+' 分钟 · 至 '+clock(h.limit.until):'未触发');
  const kinds=h.by_kind||{}, counts=h.by_region||{};
  const labels={probe:'常规探测',confirm:'变化确认',hourly:'小时补抓',build:'全量构建',retry:'失败与缺口重试',other:'其他请求',legacy:'旧版未分类'};
  el('requestKinds').replaceChildren(...Object.entries(labels).filter(([k])=>k!=='legacy'&&k!=='other'||kinds[k]).map(([k,label])=>{
    const n=kinds[k]||0, row=node('div','','rank'), bar=node('progress','');
    bar.max=Math.max(1,h.requests);bar.value=n;
    row.append(node('span',label),bar,node('b',num(n)));
    return row;
  }));
  requestChart();
  txt('cadence','国服 5 分钟 · 海外 '+(h.peak?'5 分钟（高峰）':'15 分钟'));
  const unknown=(counts.legacy||0)+(counts.unknown||0);
  txt('unknownRegion',unknown?'另有 '+num(unknown)+' 次未记录地区':'');
  let alert=0,waiting=0;
  const rows=['cn','jp','kr','tw','us'].map(c=>{
    const r=h.probes[c];
    const tr=node('tr','');
    const stale=h.late?.[c];
    if(!r)waiting++;
    if(stale||r?.failures){tr.className='warn';alert++}
    tr.append(node('th',regions[c]),node('td',num(counts[c]||0)),node('td',r?stamp(r.success):'—'),
      node('td',stamp(r?.changed)),node('td',r?r.failures+' 次':'—'));
    return tr;
  });
  el('probes').replaceChildren(...rows);
  const checked=Date.parse(h.checked)/1000;
  const issue=remain?'冷却中':h.files!==h.expected?'快照不完整':h.gap?'小时数据缺口':
    alert?alert+' 区待复查':checked&&data.now-checked>900?'巡检延迟':'';
  txt('crawlState',issue||(waiting||!checked?'等待探测':'运行正常'));
  el('crawlState').classList.toggle('warn',!!issue);
  txt('hourlyHealth',checked?'小时巡检 '+stamp(checked)+' · 复用 '+(h.reused||0)+' 项 · 请求 '+h.requested+' 次 · 海外等待 '+(h.delayed||0)+' 项 · 待复查 '+h.pending+
    ' 项 · 细分类延后 '+(h.low||0)+' 项':'等待首次小时巡检');
}
function draw(){
  crawlHealth();
  txt('online',num(data.online));txt('visitors',num(data.visitors));txt('pv',num(data.today[0]));txt('peak',num(data.today[2]));
  txt('highest','近 30 日峰值 '+num(data.peak));
  ranks('games',data.games);
  ranks('regions',Object.entries(data.regions).map(([c,v])=>[regions[c],v]).sort((a,b)=>b[1]-a[1]));
  const errors=Object.entries(data.errors).map(([k,v])=>k+' × '+num(v)).join(' · ');
  table('server',[['今日公开请求',num(data.today[3])],['榜单未变 · 空响应',num(data.today[5])],
    ['异常响应',errors||'0'],['进程 CPU · 单核',data.cpu==null?'采样中':data.cpu+'%'],
    ['进程内存',data.memory==null?'暂无数据':data.memory+' MiB']]);
  txt('backup',data.storage+(data.synced?' · '+clock(data.synced):''));
  txt('live',clock(data.now)+' 已更新');
  plot();budget();
}
async function post(name){
  return fetch('/admin/'+name,{method:'POST',headers:{'X-Owner-Request':'1','Content-Type':'application/json'},body:'{}'});
}
async function load(){
  if(busy||document.hidden)return;
  busy=true;
  el('refresh').disabled=true;
  try{
    const r=await fetch('/admin/stats',{cache:'no-store'});
    if(r.status===401){location.replace('/admin');return}
    if(!r.ok)throw Error();
    data=await r.json();draw();
  }catch{txt('live','刷新失败，请重试')}
  finally{busy=false;el('refresh').disabled=false}
}
el('logout').onclick=async()=>{
  try{
    if(!(await post('logout')).ok)throw Error();
    document.body.hidden=true;location.replace('/admin');
  }catch{txt('live','退出失败，请重试')}
};
el('sync').onclick=async()=>{
  try{
    if(!(await post('sync')).ok)throw Error();
    txt('backup','正在同步…');
    clearTimeout(syncTimer);syncTimer=setTimeout(load,5500);
  }catch{txt('backup','同步失败，请刷新')}
};
for(const id of ['hours','days'])el(id).onclick=()=>{
  el(mode).classList.remove('on');mode=id;el(mode).classList.add('on');plot();
};
el('metrics').onclick=e=>{
  if(!e.target.dataset.i)return;
  metric=Number(e.target.dataset.i);
  for(const b of el('metrics').children)b.classList.toggle('on',b===e.target);
  plot();
};
el('adjust').onclick=()=>{if(data)el('dialog').showModal()};
el('cancel').onclick=()=>el('dialog').close();
el('baseline').onsubmit=e=>{
  e.preventDefault();
  try{
    localStorage.setItem(key,JSON.stringify({month:date(data.now).slice(0,7),ts:data.now,used:Math.round(el('mb').valueAsNumber*1e6),start:data.month}));
    budget();el('dialog').close();
  }catch{el('dialog').close();txt('live','浏览器未允许保存校准')}
};
el('refresh').onclick=load;
new ResizeObserver(plot).observe(el('plot'));
new ResizeObserver(requestChart).observe(el('requestTrend'));
document.addEventListener('visibilitychange',load);
window.addEventListener('pageshow',e=>{if(e.persisted)location.reload()});
setInterval(load,60000);
load();
