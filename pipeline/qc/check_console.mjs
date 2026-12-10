// Load each tab via CDP and report Runtime exceptions / console errors.
import { spawn } from "node:child_process";
import path from "node:path";
import { pathToFileURL } from "node:url";
const target = process.argv[2] || "/workspace/artifacts/rsi/rsi_dashboard_live.html";
const port = 9333, url = target.startsWith("file://") ? target : pathToFileURL(path.resolve(target)).href;
const ch = spawn("google-chrome", ["--headless=new","--no-sandbox","--disable-gpu",`--remote-debugging-port=${port}`,
  "--user-data-dir=/tmp/chrome-cdp-profile","about:blank"], {stdio:"ignore"});
const sleep = ms => new Promise(r => setTimeout(r, ms));
let ver; for (let i=0;i<50;i++){ try{ ver=await (await fetch(`http://127.0.0.1:${port}/json/list`)).json(); if(ver.length) break;}catch{} await sleep(200); }
const page = ver.find(p=>p.type==="page");
const ws = new WebSocket(page.webSocketDebuggerUrl); await new Promise(r=>ws.onopen=r);
let id=0; const pend={}; const errs=[];
ws.onmessage = e => { const m=JSON.parse(e.data);
  if (m.id && pend[m.id]) { pend[m.id](m.result); delete pend[m.id]; }
  if (m.method==="Runtime.exceptionThrown") errs.push("EXC "+(m.params.exceptionDetails.exception?.description||m.params.exceptionDetails.text));
  if (m.method==="Runtime.consoleAPICalled" && ["error","warning"].includes(m.params.type)) errs.push(m.params.type+" "+m.params.args.map(a=>a.value??a.description).join(" "));
  if (m.method==="Log.entryAdded" && m.params.entry.level==="error") errs.push("LOG "+m.params.entry.text+" "+(m.params.entry.url||""));
};
const send=(method,params={})=>new Promise(r=>{const i=++id;pend[i]=r;ws.send(JSON.stringify({id:i,method,params}))});
await send("Runtime.enable"); await send("Log.enable"); await send("Page.enable");
for (const t of ["QQQ","LIQUID","CRYPTO","ETF","FOCUS"]) {
  const before=errs.length; await send("Page.navigate",{url:`${url}?tab=${t}`}); await sleep(4000);
  const r = await send("Runtime.evaluate",{expression:`JSON.stringify({plotly:typeof Plotly, n:(DATASETS["${t}"]||{tickers:[]}).tickers.length, ts:TS["${t}"]||null, glance:document.querySelectorAll('#groups .it').length, sub:(document.getElementById('sub')||{}).innerText})`,returnByValue:true});
  console.log(t, r.result.value, "errors:", errs.slice(before));
}
ws.close(); ch.kill();
