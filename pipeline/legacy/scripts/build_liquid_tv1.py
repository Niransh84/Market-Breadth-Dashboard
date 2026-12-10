# Usage: python3 scripts/build_liquid_tv1.py <mcp_result_file>
# Standing TradingView1 path (see liquid_tv1_scan_path.json). Writes liquid_data.json only on success.
import json,os,datetime,sys
F=sys.argv[1]
RSI=json.load(open(sys.argv[2])) if len(sys.argv)>2 else {}
t=open(F).read(); s=t.index('{')
e=t.index('\nStructured content') if '\nStructured content' in t else len(t); e=t.rindex('}',0,e)
p=json.loads(t[s:e+1]); d=p.get('data',p)
rows=d['rows']; tc=d.get('totalCount'); ig=d.get('ignored_filters',[]) or []
print('success',p.get('success'),'totalCount',tc,'rows',len(rows),'ignored',ig)
fail=[]
if any('average_volume_60d_calc' in str(x) for x in ig): fail.append('volume ignored')
if tc is None or tc>len(rows): fail.append('truncated')
RSIMAP0=list(json.load(open('/workspace/artifacts/scripts/liquid_tv1_scan_path.json'))['rsi_candle_fields']['store_as'])
cols=["name","description","close","EMA20","EMA60","ATRP","market_cap_basic","sector","industry","average_volume_60d_calc"]
dv=dd=da=0; kept=[]
for r in rows:
    v=r.get('average_volume_60d_calc'); c=r.get('close'); a=r.get('ATRP'); ok=True
    if not (v is not None and v>4990000): dv+=1; ok=False
    if not (c is not None and v is not None and c*v>100000000): dd+=1; ok=False
    if not (a is not None and a>2.5): da+=1; ok=False
    if ok: kept.append(r)
miss={k:sum(1 for r in kept if r.get(k) is None) for k in ["close","EMA20","EMA60","ATRP"]}
if any(miss.values()): fail.append('missing fields')
if not kept: fail.append('zero kept')
print('kept',len(kept),'drops vol/dollar/atrp',dv,dd,da,'miss',miss,'fail',fail)
if fail: sys.exit(2)
RSIMAP=json.load(open('/workspace/artifacts/scripts/liquid_tv1_scan_path.json'))['rsi_candle_fields']['store_as']
def quad(r):
    up=r['EMA20']>r['EMA60']; pa=r['close']>r['EMA20']
    return ('Momentum Up' if pa else 'Sideways in Uptrend') if up else ('Sideways in Downtrend' if pa else 'Momentum Down')
top=set(r['symbol'] for r in sorted(kept,key=lambda r:r.get('market_cap_basic') or 0,reverse=True)[:15])
out=[]
for r in kept:
    o={'symbol':r.get('symbol')}; o.update({k:r.get(k) for k in cols})
    o['quadrant']=quad(r); o['ema20_above_ema60']=r['EMA20']>r['EMA60']; o['price_above_ema20']=r['close']>r['EMA20']; o['is_top15']=r['symbol'] in top
    rr=RSI.get(r.get('symbol'),{})
    for src,dst in RSIMAP.items(): o[dst]=rr.get(src)
    out.append(o)
order=['Momentum Up','Sideways in Uptrend','Sideways in Downtrend','Momentum Down']
qc={q:sum(1 for o in out if o['quadrant']==q) for q in order}
qp={q:round(100*qc[q]/len(out),1) for q in order}
now=datetime.datetime.now().astimezone().isoformat()
prev=json.load(open('liquid_data.json'))
doc=dict(prev)
doc.update(generated_at=now,timestamp=now,source="TradingView1:mcp-tv-run-screener (america stocks)",count=len(out),total=len(out),quadrant_counts=qc,quad_pct=qp,rows=out,tickers=[o['name'] for o in out],
 rsi_source=('TradingView1:mcp-tv-get-symbol-data-batch (kept symbols, <=50/batch)' if RSI else None),screener_meta={'totalCount':tc,'rows_returned':len(rows),'ignored_filters':ig,'dropped':{'volume':dv,'dollar_volume_close_times_avg_vol':dd,'ATRP':da}})
ts=datetime.datetime.now().strftime('%Y%m%dT%H%M')
json.dump(p,open(f'raw/tradingview1_liquid_{ts}.json','w'))
tmp='liquid_data.json.tmp'; json.dump(doc,open(tmp,'w'),indent=1); os.replace(tmp,'liquid_data.json')
open('liquid_data.done','w').write(now+'\n')
pn=set(o['name'] for o in prev['rows']); nn=set(o['name'] for o in out)
print('written',now,qc,qp,'prev',prev.get('count'),prev.get('generated_at'))
rm={dst:sum(1 for o in out if o.get(dst) is None) for dst in RSIMAP.values()}
print('rsi/candle nulls',rm)
doc_rm=rm
print('added',sorted(nn-pn)); print('removed',sorted(pn-nn))
