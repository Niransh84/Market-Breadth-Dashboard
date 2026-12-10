import json, os, re, shutil, statistics, datetime, sys
from zoneinfo import ZoneInfo
from collections import Counter
SRC=sys.argv[1]
OUT="/workspace/artifacts/crypto_data.json"; LG="/workspace/cache/last_good/crypto_data.json"
RAW="/workspace/artifacts/raw"; MAP="/workspace/artifacts/scripts/crypto_industry_map.json"
RSI={"rsi_1h":"RSI|60","rsi_2h":"RSI|120","rsi_4h":"RSI|240","rsi_d":"RSI","rsi_w":"RSI|1W","rsi_m":"RSI|1M"}
txt=open(SRC).read()
pull=json.loads(txt[txt.index('{'):txt.rindex('}')+1])
if pull.get("success") is not True: sys.exit(f"FAIL success={pull.get('success')!r}")
data=pull["data"]; rows=data["rows"]; tc=data.get("totalCount")
if tc is None or tc>len(rows): sys.exit(f"FAIL truncated tc={tc} rows={len(rows)}")
imap=json.load(open(MAP))["industries"]
prev_audit=json.load(open(os.path.join(RAW,"crypto_exclusion_audit.json")))
ALIAS={e["short"] for e in prev_audit["excluded"]}|{"USDT","USDC","DAI","USDS","USDE","USDS2","USDEE","USDT0","RWUSD","USDGO"}
now=datetime.datetime.now(ZoneInfo("America/Chicago"))
gen=now.isoformat(timespec="seconds"); slot=now.strftime("mb-%Y-%m-%d-%H%M"); ts=now.strftime("%Y%m%dT%H%M%S%z")
excl=[]; kept=[]
for r in rows:
    sym=r["symbol"]; leaf=sym.split(":")[-1]; short=leaf[:-3] if leaf.endswith("USD") else leaf
    cats=r.get("crypto_common_categories") or []
    reason=None
    if "stablecoins" in cats: reason="category_stablecoins"
    elif short in ALIAS: reason="major_or_alias_exact"
    elif any(x in short for x in ("USDC","USDT","USDS","USDE")): reason="embedded_"+next(x for x in ("USDC","USDT","USDS","USDE") if x in short)
    elif short.startswith("DAI") or short.endswith("DAI"): reason="dai_prefix_suffix"
    elif imap.get(short)=="Stable": reason="map_Stable"
    if reason: excl.append({"short":short,"reason":reason,"name":r.get("description")}); continue
    mc=r.get("market_cap_calc")
    if mc is None or mc<=1_000_000_000: sys.exit(f"FAIL mcap {short} {mc}")
    c,e50,e200=r.get("close"),r.get("EMA50"),r.get("EMA200")
    if None in (c,e50,e200): q="Lagging"
    elif c>e50 and c>e200: q="Leading"
    elif c<=e50 and c>e200: q="Weakening"
    elif c>e50 and c<=e200: q="Improving"
    else: q="Lagging"
    row={"symbol":sym,"short_name":short,"name":r.get("description"),"exchange":r.get("exchange"),"industry":imap.get(short,"Other"),"categories":cats,"close":c,"change_pct":r.get("24h_close_change|5"),"volume":r.get("24h_vol_cmc"),"market_cap":mc,"atrp":r.get("ATRP"),"rank":0,"ema50":e50,"ema200":e200,"quadrant":q}
    for k,v in RSI.items(): row[k]=r.get(v)
    kept.append(row)
kept.sort(key=lambda x:-x["market_cap"])
for i,x in enumerate(kept,1): x["rank"]=i
n=len(kept)
if n==0: sys.exit("FAIL no rows")
qc=Counter(x["quadrant"] for x in kept); qd={k:qc.get(k,0) for k in ("Lagging","Weakening","Improving","Leading")}
raw=(qd["Leading"]+qd["Improving"]-qd["Weakening"]-qd["Lagging"])/n*100
ind=dict(Counter(x["industry"] for x in kept).most_common())
rn={k:{"count":len(t),"tickers":t} for k in RSI for t in [[x["short_name"] for x in kept if x[k] is None]]}
out={"generated_at":gen,"source":"TradingView1 MCP connector (user-TradingView1, mcp-tv-run-screener)","slot":slot,
 "filters":{"market":"crypto","type":"spot","sort":"market_cap_calc desc","limit":150,"min_market_cap":1000000001,"exclude_stables":True,"notes":f"Live {slot}: TradingView1 MCP mcp-tv-run-screener CRYPTO spot mcap>1B (totalCount={tc}≤150) plus RSI|60/120/240/D/1W/1M. Map labels only; unknowns Other."},
 "total_count":n,"summary":{"count":n,"count_by_industry":ind,"count_by_quadrant":qd,"quadrant_method":"ema50_ema200",
 "median_atrp":statistics.median([x["atrp"] for x in kept if x["atrp"] is not None]),"gauge":round((100+raw)/2),"gauge_raw":raw,
 "gauge_pct":{"MU":qd["Leading"]/n*100,"SU":qd["Improving"]/n*100,"SD":qd["Weakening"]/n*100,"MD":qd["Lagging"]/n*100},"rsi_nulls":rn},"rows":kept}
prev=json.load(open(OUT))
def aw(p,o):
    t=p+".tmp"
    with open(t,"w") as f: json.dump(o,f,indent=2); f.write("\n"); f.flush(); os.fsync(f.fileno())
    os.replace(t,p)
open(os.path.join(RAW,f"crypto_{slot}.lock"),"w").write(f"started {gen}\n")
shutil.copy2(OUT,os.path.join(RAW,f"crypto_data.pre_{slot}_{ts}.json"))
aw(OUT,out); shutil.copy2(OUT,LG)
aw(os.path.join(RAW,f"crypto_screener_{slot}.json"),{"success":True,"totalCount":tc,"rows":rows,"response_bytes":len(txt)})
audit={"generated_at":gen,"slot":slot,"connector_gt1b_totalCount":tc,"hydrated":len(rows),"excluded":excl,"unmapped_Other":[x["short_name"] for x in kept if x["short_name"] not in imap],"final_count":n,"gauge":out["summary"]["gauge"]}
aw(os.path.join(RAW,"crypto_exclusion_audit.json"),audit); aw(os.path.join(RAW,f"crypto_exclusion_audit_{slot}.json"),audit)
for p in ("/workspace/artifacts/crypto_data.done",os.path.join(RAW,f"crypto_{slot}.done")): open(p,"w").write(gen+"\n")
open(os.path.join(RAW,f"crypto_{slot}.lock"),"w").write(f"completed {gen}\n")
pn={x["short_name"] for x in prev["rows"]}; nn={x["short_name"] for x in kept}
print(json.dumps({"gen":gen,"slot":slot,"tc":tc,"excluded":len(excl),"excl":[e["short"]+":"+e["reason"] for e in excl],"n":n,"quad":qd,"gauge":out["summary"]["gauge"],"raw":raw,"ind":ind,"added":sorted(nn-pn),"removed":sorted(pn-nn),"rsi_null":{k:v["tickers"] for k,v in rn.items() if v["count"]},"unmapped":audit["unmapped_Other"],"min":[kept[-1]["short_name"],kept[-1]["market_cap"]]},indent=1))
