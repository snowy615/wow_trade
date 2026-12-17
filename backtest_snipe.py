"""Backtest: old median rule vs valuation.py on 150 random busy items over the last ~4 days.
Buy signal = the hour's cheapest ask is within the rule; outcome = median sale price over the next 24 h."""
import sys, random, statistics as st, time
sys.path.insert(0, __import__('os').path.dirname(__file__))
import trade_script as ts, valuation as V
items,_=ts.load_market()
pool=[i for i in items.values() if not i["gear"] and i["ask"] and i["ask"]<=5000 and (i.get("vol24") or 0)>=300]
random.seed(1); sample=random.sample(pool, min(150,len(pool)))
res={"old":[], "new":[]}
for k,i in enumerate(sample):
    d=ts.load_history(i["id"],96,24); time.sleep(0.2)
    se=d["series"]; n=len(se["t"])
    for h in range(48, n-24):
        a=se["ask"][h]
        if not a: continue
        fut=[(se["value"][x]/se["sold"][x], se["sold"][x]) for x in range(h, h+24) if se["sold"][x]]
        if not fut: continue
        real=V.wpercentile([f[0] for f in fut],[f[1] for f in fut],0.5)
        dep=max(0.5,0.15*i["vendor"])
        profit=max(real*0.95-dep, i["vendor"])-a
        prior=[x for x in se["ask"][h-24:h] if x]
        if len(prior)>=18:
            m=st.median(prior)
            if a<=0.7*m and m*0.99*0.95-0.15*i["vendor"]-a>=max(1,0.15*a): res["old"].append((i["name"],a,profit))
        v=V.value(se,i["vendor"],upto=h)
        if v and a<=v["max_buy"]: res["new"].append((i["name"],a,profit))
for k,r in res.items():
    if not r: print(k,"no signals"); continue
    items_=len({x[0] for x in r})
    print(f"{k}: {len(r)} buy signals over {items_} items, {sum(p>0 for _,_,p in r)/len(r):.0%} profitable, "
          f"avg profit/unit {st.mean(p for _,_,p in r):.1f}c, avg return {st.mean(p/a for _,a,p in r):.0%}, "
          f"signals with >=5c profit {sum(p>=5 for _,_,p in r)/len(r):.0%}")
    print("   worst:", sorted(r,key=lambda x:x[2])[:4])
print("sampled",len(sample))
