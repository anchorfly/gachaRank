// qimai_sign.js — 用七麦前端相同的 interceptors 逻辑生成带 analysis 的完整 API URL
// 用法: node qimai_sign.js  -> 从 stdin 读 JSON: [{path:"/pred/revenue", params:{appid:"...",country:"cn"}}, ...]
// 输出 JSON: { "urls": ["https://api.qimai.cn/pred/revenue?analysis=...&appid=..."] }
// 需要 scratch 目录下的 2228/4072 两个前端 chunk 以及 cookie.txt（登录态 cookie）
const fs = require('fs');
const vm = require('vm');
const path = require('path');
const dir = process.argv[2] ? path.resolve(process.argv[2]) : __dirname;
const cookie = process.argv[3] === '--no-cookie' ? '' : ((process.env.QIMAI_COOKIE || '').trim() || fs.readFileSync(path.join(dir, 'cookie.txt'), 'utf8').trim());

const store = {};
function makeAnchor(){
  const a = { href: '', protocol: '', host: '', search: '', hash: '', hostname: '', pathname: '', port: '' };
  a.setAttribute = (k, v) => { if (k === 'href') { a.href = v; try { const u = new URL(v); Object.assign(a, {protocol:u.protocol, host:u.host, hostname:u.hostname, port:u.port, pathname:u.pathname, search:u.search, hash:u.hash}); } catch(e){} } };
  return a;
}
global.document = {
  cookie: cookie,
  createElement: (tag) => tag === 'a' ? makeAnchor() : ({ style: {}, setAttribute(){}, appendChild(){}, getContext: () => null }),
  getElementsByTagName: () => [], addEventListener(){},
  documentElement: { style: {} }, body: { appendChild(){}, removeChild(){}, style: {} },
  querySelector: () => null,
};
global.navigator = { userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36', language: 'zh-CN' };
global.location = { href: 'https://www.qimai.cn/app/incomeEstimate/appid/6758292180/country/cn', protocol: 'https:', host: 'www.qimai.cn', hostname: 'www.qimai.cn', pathname: '/app/incomeEstimate/appid/6758292180/country/cn', search: '', hash: '', origin: 'https://www.qimai.cn' };
global.localStorage = { getItem: k => store[k] ?? null, setItem: (k,v) => { store[k]=String(v); }, removeItem: k => { delete store[k]; } };
global.sessionStorage = global.localStorage;
global.self = global;
try { global.addEventListener = () => {}; } catch(e) {}
global.XMLHttpRequest = function(){};
const modules = {};
global.webpackChunkqimai = [];
global.webpackChunkqimai.push = a => { const mods = a && a[1]; if (mods) for (const k in mods) modules[k] = mods[k]; return 0; };
for (const f of ['2228.021ddb10b985cd567dc2.js', '4072.209bf840e1d21962d5a7.js']) {
  try { vm.runInThisContext(fs.readFileSync(path.join(dir, f), 'utf8'), { filename: f }); } catch (e) { console.error('load fail', f, e.message); }
}
const cache = {};
function __req(id){
  if(cache[id]) return cache[id].exports;
  const m = cache[id] = { id, exports: {} };
  const f = modules[id];
  if (typeof f !== 'function') throw new Error('module not found ' + id);
  f.call(m.exports, m, m.exports, __req);
  return m.exports;
}
__req.o = (o,k)=>Object.prototype.hasOwnProperty.call(o,k);
__req.d = (target, defs)=>{ for(const k in defs) if(!__req.o(target,k)) Object.defineProperty(target,k,{enumerable:true,get:defs[k]}); };
__req.r = (e)=>{ if(typeof Symbol!=='undefined' && Symbol.toStringTag) Object.defineProperty(e,Symbol.toStringTag,{value:'Module'}); Object.defineProperty(e,'__esModule',{value:true}); };
__req.n = (m)=>{ const getter = m && m.__esModule ? ()=>m.default : ()=>m; __req.d(getter,{a:getter}); return getter; };
__req.g = global;

const axMod = __req(9669);
const ax = axMod.default || axMod;
let capturedConfig = null;
ax.defaults.adapter = async (config) => {
  capturedConfig = config;
  return { data: {}, status: 200, statusText: 'OK', headers: {}, config, request: {} };
};
const httpMod = __req(65165);
const http = httpMod.Z || httpMod.default || httpMod;

function qs(params) {
  return Object.keys(params)
    .filter(k => params[k] !== undefined && params[k] !== null)
    .map(k => encodeURIComponent(k) + '=' + encodeURIComponent(params[k]))
    .join('&');
}

(async () => {
  const input = JSON.parse(fs.readFileSync(0, 'utf8'));
  const urls = [];
  for (const item of input) {
    capturedConfig = null;
    await http.get(item.path, { params: item.params });
    const cfg = capturedConfig || {};
    const base = 'https://api.qimai.cn' + cfg.url;
    const p = cfg.params || {};
    const query = qs(p);
    urls.push(query ? base + (base.includes('?') ? '&' : '?') + query : base);
  }
  process.stdout.write(JSON.stringify({ urls }));
})();