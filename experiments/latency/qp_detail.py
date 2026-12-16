"""Classify by available physical paths before measuring any arrival times."""
from collections import Counter
import pandas as pd
from fabric import ROOT, base, load, check, MIB, SEEDS

def multiplicity(size,name,pattern):
    adj=load(size,name)
    leaf=[next(iter(adj[g])) for g in range(size)]
    counts=[]
    pairs=base(size)/f"{pattern}_PP-first.pairs"
    for line in pairs.read_text().splitlines():
        a,b,num=map(int,line.split())
        x,y=leaf[a],leaf[b]
        options=len(adj[x].keys() & adj[y].keys()) if x!=y else 1
        check(options>0 and num==8*MIB,"bad group")
        counts.append(options)
    return counts

def detail():
    distributions=[]
    for size in (256,576):
        names=["Mix","ROFT"]+(["MixFull"] if size==576 else [])
        for name in names:
            for pat in ("cross","same"):
                freq=Counter(multiplicity(size,name,pat))
                for k,n in sorted(freq.items()):
                    distributions.append(dict(size=size,topology=name,pattern=pat,shortest_path_count=k,
                                              pairs=n,fraction=n/(size*7)))
    pd.DataFrame(distributions).to_csv(ROOT/"path_options.csv",index=False)
    opts=multiplicity(256,"Mix","cross")
    rows=[]
    for seed in SEEDS:
        for width in (1,2,4,8,16,32):
            d=ROOT/f"runs/256/a2a/PP-first/cross/E{width}/{seed}/Mix"
            arrivals=pd.read_csv(d/"arrivals.csv")
            check(arrivals.start.eq(1000).all() and arrivals.local.eq(0).all(),"wrong epoch")
            x=arrivals.groupby("id").agg(end=("finish","max"),first=("finish","min"),
                                        count=("port","nunique"),bytes=("bytes","sum"))
            check(x.index.tolist()==list(range(len(opts))) and x["count"].eq(width).all()
                  and x.bytes.eq(8*MIB).all(),"arrival coverage")
            x["options"]=opts
            x["ms"]=(x.end-1000)/1e6
            for count,z in x.groupby("options"):
                rows.append(dict(seed=seed,qps=width,options=count,pairs=len(z),median_ms=z.ms.median(),
                            p99_ms=z.ms.quantile(.99),last_ms=z.ms.max(),last_of_all=z.ms.max()==x.ms.max(),
                            mean_stripe_spread_us=(z.end-z["first"]).mean()/1000))
    frame=pd.DataFrame(rows)
    frame.to_csv(ROOT/"qp_by_options.csv",index=False)
    print(pd.DataFrame(distributions).to_string(index=False))
    print(frame.groupby(["qps","options"]).agg(median_ms=("median_ms","mean"),p99_ms=("p99_ms","mean"),
          last_ms=("last_ms","mean"),last_wins=("last_of_all","sum")).to_string())

if __name__=="__main__":detail()
